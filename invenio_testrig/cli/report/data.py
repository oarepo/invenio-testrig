# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Test artifact data loading."""

import json
from pathlib import Path
from typing import Any

from invenio_testrig.cli.report.playwright import load_playwright_report
from invenio_testrig.cli.utils import test_artifact_paths
from invenio_testrig.config import Config
from invenio_testrig.progress import Progress
from invenio_testrig.report import (
    ExecutionStatus,
    ReportPackageData,
    load_execution_status,
)


def load_test_artifacts(
    config: Config, artefacts_path: Path, progress: Progress
) -> list[ReportPackageData]:
    """Load test artifacts from the artifacts directory.

    Scans the artifacts directory for test execution status files and loads
    them into ReportPackageData structures for report generation.

    :param config: Configuration containing tested packages information
    :param artefacts_path: Path to the directory containing test artifacts
    :param progress: Progress reporter for status updates

    :return: List of :class:`~invenio_testrig.types.ReportPackageData` with test
        execution status for each package, sorted by result priority
    """

    package_data: dict[str, ReportPackageData] = {
        package_name: ReportPackageData(
            info=package_info,
            artefact_dir=f"artifacts/{package_name}",
            patched=ExecutionStatus(status="pending", package=package_info),
            original=ExecutionStatus(status="pending", package=package_info),
        )
        for package_name, package_info in config.runtime.tested_packages.items()
    }

    if not artefacts_path.exists():
        progress.warning(f"Artifacts path does not exist: {artefacts_path}")
        return sorted(
            package_data.values(), key=lambda p: (4, p.info.reference.package)
        )

    dir_items = list(artefacts_path.iterdir())

    for package_dir in dir_items:
        package_name = package_dir.name

        if package_name not in package_data:
            progress.warning(
                f"Found artefacts for package '{package_name}' which is not in the config, skipping"
            )
            continue
        if package_dir.is_dir():
            status_files = list(package_dir.glob("*_status.json"))
            # the directory is present, thus the package is not pending
            package_data[package_name].patched.status = "skipped"
            package_data[package_name].original.status = "skipped"
            package_data[package_name].has_patched_junit = test_artifact_paths(
                package_dir, "patched"
            ).junit_file.exists()
            package_data[package_name].has_original_junit = test_artifact_paths(
                package_dir, "original"
            ).junit_file.exists()

            # now overwrite with actual status if status files are present
            for status_file in status_files:
                loaded_status = load_execution_status(status_file)
                match status_file.stem:
                    case "patched_status":
                        package_data[package_name].patched = loaded_status
                    case "original_status":
                        package_data[package_name].original = loaded_status
                    case _:
                        progress.warning(
                            f"Found unexpected status file '{status_file.name}' for package '{package_name}', skipping"
                        )

    # Sort results: failed first, then success, then skipped; within each group, sort by package name
    def sort_key(pkg: ReportPackageData) -> tuple[int, str]:
        """Generate sort key: (priority, package_name)."""
        patched_status = pkg.patched.status
        if patched_status == "failed":
            priority = 0  # Failed packages first
        elif patched_status == "success":
            priority = 1  # Success packages second
        else:  # skipped or any other status
            original_status = pkg.original.status
            if original_status == "failed":
                priority = 2  # Failed packages first (even if patched was skipped)
            elif original_status == "success":
                priority = 3  # Success packages second (even if patched was skipped)
            else:
                priority = 4  # Skipped/other packages last
        return (priority, pkg.info.reference.package)

    return sorted(package_data.values(), key=sort_key)


def _load_repository_level_artifact(
    config: Config, artefacts_path: Path, subdir: str, progress: Progress
) -> ReportPackageData:
    """Load the status of a repository-level run (tests, e2e, audit) from ``artifacts/<subdir>``.

    Both variants are ``pending`` while the directory does not exist. When it exists,
    a variant without a status file is ``skipped``, unless the run crashed before saving
    the status (it left other files, or there is no status file at all): then it is
    ``failed``. Intentionally skipped runs save a ``skipped`` status.
    """
    run_dir = artefacts_path / subdir
    repo_info = config.user.seed_repository.as_tested_package_info()

    data = ReportPackageData(
        info=repo_info,
        artefact_dir=f"artifacts/{subdir}",
        patched=ExecutionStatus(status="pending", package=repo_info),
        original=ExecutionStatus(status="pending", package=repo_info),
    )

    if not run_dir.exists():
        progress.warning(f"Artifacts directory does not exist: {run_dir}")
        return data

    # The directory is present, thus the run is not pending
    status_files = list(run_dir.glob("*_status.json"))
    for variant, execution in (("patched", data.patched), ("original", data.original)):
        crashed = any(run_dir.glob(f"{variant}_*"))
        execution.status = "failed" if crashed else "skipped"
    if not status_files:
        progress.warning(f"No status file in {run_dir}, the run crashed")
        if data.original.status != "failed":
            data.patched.status = "failed"

    # Now overwrite with actual status if status files are present
    for status_file in status_files:
        loaded_status = load_execution_status(status_file)
        match status_file.stem:
            case "patched_status":
                data.patched = loaded_status
            case "original_status":
                data.original = loaded_status
            case _:
                progress.warning(
                    f"Found unexpected status file '{status_file.name}' in {subdir} artifacts, skipping"
                )

    return data


