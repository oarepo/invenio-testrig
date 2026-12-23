# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests that crashed repository-level runs are reported as failed."""

import json
from types import SimpleNamespace

import pytest

from invenio_testrig.cli import audit, e2e_test, repo_test
from invenio_testrig.cli.report import main_report
from invenio_testrig.cli.report.data import _load_repository_level_artifact
from invenio_testrig.cli.utils import test_artifact_paths as artifact_paths
from invenio_testrig.cli.utils import test_run_context as run_context
from invenio_testrig.config import Github, TestedPackageInfo
from invenio_testrig.progress import SilentProgress
from invenio_testrig.report import (
    ExecutionStatus,
    ReportPackageData,
    load_execution_status,
    save_execution_status,
)
from invenio_testrig.types import GitReference


@pytest.fixture
def repo_info():
    return TestedPackageInfo(
        reference=GitReference(org="org", repo="repo", package="repo"),
        github_entry=Github(org="org", install=[], test=[]),
    )


@pytest.fixture
def config(tmp_path, repo_info):
    return SimpleNamespace(
        workdir=tmp_path,
        workdir_path=lambda name: tmp_path / name,
        user=SimpleNamespace(
            audit=True,
            env={},
            test_timeout=1,
            seed_repository=SimpleNamespace(
                git="org/repo",
                e2e="org/e2e",
                test=["true"],
                as_tested_package_info=lambda: repo_info,
            ),
        ),
    )


def _load(config, subdir="e2e"):
    data = _load_repository_level_artifact(
        config, config.workdir / "artifacts", subdir, SilentProgress()
    )
    return data.patched.status, data.original.status


def test_run_context_records_unexpected_exception(tmp_path, repo_info):
    paths = artifact_paths(tmp_path, "patched")
    dependencies = []
    with pytest.raises(RuntimeError, match="server exited"):
        with run_context(
            paths, repo_info, dependencies, "cmd", 1, "repository", SilentProgress()
        ):
            dependencies.append(repo_info)
            raise RuntimeError("The server exited with 1")

    status = load_execution_status(paths.status_file)
    assert status.status == "failed"
    assert len(status.dependencies) == 1
    assert "RuntimeError: The server exited with 1" in paths.log_file.read_text()


@pytest.mark.parametrize(
    "module,command,subdir",
    [
        (repo_test, repo_test.cmd_repo_test, "repo"),
        (e2e_test, e2e_test.cmd_repo_test, "e2e"),
        (audit, audit.cmd_repo_audit, "audit"),
    ],
)
@pytest.mark.parametrize("apply_patches", [True, False])
def test_failed_installation_is_recorded(
    config, monkeypatch, module, command, subdir, apply_patches
):
    def fail(*args, **kwargs):
        raise ValueError("can not install")

    (config.workdir / "cloned_repos" / "invenio-e2e").mkdir(parents=True)
    monkeypatch.setattr(module, "install_repository_with_patches", fail)
    callback = command.callback
    while hasattr(callback, "__wrapped__"):
        callback = callback.__wrapped__
    kwargs = {"ignore_uv_lock": False, "apply_patches": apply_patches}
    if subdir == "e2e":
        kwargs |= {"thorough_ui": False, "smoketest_ui": True, "a11y_warnings": False}

    with pytest.raises(ValueError, match="can not install"):
        callback(config=config, progress=SilentProgress(), **kwargs)

    expected = ("failed", "skipped") if apply_patches else ("skipped", "failed")
    assert _load(config, subdir) == expected


@pytest.mark.parametrize(
    "files,expected",
    [
        (None, ("pending", "pending")),
        ([], ("failed", "skipped")),
        (["patched_server_log.log"], ("failed", "skipped")),
        (["original_server_log.log"], ("skipped", "failed")),
    ],
)
def test_missing_status_file(config, files, expected):
    run_dir = config.workdir / "artifacts" / "e2e"
    if files is not None:
        run_dir.mkdir(parents=True)
        for name in files:
            (run_dir / name).write_text("log")
    assert _load(config) == expected


@pytest.mark.parametrize("status", ["success", "failed", "skipped"])
def test_saved_status_is_kept(config, repo_info, status):
    run_dir = config.workdir / "artifacts" / "e2e"
    run_dir.mkdir(parents=True)
    (run_dir / "patched_log.log").write_text("log")
    save_execution_status(
        run_dir / "patched_status.json", ExecutionStatus(status, repo_info)
    )
    assert _load(config) == (status, "skipped")


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize(
    "patched,original,has_errors",
    [
        ("failed", "skipped", True),
        ("skipped", "failed", True),
        ("success", "failed", False),
        ("success", "skipped", False),
        ("skipped", "skipped", False),
        ("pending", "pending", False),
    ],
)
def test_overall_status_includes_repository_runs(
    tmp_path, monkeypatch, repo_info, position, patched, original, has_errors
):
    monkeypatch.setattr(main_report, "build_base_jinja_context", lambda config: {})
    results = [None, None, None]
    results[position] = ReportPackageData(
        info=repo_info,
        artefact_dir="artifacts/x",
        patched=ExecutionStatus(patched, repo_info),
        original=ExecutionStatus(original, repo_info),
    )
    main_report.generate_report(
        None, True, [], *results, report_output_path=tmp_path, progress=SilentProgress()
    )
    data = json.loads((tmp_path / "data.json").read_text())
    assert data["has_errors"] is has_errors
    assert data["status"] == ("Complete with Errors" if has_errors else "Complete")
