# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Python package management and installation using uv.

This module provides a wrapper around the uv package manager for creating
virtual environments, installing packages, and managing Python dependencies.
It handles various project configurations including modern pyproject.toml
and legacy setup.py based projects.
"""

import configparser
import importlib.metadata
import json
import logging
import os
import shutil
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, overload

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from invenio_testrig.progress import Progress
from invenio_testrig.utils import call_executable_quietly

log = logging.getLogger(__name__)


class DependencyResolutionError(RuntimeError):
    """Raised when local clones cannot be installed without changing other packages."""


@dataclass
class _LocalProjectInfo:
    """Parsed dependency metadata for a locally available package.

    Holds just enough information to walk the dependency graph and determine
    which other local packages a given package needs — without installing
    anything or querying PyPI.
    """

    name: str  # PEP 503 normalized
    raw_deps: list[str]  # base dependency specifier strings
    optional_deps: dict[str, list[str]]  # extra name -> list of dep specifiers


def _parse_lock_file_dependencies(lock_path: Path) -> "dict[str, str] | None":
    """Parse a uv.lock TOML file and return a package→version mapping.

    Returns None if the file cannot be parsed so callers can fall back to pip list.
    """
    try:
        with open(lock_path, "rb") as f:
            lock_data = tomllib.load(f)
        dependencies: dict[str, str] = {}
        for package in lock_data.get("package", []):
            name = package.get("name")
            if not name:
                continue
            name = name.lower()
            source = package.get("source")
            if source and isinstance(source, dict) and "git" in source:
                dependencies[name] = source["git"]
            else:
                version = package.get("version")
                if version:
                    dependencies[name] = version
        return dependencies
    except Exception:
        log.exception("Failed to parse uv.lock file")
        return None


def parse_lock_file_graph(lock_path: Path) -> tuple[str | None, dict[str, list[str]]]:
    """Parse a uv.lock TOML file and return the root project and the dependency graph.

    The graph maps a package name to the names of its runtime dependencies,
    including the dependencies brought by the extras it requests
    (``{name = "x", extra = ["y"]}`` adds x's ``optional-dependencies.y``).
    Optional and dev dependencies of a package itself are not included, so the
    graph walked from the root contains only what the root needs at runtime.

    The root is the project in the lock's directory
    (``source = {virtual|editable = "."}``), None if not found.
    """
    with open(lock_path, "rb") as f:
        packages = tomllib.load(f).get("package", [])

    optional: dict[tuple[str, str], list[dict]] = {}
    for package in packages:
        for extra, deps in package.get("optional-dependencies", {}).items():
            optional.setdefault((package["name"].lower(), extra), []).extend(deps)

    def targets(dep: dict, seen: set) -> set[str]:
        """Return the dependency name and, recursively, everything its extras bring in."""
        name = dep["name"].lower()
        out = {name}
        for extra in dep.get("extra", []):
            if (name, extra) not in seen:
                seen.add((name, extra))
                for extra_dep in optional.get((name, extra), []):
                    out |= targets(extra_dep, seen)
        return out

    root = None
    graph: dict[str, set[str]] = {}
    for package in packages:
        name = package["name"].lower()
        if package.get("source") in ({"virtual": "."}, {"editable": "."}):
            root = name
        edges = graph.setdefault(name, set())
        for dep in package.get("dependencies", []):
            edges |= targets(dep, set())
        edges.discard(name)

    return root, {name: sorted(edges) for name, edges in graph.items()}


# Runs inside the project's venv: dumps the npm dependencies of every
# ``invenio_assets.webpack`` bundle (what pywebpack merges into package.json)
# as JSON to the file given in argv[1] (stdout may be polluted by imports).
_WEBPACK_DEPENDENCIES_SCRIPT = """
import json, sys
from importlib.metadata import entry_points

result = {}
for ep in entry_points(group="invenio_assets.webpack"):
    info = result.setdefault(ep.name, {"distribution": ep.dist.name if ep.dist else None})
    try:
        bundle = ep.load()
        # vars(): WebpackThemeBundle proxies unknown attributes to the active theme
        themes = vars(bundle).get("themes")
        if not isinstance(themes, dict):
            themes = {"*": bundle}
        info["themes"] = {name: theme.dependencies for name, theme in themes.items()}
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {e}"

with open(sys.argv[1], "w") as f:
    json.dump(result, f, indent=2, sort_keys=True)
"""


class PythonAPI:
    """Python package management API using uv.

    Provides methods for creating virtual environments, installing packages,
    managing dependencies, and running commands within virtual environments.
    """

    def __init__(
        self,
        extra_env: dict[str, str],
        uv_executable: str = "uv",
        python_version: str = "python3.14",
    ) -> None:
        """Initialize the PythonAPI with uv executable and Python version.

        :param uv_executable: Path to the uv executable (default: "uv")
        :param python_version: Python version to use (default: "python3")
        """
        if extra_env is None:
            raise ValueError("extra_env must be provided")
        self.extra_env = extra_env
        self.uv_executable = uv_executable
        self.python_version = python_version

    def install_project(
        self,
        project_path: Path,
        extras: list[str] | None = None,
        ignore_uv_lock: bool = False,
        use_editable_installation: bool = True,
        install_command: list[str] | None = None,
    ) -> None:
        """
        Create a virtual environment in the project directory and install the package.

        Strategy:
        0. If ``install_command`` is given, run it in the project directory and nothing else
        1. If uv.lock exists, run `uv sync --locked` - it is a repository
        2. If pyproject.toml exists with [project] table, run `uv sync` - a new library
        3. Otherwise, run `uv venv` + `uv pip install -e .` - an older library without correct pyproject.toml

        :param project_path: Path to the directory containing the package to install
        :param extras: Optional list of extras to install with the package
        :param ignore_uv_lock: If True, remove uv.lock file before installation
        :param use_editable_installation: Whether to use editable installation (default: True)
        :param install_command: Custom installation command (e.g. ``["./run.sh", "venv"]``).
            When set, it replaces the built-in uv strategies; ``extras`` and
            ``use_editable_installation`` are then ignored. The command must create
            the project's ``.venv``.

        :raises subprocess.CalledProcessError: If venv creation or package installation fails
        """
        project_path = project_path.resolve()
        lock_path = project_path / "uv.lock"

        if lock_path.exists() and ignore_uv_lock:
            log.warning(
                "uv.lock file exists but will be removed due to ignore_uv_lock=True."
            )
            lock_path.unlink()

        if install_command:
            self._install_with_command(project_path, install_command)
            return

        # Try installation strategies in order of preference
        if lock_path.exists() and "invenio-rdm-records" not in str(project_path):
            self._install_with_locked_sync(project_path, use_editable_installation=use_editable_installation)
        elif not self._try_install_with_sync(project_path, extras, use_editable_installation=use_editable_installation):
            self._install_with_venv_pip(project_path, extras, use_editable_installation=use_editable_installation)

    def _install_with_command(
        self, project_path: Path, install_command: list[str]
    ) -> None:
        """Install the project by running a user-supplied command in its directory.

        The command runs with ``VIRTUAL_ENV`` pointing at the project's ``.venv``
        and with the configured extra environment, so that it builds the venv
        where testrig expects it.

        :raises RuntimeError: If the command finishes but no venv was created.
        """
        log.info("Using custom install command: %s", install_command)
        call_executable_quietly(
            list(install_command),
            cwd=project_path,
            env=self.prepare_venv_environment(project_path),
        )
        venv_path = self._venv_path(project_path)
        if not (venv_path / "bin" / "python").exists():
            raise RuntimeError(
                f"Install command {install_command} did not create a virtual "
                f"environment at {venv_path}"
            )

    def _install_with_locked_sync(self, project_path: Path, use_editable_installation: bool = True) -> None:
        """Install using uv sync --locked for projects with uv.lock.

        :param project_path: Path to the project directory
        :param use_editable_installation: Whether to use editable installation (default: True)
        """
        if use_editable_installation:
            log.info("Using editable installation (uv sync)")
        else:
            log.info("Installing built package (uv sync --no-editable)")
        
        cmd = [
            self.uv_executable,
            "sync",
            "--locked",
            "--python",
            self.python_version,
        ]
        
        if not use_editable_installation:
            cmd.append("--no-editable")
        
        call_executable_quietly(
            cmd,
            cwd=project_path,
            env=self.prepare_venv_environment(project_path),
        )

    def _try_install_with_sync(
        self, project_path: Path, extras: list[str] | None, use_editable_installation: bool = True
    ) -> bool:
        """Try to install using uv sync if pyproject.toml has [project] table.

        :param project_path: Path to the project directory
        :param extras: Optional list of extras to install
        :param use_editable_installation: Whether to use editable installation (default: True)

        :return: True if installation was successful, False to fall back to other strategy
        """
        pyproject_path = project_path / "pyproject.toml"
        if not pyproject_path.exists():
            return False

        try:
            with open(pyproject_path, "rb") as f:
                pyproject_data = tomllib.load(f)

            if "project" not in pyproject_data:
                return False

            sync_extras = self._filter_available_extras(
                extras, pyproject_data.get("project", {})
            )

            if use_editable_installation:
                log.info("Using editable installation (uv sync)")
            else:
                log.info("Installing built package (uv sync --no-editable)")

            cmd = [
                self.uv_executable,
                "sync",
                "--python",
                self.python_version,
                *sync_extras,
            ]
            
            if not use_editable_installation:
                cmd.append("--no-editable")
            
            call_executable_quietly(
                cmd,
                cwd=project_path,
                env=self.prepare_venv_environment(project_path),
            )
            return True
        except tomllib.TOMLDecodeError:
            log.exception("Failed to parse pyproject.toml")
            return False
        except subprocess.CalledProcessError:
            log.exception("uv sync failed")
            return False
        except OSError:
            log.exception("Failed to read pyproject.toml")
            return False

    def _filter_available_extras(
        self, extras: list[str] | None, project_data: dict
    ) -> list[str]:
        """Filter extras list to only include those available in the project.

        :param extras: Requested extras to install
        :param project_data: Project section from pyproject.toml

        :return: List of command-line arguments for uv sync (--extra name pairs)
        """
        if not extras:
            return []

        available_extras = set()
        if "optional-dependencies" in project_data:
            available_extras = set(project_data["optional-dependencies"].keys())

        sync_extras = []
        for extra in extras:
            if extra in available_extras:
                sync_extras.extend(["--extra", extra])
            else:
                log.warning(
                    f"Extra '{extra}' not found in project's optional-dependencies, skipping"
                )

        return sync_extras

    def get_dependencies(
        self,
        project_path: Path,
        ignore_uv_lock: bool = False,
        install_command: list[str] | None = None,
    ) -> dict[str, str]:
        """
        Get dependencies from uv.lock file or installed packages.

        Strategy:
        1. If no lock file exists, run install_directory first
        2. If lock file exists, extract dependencies from it
        3. If no lock file (even after install), use uv pip list

        :param project_path: Path to the directory containing the package
        :param ignore_uv_lock: If True, remove uv.lock and skip using it for dependency resolution
        :param install_command: Custom installation command, see :meth:`install_project`

        :return: Dictionary mapping package names to their version strings. Versions can be standard version numbers or git references.

        :raises subprocess.CalledProcessError: If commands fail
        """
        project_path = project_path.resolve()
        lock_path = project_path / "uv.lock"

        if ignore_uv_lock or not lock_path.exists():
            self.install_project(
                project_path,
                ignore_uv_lock=ignore_uv_lock,
                install_command=install_command,
            )

        if lock_path.exists():
            result = _parse_lock_file_dependencies(lock_path)
            if result is not None:
                return result

        return self.get_installed_dependencies(project_path)

    def get_installed_dependencies(self, project_path: Path) -> dict[str, str]:
        """Get installed dependencies using uv pip list.

        :param project_path: Path to the project directory with virtual environment

        :return: Dictionary mapping package names to their installed versions
        """
        stdout, _ = call_executable_quietly(
            [self.uv_executable, "pip", "list", "--format", "json"],
            cwd=project_path,
            env=self.prepare_venv_environment(project_path),
        )

        # Parse JSON output
        packages_list = json.loads(stdout)

        # Convert to dict of package -> version
        dependencies = {pkg["name"]: pkg["version"] for pkg in packages_list}

        return dependencies

    def get_webpack_dependencies(self, project_path: Path) -> dict[str, dict] | None:
        """Get npm dependencies of the ``invenio_assets.webpack`` bundles installed in the venv.

        See :attr:`invenio_testrig.config.RuntimeState.webpack_dependencies` for the format.

        :param project_path: Path to the project directory with virtual environment
        :return: The bundles' dependencies or None if the project has no venv
        """
        python = self._venv_path(project_path) / "bin" / "python"
        if not python.exists():
            return None
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "webpack_dependencies.json"
            call_executable_quietly(
                [str(python), "-I", "-c", _WEBPACK_DEPENDENCIES_SCRIPT, str(output)],
                cwd=project_path,
                env=self.prepare_venv_environment(project_path),
            )
            return json.loads(output.read_text())

    @staticmethod
    def _venv_path(project_path: Path) -> Path:
        """Return the canonical venv path for a project directory.

        Centralises the ``.venv`` name assumption so it only needs to change
        in one place if the venv location ever differs.
        """
        return project_path / ".venv"

    def prepare_venv_environment(self, project_path: Path) -> dict[str, str]:
        """Prepare environment variables for commands executed inside the venv.

        This clears any active virtualenv settings and points to the project's venv.

        :param project_path: Path to the project directory containing .venv

        :return: Dictionary of environment variables configured for the virtual environment
        """
        venv_path = self._venv_path(project_path)
        env = os.environ.copy()

        # Clear any existing virtualenv variables to avoid conflicts
        env.pop("VIRTUAL_ENV", None)
        env.pop("PYTHONHOME", None)

        # Set the new virtualenv
        env["VIRTUAL_ENV"] = str(venv_path)
        bin_dir = venv_path / "bin"

        # Prepend venv bin directory to PATH, removing any old venv paths
        path_value = env.get("PATH", "")
        # Filter out paths from other virtualenvs
        path_parts = path_value.split(os.pathsep) if path_value else []
        filtered_paths = [
            p for p in path_parts if "/.venv/" not in p and "/venv/" not in p
        ]
        env["PATH"] = os.pathsep.join([str(bin_dir)] + filtered_paths)
        env.update(self.extra_env)

        return env

    def install_patched_dependencies(
        self,
        *,
        project_path: Path,
        packages_root: Path,
        patched_packages_root: Path,
        install_patched_dependencies: bool,
        progress: Progress,
    ) -> list[str]:
        """Reinstall dependencies with local patches when available.

        :param project_path: Path to the project directory
        :param packages_root: Root directory containing unpatched package clones
        :param patched_packages_root: Root directory containing patched package clones
        :param install_patched_dependencies: Whether to install patched versions when available
        :param progress: Progress reporter for status messages

        :return: List of installed patched dependency package names
        """
        all_dependencies = self.get_installed_dependencies(project_path)
        patched_dependencies: list[str] = []

        paths_to_install: list[Path] = []
        for library_package in all_dependencies.keys():
            library_path = None
            patched = False

            if (
                install_patched_dependencies
                and (patched_packages_root / library_package).exists()
            ):
                progress.info(f"Installing patched dependency '{library_package}'")
                library_path = patched_packages_root / library_package
                patched = True
            elif (packages_root / library_package).exists():
                progress.info(
                    f"Installing dependency '{library_package}' from local clone"
                )
                library_path = packages_root / library_package

            # If installed from a local library, get patch info
            if library_path:
                paths_to_install.append(library_path)
                if patched:
                    patched_dependencies.append(library_package)

        self.install_local_clones_keeping_installed(
            project_path, *paths_to_install, progress=progress
        )

        return patched_dependencies

    def install_local_clones_keeping_installed(
        self,
        project_path: Path,
        *library_paths: Path,
        progress: Progress | None = None,
    ) -> None:
        """Replace installed packages by local clones, keeping everything else as is.

        Unlike ``--no-deps``, dependencies of the clones are resolved, so that
        dependencies newly added in the clones (e.g. an unreleased master that
        started to require a new library) get installed.

        * The clones always win: they are passed as overrides, so version ranges
          declared by other packages (including other clones) on a cloned package
          are ignored. This is needed for release trains, where e.g. a major
          version is bumped before the dependent packages relax their pins.
        * Every other installed distribution is pinned to its current version
          via a constraints file, so uv may only *add* packages. If the clones
          need a different version of a package that is not part of the clones,
          uv fails to resolve and :class:`DependencyResolutionError` is raised.
        * Requirements left unsatisfied by the clones winning (``uv pip check``)
          are reported as warnings: they are the pins that need to be bumped
          before the release.

        :param project_path: Path to the project where libraries should be installed
        :param library_paths: Paths to the local clones to install
        :param progress: Progress reporter for warnings (falls back to logging)

        :raises DependencyResolutionError: if the clones cannot be installed
            without changing any other installed distribution.
        """
        if not library_paths:
            return

        clones = {
            self._local_project_name(path): path.resolve() for path in library_paths
        }
        clone_names = set(clones)
        before = self._installed_distributions(project_path)

        with tempfile.TemporaryDirectory(prefix="testrig-") as tmp:
            constraints = Path(tmp) / "constraints.txt"
            constraints.write_text(
                "".join(
                    f"{name}=={version}\n"
                    for name, (version, _) in sorted(before.items())
                    if name not in clone_names
                )
            )
            overrides = Path(tmp) / "overrides.txt"
            overrides.write_text(
                "".join(
                    f"{name} @ {path.as_uri()}\n"
                    for name, path in sorted(clones.items())
                )
            )
            args = [
                self.uv_executable,
                "pip",
                "install",
                "--constraint",
                str(constraints),
                "--override",
                str(overrides),
            ]
            # Rebuild the clones even if the same path/version is installed already.
            # Never use --force-reinstall here: it would reinstall the pinned
            # packages as well, e.g. replacing editable installs by PyPI wheels.
            for name in sorted(clone_names):
                args.extend(["--reinstall-package", name])
            args.extend(str(path) for path in library_paths)

            try:
                call_executable_quietly(
                    args,
                    cwd=project_path,
                    env=self.prepare_venv_environment(project_path),
                )
            except subprocess.CalledProcessError as e:
                raise DependencyResolutionError(
                    "Local clones cannot be installed without changing other "
                    f"installed packages:\n{e.stdout}\n{e.stderr}"
                ) from e

        # Safety net: the constraints should make this impossible.
        after = self._installed_distributions(project_path)
        changed = [
            f"{name}: {old} -> {after.get(name, 'removed')}"
            for name, old in before.items()
            if name not in clone_names and after.get(name) != old
        ]
        if changed:
            raise DependencyResolutionError(
                f"Installing local clones modified other installed packages: {changed}"
            )

        self._report_unsatisfied_requirements(project_path, progress)

    def _report_unsatisfied_requirements(
        self, project_path: Path, progress: Progress | None
    ) -> None:
        """Warn about installed packages whose declared requirements are not met."""
        try:
            call_executable_quietly(
                [self.uv_executable, "pip", "check"],
                always_quiet=True,
                cwd=project_path,
                env=self.prepare_venv_environment(project_path),
            )
        except subprocess.CalledProcessError as e:
            problems = [
                line.strip()
                for line in f"{e.stdout}\n{e.stderr}".splitlines()
                if line.strip().startswith("The package")
            ] or [f"uv pip check failed:\n{e.stdout}\n{e.stderr}"]
            for problem in problems:
                if progress is not None:
                    progress.warning(f"Unsatisfied requirement: {problem}")
                else:
                    log.warning("Unsatisfied requirement: %s", problem)

    def _local_project_name(self, path: Path) -> str:
        """Return the normalized distribution name of a local project directory."""
        try:
            return self._read_local_project_info(path).name
        except FileNotFoundError, KeyError:
            return canonicalize_name(path.name)

    def _installed_distributions(
        self, project_path: Path
    ) -> dict[str, tuple[str, str | None]]:
        """Return ``name -> (version, direct_url.json content)`` of the venv's packages.

        ``direct_url.json`` records where a distribution was installed from
        (local directory, editable, VCS), so a change of source at the same
        version is detected as well.
        """
        python = self._venv_path(project_path) / "bin" / "python"
        stdout, _ = call_executable_quietly(
            [
                str(python),
                "-I",
                "-c",
                "import json, sysconfig; p = sysconfig.get_paths(); "
                "print(json.dumps(sorted({p['purelib'], p['platlib']})))",
            ],
            cwd=project_path,
            env=self.prepare_venv_environment(project_path),
        )
        result: dict[str, tuple[str, str | None]] = {}
        for dist in importlib.metadata.distributions(path=json.loads(stdout)):
            if not dist.metadata["Name"]:
                continue  # broken/half-removed metadata directory
            name = canonicalize_name(dist.metadata["Name"])
            result.setdefault(name, (dist.version, dist.read_text("direct_url.json")))
        return result

    def install_external_libraries(
        self, project_path: Path, *library_paths: Path
    ) -> None:
        """Install project directories using uv pip install.

        :param project_path: Path to the project where libraries should be installed
        :param library_paths: Paths to library directories to install
        """

        args = [self.uv_executable, "pip", "install"]
        args.extend(["--no-deps", "--force-reinstall"])
        args.extend([str(library_path) for library_path in library_paths])

        call_executable_quietly(
            args,
            cwd=project_path,
            env=self.prepare_venv_environment(project_path),
        )

    def _read_local_project_info(self, path: Path) -> _LocalProjectInfo:
        """Read a local package's name and declared dependencies without installing it.

        Needed so the dependency walker can traverse the local package graph
        purely from metadata, before any venv exists. Supports both modern
        pyproject.toml (with a [project] table) and legacy setup.cfg layouts,
        matching the range of packages found in InvenioRDM repositories.

        :raises FileNotFoundError: If neither pyproject.toml nor setup.cfg is present.
        """
        if (path / "pyproject.toml").exists():
            with open(path / "pyproject.toml", "rb") as f:
                data = tomllib.load(f)
            if "project" in data:
                return _LocalProjectInfo(
                    name=canonicalize_name(data["project"]["name"]),
                    raw_deps=list(data["project"].get("dependencies", [])),
                    optional_deps={
                        extra: list(deps)
                        for extra, deps in data["project"]
                        .get("optional-dependencies", {})
                        .items()
                    },
                )

        if (path / "setup.cfg").exists():
            cfg = configparser.ConfigParser()
            cfg.read(path / "setup.cfg")

            def _strip_comment(dep: str) -> str:
                """Strip inline ``#`` comments from a dep specifier."""
                return dep.split("#", 1)[0].strip()

            raw_deps = [
                _strip_comment(d)
                for d in cfg.get(
                    "options", "install_requires", fallback=""
                ).splitlines()
                if _strip_comment(d)
            ]
            optional_deps: dict[str, list[str]] = {}
            if cfg.has_section("options.extras_require"):
                for extra, raw in cfg["options.extras_require"].items():
                    optional_deps[extra] = [
                        _strip_comment(d) for d in raw.splitlines() if _strip_comment(d)
                    ]
            return _LocalProjectInfo(
                name=canonicalize_name(cfg["metadata"]["name"]),
                raw_deps=raw_deps,
                optional_deps=optional_deps,
            )

        raise FileNotFoundError(f"No pyproject.toml or setup.cfg found in {path}")

    def _resolve_local_paths(
        self,
        project_path: Path,
        packages_root: Path,
        patched_packages_root: Path,
        install_patched: bool,
        extras: list[str] | None,
    ) -> tuple[list[Path], set[str]]:
        """Identify which locally available packages must be pre-installed for a given package.

        When a package under test depends on another package whose required version
        does not exist on PyPI (e.g. a pre-release or an internally patched build),
        ``uv pip install -e .`` fails because PyPI cannot satisfy the constraint.
        Pre-installing only the relevant local packages with ``--no-deps`` plants
        the correct versions into the venv before PyPI resolution runs, making the
        constraint satisfiable without preventing uv from fetching other deps normally.

        Only packages reachable through the declared dependency tree of
        ``project_path`` are included, so unrelated packages that happen to live in
        the local repository cannot contaminate the test environment.

        :param project_path: The package being installed (its own deps seed the walk).
        :param packages_root: Directory of unpatched local package clones.
        :param patched_packages_root: Directory of patched local package clones (takes priority).
        :param install_patched: Whether to include patched packages in the candidate set.
        :param extras: Extras requested for the main package; used to follow optional deps.

        :return: A tuple of ``(ordered_paths, patched_names)`` where ``ordered_paths``
                 lists local dependency directories in topological order (dependencies
                 before dependents, main package excluded) and ``patched_names`` is the
                 set of package names sourced from ``patched_packages_root``.
        """
        _local_map: dict[str, Path] = {}
        patched_names_all: set[str] = set()

        for entry in packages_root.iterdir() if packages_root.exists() else []:
            if entry.is_dir():
                _local_map[canonicalize_name(entry.name)] = entry

        if install_patched and patched_packages_root.exists():
            for entry in patched_packages_root.iterdir():
                if entry.is_dir():
                    key = canonicalize_name(entry.name)
                    _local_map[key] = entry
                    patched_names_all.add(key)

        extras_map: dict[str, set[str]] = {}
        order: list[Path] = []

        def _visit(path: Path, with_extras: set[str]) -> None:
            try:
                info = self._read_local_project_info(path)
            except (FileNotFoundError, KeyError) as e:
                log.warning("Could not read metadata for %s: %s", path, e)
                return

            already = extras_map.get(info.name, set())
            new_extras = with_extras - already
            first_visit = info.name not in extras_map
            extras_map[info.name] = already | with_extras

            if first_visit:
                for spec in info.raw_deps:
                    req = Requirement(spec)
                    dep_name = canonicalize_name(req.name)
                    if dep_name in _local_map:
                        _visit(_local_map[dep_name], set(req.extras))
                order.append(path)

            for extra in new_extras:
                for spec in info.optional_deps.get(extra, []):
                    req = Requirement(spec)
                    dep_name = canonicalize_name(req.name)
                    if dep_name in _local_map:
                        _visit(_local_map[dep_name], set(req.extras))

        try:
            main_info = self._read_local_project_info(project_path)
        except FileNotFoundError, KeyError:
            log.warning(
                "Could not read metadata for %s; skipping local resolution",
                project_path,
            )
            return [], set()

        seed_extras = set(extras) if extras else set()
        for spec in main_info.raw_deps:
            req = Requirement(spec)
            dep_name = canonicalize_name(req.name)
            if dep_name in _local_map:
                _visit(_local_map[dep_name], set(req.extras))

        for extra in seed_extras:
            for spec in main_info.optional_deps.get(extra, []):
                req = Requirement(spec)
                dep_name = canonicalize_name(req.name)
                if dep_name in _local_map:
                    _visit(_local_map[dep_name], set(req.extras))

        return order, patched_names_all & {canonicalize_name(p.name) for p in order}

    def _install_with_venv_pip(
        self,
        project_path: Path,
        extras: list[str] | None,
        local_paths: list[Path] | None = None,
        use_editable_installation: bool = True,
    ) -> None:
        """Install a package by creating a venv and running ``uv pip install``.

        Used for projects without a ``uv.lock`` or a valid ``[project]`` table.
        When ``local_paths`` is provided, those packages are pre-installed with
        ``--no-deps`` before the main install so that locally available versions
        satisfy version constraints that PyPI cannot fulfil (e.g. patched or
        pre-release builds). When ``local_paths`` is empty or ``None`` the
        behaviour is identical to a plain ``uv venv`` + ``uv pip install``.

        :param project_path: The package to install.
        :param extras: Extras to activate when installing the main package.
        :param local_paths: Local dependency paths to pre-install in topological
                            order, or ``None`` to skip pre-installation.
        :param use_editable_installation: Whether to use editable installation (default: True)
        """
        clean_env = os.environ.copy()
        clean_env.pop("VIRTUAL_ENV", None)
        clean_env.pop("PYTHONHOME", None)

        call_executable_quietly(
            [
                self.uv_executable,
                "venv",
                "--python",
                self.python_version,
                str(self._venv_path(project_path)),
            ],
            cwd=project_path,
            env=clean_env | self.extra_env,
        )

        if local_paths:
            self.install_external_libraries(project_path, *local_paths)

        extras_specification = f"[{','.join(extras)}]" if extras else ""
        pip_install_spec = f".{extras_specification}"

        if use_editable_installation:
            log.info("Using editable installation (uv pip install -e)")
        else:
            log.info("Installing built package (uv pip install)")

        cmd = [self.uv_executable, "pip", "install"]
        if use_editable_installation:
            cmd.append("-e")
        cmd.append(pip_install_spec)
        
        call_executable_quietly(
            cmd,
            cwd=project_path,
            env=self.prepare_venv_environment(project_path),
        )

    def install_with_patches(
        self,
        repositories_root: Path,
        package_name: str,
        target_dir: Path,
        install_patched_dependencies: bool,
        progress: Progress,
        *,
        extras: list[str] | None = None,
        freeze: list[str] | None = None,
        use_editable_installation: bool = True,
        install_command: list[str] | None = None,
    ) -> list[str]:
        """Install a package with patches applied.

        :param repositories_root: Root directory containing both patched and regular packages
        :param package_name: Name of the package to install
        :param target_dir: Directory where the package should be installed
        :param install_patched_dependencies: Whether to install patched dependencies
        :param progress: Progress reporter for status messages
        :param extras: Optional list of extras to install with the package
        :param freeze: Optional list of dependencies to freeze after installation (e.g. ["package==1.2.3"])
        :param use_editable_installation: Whether to use editable installation (default: True)
        :param install_command: Custom installation command that replaces the built-in
            uv installation, see :meth:`install_project`. Patched dependencies and the
            freeze list are still applied afterwards.

        :return: List of installed, patched dependency names

        :raises FileExistsError: If target_dir already exists
        :raises FileNotFoundError: If package is not found in any package directory

        Strategy:
        1. Check if patched version of the package exists in patched_packages_root
        2. If not, check if the package exists in packages_root
        3. Copy the source code to the target directory
        4. Install the package in the target directory
        5. Install patched dependencies if any
        6. Apply the freeze list if provided
        """

        if target_dir.exists():
            raise FileExistsError(f"Target directory '{target_dir}' already exists")

        # get the source path for the package, prioritizing patched version
        # if should test patched dependencies, and raise an error if the package is
        # not found in either location
        candidates = [repositories_root / "packages" / package_name]
        if install_patched_dependencies:
            candidates.insert(0, repositories_root / "patched" / package_name)
        try:
            source_path = next(path for path in candidates if path.exists())
        except StopIteration:
            raise FileNotFoundError(
                f"Package '{package_name}' not found in patched or regular packages directories"
            )

        progress.info(
            f"Copying package '{package_name}' from {source_path} to {target_dir}"
        )

        shutil.copytree(source_path, target_dir)

        progress.info(f"Installing package '{package_name}' in {target_dir}")

        if install_command:
            self.install_project(target_dir, install_command=install_command)
        elif (target_dir / "uv.lock").exists():
            self.install_project(target_dir, extras=extras, use_editable_installation=use_editable_installation)
        else:
            local_dep_paths, patched_from_walk = self._resolve_local_paths(
                project_path=target_dir,
                packages_root=repositories_root / "packages",
                patched_packages_root=repositories_root / "patched",
                install_patched=install_patched_dependencies,
                extras=extras,
            )
            progress.info(
                f"Pre-installing {len(local_dep_paths)} local dep(s) for "
                f"'{package_name}': {[p.name for p in local_dep_paths]}"
            )
            self._install_with_venv_pip(target_dir, extras, local_dep_paths, use_editable_installation=use_editable_installation)

        # install patched dependencies if any
        dependencies = self.install_patched_dependencies(
            project_path=target_dir,
            packages_root=repositories_root / "packages",
            patched_packages_root=repositories_root / "patched",
            install_patched_dependencies=install_patched_dependencies,
            progress=progress,
        )

        if freeze:
            progress.info(
                f"Applying freeze list for package '{package_name}': {freeze}"
            )
            stdout, stderr = call_executable_quietly(
                [
                    self.uv_executable,
                    "pip",
                    "install",
                    "--force-reinstall",
                    "-U",
                    *freeze,
                ],
                cwd=target_dir,
                env=self.prepare_venv_environment(target_dir),
            )
            log.debug("Freeze output: stdout=%s stderr=%s", stdout, stderr)
            progress.success(f"Freeze list applied for package '{package_name}'")

        return dependencies

    @overload
    def run_in_venv(
        self,
        project_path: Path,
        command: list[str],
        capture_to_file: Path | None = None,
        tee_output: bool = True,
        check_output: Literal[False] = False,
        timeout: float | None = None,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None: ...

    @overload
    def run_in_venv(
        self,
        project_path: Path,
        command: list[str],
        capture_to_file: Path | None = None,
        tee_output: bool = True,
        check_output: Literal[True] = True,
        timeout: float | None = None,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> str: ...

    def run_in_venv(
        self,
        project_path: Path,
        command: list[str],
        capture_to_file: Path | None = None,
        tee_output: bool = True,
        check_output: bool = False,
        timeout: float | None = None,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None | str:
        """Run a command inside the virtual environment.

        :param project_path: Path to the project with virtual environment
        :param command: Command and arguments to execute
        :param capture_to_file: Optional file path to capture command output
        :param tee_output: If True and capture_to_file is set, output to both file and stdout/stderr
        :param timeout: Optional timeout in seconds. None means no timeout.
        :param cwd: Optional working directory, defaults to ``project_path``.
        :param extra_env: Optional environment variables for this command only. They
                          override the ones from the configuration.

        :raises subprocess.CalledProcessError: If the command fails
        :raises subprocess.TimeoutExpired: If the command exceeds the timeout
        """
        environment = self.prepare_venv_environment(project_path)
        if extra_env:
            environment.update(extra_env)
        cwd = cwd or project_path
        if check_output:
            print(f"Checking output of command {command} in directory {cwd}")
            return subprocess.check_output(
                command,
                cwd=cwd,
                env=environment,
                text=True,
            )

        if capture_to_file is None:
            print(f"Running command {command} in directory {cwd}")
            subprocess.run(
                command,
                cwd=cwd,
                env=environment,
                check=True,
                timeout=timeout,
            )
        elif tee_output:
            import shlex

            # Escape each command argument and join them
            escaped_command = " ".join(shlex.quote(arg) for arg in command)

            # Use bash with tee to capture output to file and print to stdout/stderr
            bash_command = f"set -o pipefail; {escaped_command} 2>&1 | tee -a {shlex.quote(str(capture_to_file))}"
            print(f"Running bash command: {bash_command} in directory {cwd}")
            subprocess.run(
                ["bash", "-c", bash_command],
                cwd=cwd,
                env=environment,
                check=True,
                timeout=timeout,
            )
        else:
            with open(capture_to_file, "a") as f:
                subprocess.run(
                    command,
                    cwd=cwd,
                    env=environment,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    check=True,
                    timeout=timeout,
                )
