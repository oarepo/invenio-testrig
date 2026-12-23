# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Security audit of the packages installed in the seed repository.

Installs the seed repository (optionally with the patched packages) and runs
``pip-audit`` against its virtual environment and ``pnpm audit`` against the
javascript packages of its invenio instance (``<instance>/assets``). Both results
go to a single json file in pip-audit's format, each package tagged with its
``ecosystem`` (python/javascript). The run fails when any package has a known
vulnerability.
"""

import json
import re
import subprocess
import urllib.request
from pathlib import Path

import click
from packaging.utils import canonicalize_name

from invenio_testrig.cli.base import (
    with_config,
    with_debug,
    with_progress,
    with_verbose,
)
from invenio_testrig.cli.report.data import parse_audit_file
from invenio_testrig.cli.utils import test_run_context
from invenio_testrig.config import Config, TestedPackageInfo
from invenio_testrig.progress import Progress
from invenio_testrig.python_api import PythonAPI

from .repo_test import (
    cmd_repo,
    install_repository_with_patches,
    repository_artifact_paths,
    save_freeze,
    save_skipped_status,
)


@cmd_repo.command("audit")
@click.option("--ignore-uv-lock", is_flag=True, default=False)
@click.option("--apply-patches", is_flag=True, default=False)
@with_progress
@with_config
@with_verbose
@with_debug
def cmd_repo_audit(
    config: Config, progress: Progress, ignore_uv_lock: bool, apply_patches: bool
):
    """Audit packages installed in the repository with pip-audit and pnpm audit."""
    paths = repository_artifact_paths(config, "audit", apply_patches)
    variant = "patched" if apply_patches else "original"
    audit_file = paths.status_file.parent / f"{variant}_audit.json"

    if not config.user.audit or not config.user.seed_repository.git:
        save_skipped_status(
            config,
            paths,
            progress,
            "Audit is disabled or no seed repository is configured.",
        )
        return

    audited_repository_path = config.workdir / "audited-repo"
    patched_dependencies: list[TestedPackageInfo] = []
    repo_info = config.user.seed_repository.as_tested_package_info()

    python_api = PythonAPI(config.user.env)
    # Must not be resolved: .venv/bin/python is a symlink to the base interpreter,
    # which does not see the venv's packages.
    venv_python = (audited_repository_path / ".venv" / "bin" / "python").absolute()

    with test_run_context(
        paths=paths,
        package_info=repo_info,
        dependencies=patched_dependencies,
        timeout_cmd=["uvx", "pip-audit"],
        timeout_minutes=config.user.test_timeout,
        label="repository audit",
        progress=progress,
    ):
        # inside the context, so that a failed installation is reported as well
        patched_dependencies.extend(
            install_repository_with_patches(
                config, audited_repository_path, ignore_uv_lock, apply_patches, progress
            )
        )
        save_freeze(config, audited_repository_path, paths.freeze_file)
        # pip-audit inspects the environment through its pip, which uv venvs don't have
        python_api.run_in_venv(audited_repository_path, ["uv", "pip", "install", "pip"])
        timeout = config.user.test_timeout * 60 if config.user.test_timeout else None
        pip_audit_error = None
        try:
            try:
                # The result goes to a json file (shown in the report), pip-audit's own
                # messages go to the log; -v lists every audited package there.
                python_api.run_in_venv(
                    audited_repository_path,
                    [
                        "uvx",
                        "pip-audit",
                        "--verbose",
                        "--desc",
                        "--format",
                        "json",
                        "--output",
                        str(audit_file),
                        "--progress-spinner",
                        "off",
                    ],
                    capture_to_file=paths.log_file,
                    tee_output=True,
                    extra_env={"PIPAPI_PYTHON_LOCATION": str(venv_python)},
                    timeout=timeout,
                )
            except subprocess.CalledProcessError as e:
                # found vulnerabilities - still run pnpm audit so both get reported
                pip_audit_error = e
            _pnpm_audit(
                python_api,
                audited_repository_path,
                audit_file,
                paths.log_file,
                progress,
                timeout,
            )
        finally:
            _add_python_severity(audit_file)
            _log_audit_summary(audit_file, paths.log_file, progress)
            _log_vulnerabilities(audit_file, paths.log_file, progress)
        if pip_audit_error:
            raise pip_audit_error

        _check_audited_environment(
            paths.freeze_file, audit_file, paths.log_file, progress
        )

    progress.success("Repository audit found no known vulnerabilities")


def _pnpm_audit(
    python_api: PythonAPI,
    repository_path: Path,
    audit_file: Path,
    log_file: Path,
    progress: Progress,
    timeout: float | None,
) -> None:
    """Run ``pnpm audit`` on the instance assets and merge the result into ``audit_file``.

    The javascript packages are added to pip-audit's ``dependencies`` (only the
    vulnerable ones, pnpm audit does not list the others); every dependency gets an
    ``ecosystem`` tag.

    :raises subprocess.CalledProcessError: If pnpm audit found vulnerabilities or failed.
    """
    # package.json of the instance, generated from the installed packages' webpack bundles
    python_api.run_in_venv(
        repository_path,
        ["invenio", "webpack", "create"],
        capture_to_file=log_file,
        timeout=timeout,
    )
    # normally .venv/var/instance/assets, but INVENIO_INSTANCE_PATH etc. may move it
    assets_path = Path(
        python_api.run_in_venv(
            repository_path,
            [
                "python",
                "-c",
                (
                    "from invenio_app.factory import create_app; "
                    "print(create_app().config['WEBPACKEXT_PROJECT_BUILDDIR'])"
                ),
            ],
            check_output=True,
        ).splitlines()[-1]
    )
    # pnpm audit only needs the lockfile, no need to download the packages
    python_api.run_in_venv(
        repository_path,
        ["pnpm", "install", "--lockfile-only"],
        capture_to_file=log_file,
        cwd=assets_path,
        timeout=timeout,
    )
    pnpm = subprocess.run(
        ["pnpm", "audit", "--json"],
        check=False,
        cwd=assets_path,
        env=python_api.prepare_venv_environment(repository_path),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    try:
        pnpm_result = json.loads(pnpm.stdout)
    except json.JSONDecodeError:
        pnpm_result = {}
    dependencies = _pnpm_dependencies(pnpm_result)
    try:
        result = json.loads(audit_file.read_text())
    except (OSError, json.JSONDecodeError):
        result = {"dependencies": []}
    for dependency in result["dependencies"]:
        dependency.setdefault("ecosystem", "python")
    result["dependencies"].extend(dependencies)
    audit_file.write_text(json.dumps(result, indent=2))

    message = (
        f"pnpm audit checked "
        f"{pnpm_result.get('metadata', {}).get('totalDependencies', '?')} javascript "
        f"packages in {assets_path}, {len(dependencies)} with known vulnerabilities."
    )
    if pnpm.returncode and not dependencies:
        # failed for another reason than vulnerabilities, keep its output for debugging
        message += f"\npnpm audit failed:\n{pnpm.stdout}\n{pnpm.stderr}"
    progress.info(message)
    with open(log_file, "a") as f:
        f.write("\n" + message + "\n")
    if pnpm.returncode:
        raise subprocess.CalledProcessError(pnpm.returncode, pnpm.args)


def _pnpm_dependencies(pnpm_result: dict) -> list[dict]:
    """Convert ``pnpm audit --json`` output to pip-audit's ``dependencies`` entries."""
    dependencies: dict[tuple[str, str], dict] = {}
    for advisory in pnpm_result.get("advisories", {}).values():
        patched = advisory.get("patched_versions")
        for finding in advisory.get("findings", []):
            dependency = dependencies.setdefault(
                (advisory["module_name"], finding["version"]),
                {
                    "name": advisory["module_name"],
                    "version": finding["version"],
                    "ecosystem": "javascript",
                    "vulns": [],
                },
            )
            dependency["vulns"].append(
                {
                    "id": advisory.get("github_advisory_id") or str(advisory["id"]),
                    "aliases": advisory.get("cves") or [],
                    # "<0.0.0" is how the advisories say "no fix"
                    "fix_versions": [patched] if patched and patched != "<0.0.0" else [],
                    "description": advisory.get("title"),
                    "severity": advisory.get("severity"),
                }
            )
    return list(dependencies.values())