def load_repository_e2e_artifact(
    config: Config, artefacts_path: Path, progress: Progress
) -> ReportPackageData | None:
    """Load repository e2e test artifacts from ``artifacts/e2e``.

    :return: :class:`~invenio_testrig.types.ReportPackageData` with repository
        e2e test execution status, or None if no e2e tests configured
    """
    if not config.user.seed_repository.e2e:
        return None
    return _load_repository_level_artifact(config, artefacts_path, "e2e", progress)


def load_repository_artifact(
    config: Config, artefacts_path: Path, progress: Progress
) -> ReportPackageData | None:
    """Load repository test artifacts from ``artifacts/repo``.

    :return: :class:`~invenio_testrig.types.ReportPackageData` with repository
        test execution status, or None if no repository tests configured
    """
    if not config.user.seed_repository.git:
        return None
    return _load_repository_level_artifact(config, artefacts_path, "repo", progress)


def load_repository_audit_artifact(
    config: Config, artefacts_path: Path, progress: Progress
) -> ReportPackageData | None:
    """Load the pip-audit result of the repository from ``artifacts/audit``.

    :return: :class:`~invenio_testrig.types.ReportPackageData` with the audit
        status, or None if the audit is disabled or no repository is configured
    """
    if not config.user.audit or not config.user.seed_repository.git:
        return None
    return _load_repository_level_artifact(config, artefacts_path, "audit", progress)


def parse_audit_file(audit_file: Path) -> list[dict]:
    """Return the vulnerabilities from the audit json (pip-audit format), one entry per vulnerability.

    A missing or unreadable file gives an empty list.
    """
    try:
        result = json.loads(audit_file.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    # pip-audit may list the same vulnerability more than once, keep the first one
    vulnerabilities: dict[tuple, dict] = {}
    for dependency in result.get("dependencies", []):
        ecosystem = dependency.get("ecosystem", "python")
        for vuln in dependency.get("vulns", []):
            vulnerabilities.setdefault(
                (ecosystem, dependency["name"], dependency.get("version"), vuln.get("id")),
                {
                    "package": dependency["name"],
                    "version": dependency.get("version"),
                    "ecosystem": ecosystem,
                    "description": None,
                    "severity": None,
                    # all fields of the vulnerability, so new ones reach the report
                    **vuln,
                    "aliases": vuln.get("aliases") or [],
                    "fix_versions": vuln.get("fix_versions") or [],
                },
            )
    return list(vulnerabilities.values())


def load_audit_vulnerabilities(
    audit_result: ReportPackageData | None, artefacts_path: Path
) -> list[dict]:
    """Return the vulnerabilities found by the audit run that produced ``audit_result``."""
    if audit_result is None:
        return []
    variant = _shown_variant(audit_result)
    return parse_audit_file(artefacts_path / "audit" / f"{variant}_audit.json")


def _shown_variant(result: ReportPackageData) -> str:
    """Return the variant shown in the report: patched, or original if patched did not run."""
    return (
        "patched"
        if result.patched.status not in ("skipped", "pending")
        else "original"
    )


def load_e2e_tests(
    e2e_result: ReportPackageData | None, artefacts_path: Path, progress: Progress
) -> dict[str, Any] | None:
    """Return the results of the e2e tests, read from their Playwright HTML report.

    :return: See :func:`~invenio_testrig.cli.report.playwright.load_playwright_report`,
        with ``report_dir`` (relative to the testrig report) added; only ``report_dir`` if
        the Playwright report can not be read. None if there is no Playwright report,
        e.g. because the server did not start.
    """
    if e2e_result is None:
        return None
    directory = f"{_shown_variant(e2e_result)}_playwright-report"
    report_dir = artefacts_path / "e2e" / directory
    if not (report_dir / "index.html").exists():
        return None
    result: dict[str, Any] = {"report_dir": f"{e2e_result.artefact_dir}/{directory}"}
    try:
        result |= load_playwright_report(report_dir)
    except Exception as e:
        # the format is internal to Playwright: its change must not break the report
        progress.warning(f"Can not read {report_dir}: {type(e).__name__}: {e}")
    return result
