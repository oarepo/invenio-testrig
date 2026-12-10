# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Security audit of the packages installed in the seed repository.

Installs the seed repository (optionally with the patched packages) and runs
``pip-audit`` against its virtual environment. The run fails when any installed
package has a known vulnerability.
"""

import json
import re
import subprocess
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
from invenio_testrig.config import Config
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
    """Audit packages installed in the repository with pip-audit."""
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
    patched_dependencies = install_repository_with_patches(
        config, audited_repository_path, ignore_uv_lock, apply_patches, progress
    )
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
        save_freeze(config, audited_repository_path, paths.freeze_file)
        # pip-audit inspects the environment through its pip, which uv venvs don't have
        python_api.run_in_venv(audited_repository_path, ["uv", "pip", "install", "pip"])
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
                timeout=(
                    config.user.test_timeout * 60 if config.user.test_timeout else None
                ),
            )
        finally:
            _log_audit_summary(audit_file, paths.log_file, progress)
            _log_vulnerabilities(audit_file, paths.log_file, progress)

        _check_audited_environment(
            paths.freeze_file, audit_file, paths.log_file, progress
        )

    progress.success("Repository audit found no known vulnerabilities")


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
    return {canonicalize_name(d["name"]) for d in result.get("dependencies", [])}


def _log_audit_summary(audit_file: Path, log_file: Path, progress: Progress) -> None:
    """Print how many packages were checked and which ones pip-audit could not check.

    Skipped packages (typically local or patched packages that are not on PyPI) are
    listed explicitly, as their vulnerabilities are unknown.
    """
    try:
        dependencies = json.loads(audit_file.read_text()).get("dependencies", [])
    except (OSError, json.JSONDecodeError):
        return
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
        f"{v['package']}=={v['version']}: {v['id']} "
        f"(fixed in: {', '.join(v['fix_versions']) or 'no fix available'})"
        for v in vulnerabilities
    ]
    message = f"Found {len(lines)} known vulnerabilities:\n" + "\n".join(lines)
    progress.error(message)
    with open(log_file, "a") as f:
        f.write("\n" + message + "\n")