def _add_python_severity(audit_file: Path) -> None:
    """Add ``severity`` (low/moderate/high/critical or None) to pip-audit's vulnerabilities.

    pip-audit does not output it, so it is taken from the GitHub advisory in OSV,
    the same scale pnpm audit uses.
    """
    try:
        result = json.loads(audit_file.read_text())
    except (OSError, json.JSONDecodeError):
        return
    for dependency in result.get("dependencies", []):
        for vuln in dependency.get("vulns", []):
            if "severity" not in vuln:
                vuln["severity"] = _osv_severity([vuln["id"], *vuln.get("aliases", [])])
    audit_file.write_text(json.dumps(result, indent=2))


def _osv_severity(ids: list[str]) -> str | None:
    """Return the GitHub severity of the first GHSA in ``ids``, None when unknown."""
    ghsa = next((i for i in ids if i.startswith("GHSA-")), None)
    if not ghsa:
        return None
    try:
        with urllib.request.urlopen(f"https://api.osv.dev/v1/vulns/{ghsa}", timeout=30) as r:
            severity = json.load(r).get("database_specific", {}).get("severity")
    except (OSError, ValueError):
        # the severity is informative only, never fail the audit because of it
        return None
    return severity.lower() if severity else None


def _check_audited_environment(
    freeze_file: Path, audit_file: Path, log_file: Path, progress: Progress
) -> None:
    """Fail when pip-audit did not see the packages installed in the venv.

    Guards against a silent pass when pip-audit inspects another interpreter
    than the repository's venv.

    :raises subprocess.CalledProcessError: If installed packages are missing from the audit.
    """
    missing = sorted(_frozen_package_names(freeze_file) - _audited_package_names(audit_file))
    if not missing:
        return
    message = (
        f"pip-audit did not audit {len(missing)} package(s) installed in the repository, "
        f"it probably inspected another environment: {', '.join(missing)}"
    )
    progress.error(message)
    with open(log_file, "a") as f:
        f.write("\n" + message + "\n")
    raise subprocess.CalledProcessError(returncode=1, cmd=["uvx", "pip-audit"])


