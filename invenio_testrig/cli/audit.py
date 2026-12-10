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

from pathlib import Path

import click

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
    venv_python = (audited_repository_path / ".venv" / "bin" / "python").resolve()

    with test_run_context(
        paths=paths,
        package_info=repo_info,
        dependencies=patched_dependencies,
        timeout_cmd=["uvx", "pip-audit"],
        timeout_minutes=config.user.test_timeout,
        label="repository audit",
        progress=progress,
    ):
        # pip-audit inspects the environment through its pip, which uv venvs don't have
        save_freeze(config, audited_repository_path, paths.freeze_file)
        python_api.run_in_venv(audited_repository_path, ["uv", "pip", "install", "pip"])
        try:
            # The result goes to a json file (shown in the report), pip-audit's own
            # messages (e.g. packages that could not be audited) go to the log.
            python_api.run_in_venv(
                audited_repository_path,
                [
                    "uvx",
                    "pip-audit",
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
            _log_vulnerabilities(audit_file, paths.log_file, progress)

    progress.success("Repository audit found no known vulnerabilities")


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