def _frozen_package_names(freeze_file: Path) -> set[str]:
    """Return the names in ``uv pip freeze`` output (``-e`` lines have no name and are skipped)."""
    names = set()
    for line in freeze_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        names.add(canonicalize_name(re.split(r"\s*(?:==|@)", line, maxsplit=1)[0]))
    return names


def _audited_package_names(audit_file: Path) -> set[str]:
    """Return the names of all packages pip-audit saw, including the skipped ones."""
    try:
        result = json.loads(audit_file.read_text())
    except (OSError, json.JSONDecodeError):
        return set()
    return {
        canonicalize_name(d["name"])
        for d in result.get("dependencies", [])
        if d.get("ecosystem") != "javascript"
    }


def _log_audit_summary(audit_file: Path, log_file: Path, progress: Progress) -> None:
    """Print how many packages were checked and which ones pip-audit could not check.

    Skipped packages (typically local or patched packages that are not on PyPI) are
    listed explicitly, as their vulnerabilities are unknown.
    """
    try:
        dependencies = json.loads(audit_file.read_text()).get("dependencies", [])
    except (OSError, json.JSONDecodeError):
        return
    # javascript packages are summarized by _pnpm_audit
    dependencies = [d for d in dependencies if d.get("ecosystem") != "javascript"]
    skipped = [d for d in dependencies if "skip_reason" in d]
    vulnerable = [d for d in dependencies if d.get("vulns")]
    lines = [
        f"pip-audit checked {len(dependencies) - len(skipped)} of {len(dependencies)} "
        f"installed packages, {len(vulnerable)} with known vulnerabilities."
    ]
    if skipped:
        lines.append(f"Not checked ({len(skipped)}):")
        lines.extend(f"  {d['name']}: {d['skip_reason']}" for d in skipped)
    message = "\n".join(lines)
    progress.info(message)
    with open(log_file, "a") as f:
        f.write("\n" + message + "\n")


def _log_vulnerabilities(audit_file: Path, log_file: Path, progress: Progress) -> None:
    """Print the vulnerabilities from pip-audit's json output and append them to the log."""
    vulnerabilities = parse_audit_file(audit_file)
    if not vulnerabilities:
        return
    lines = [
        f"[{v['ecosystem']}] {v['package']}=={v['version']}: {v['id']} "
        f"(fixed in: {', '.join(v['fix_versions']) or 'no fix available'})"
        for v in vulnerabilities
    ]
    message = f"Found {len(lines)} known vulnerabilities:\n" + "\n".join(lines)
    progress.error(message)
    with open(log_file, "a") as f:
        f.write("\n" + message + "\n")
