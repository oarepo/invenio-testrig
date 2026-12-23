# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests for the E2E section of the report, read from the Playwright HTML report."""

import base64
import io
import json
import zipfile

import pytest

from invenio_testrig.cli.report import main_report
from invenio_testrig.cli.report.data import load_e2e_tests
from invenio_testrig.config import Github, TestedPackageInfo
from invenio_testrig.progress import SilentProgress
from invenio_testrig.report import ExecutionStatus, ReportPackageData
from invenio_testrig.types import GitReference


def _test(title, outcome, results):
    return {
        "testId": f"f1-{title}",
        "title": title,
        "path": ["Suite"],
        "projectName": "chromium",
        "location": {"file": "../../../invenio-e2e/src/a.ts", "line": 12, "column": 5},
        "outcome": outcome,
        "results": results,
    }


def _result(errors, *attachments):
    return {
        "errors": errors,
        "attachments": [
            {"name": path, "contentType": content_type, "path": f"data/{path}"}
            for path, content_type in attachments
        ]
        + [{"name": "stderr", "contentType": "text/plain", "body": "x"}],
    }


FAILED = {"message": "\x1b[31mError: <b>bad</b>\x1b[39m\ndetails"}


@pytest.fixture
def e2e_result():
    info = TestedPackageInfo(
        reference=GitReference(org="org", repo="repo", package="repo"),
        github_entry=Github(org="org", install=[], test=[]),
    )
    return ReportPackageData(
        info=info,
        artefact_dir="artifacts/e2e",
        patched=ExecutionStatus("failed", info),
        original=ExecutionStatus("skipped", info),
    )


@pytest.fixture
def report_dir(tmp_path):
    """Playwright report with a passed, a flaky and a failed test."""
    report_dir = tmp_path / "e2e" / "patched_playwright-report"
    (report_dir / "data").mkdir(parents=True)
    (report_dir / "data" / "used.webm").write_bytes(b"x" * 5000)
    (report_dir / "data" / "blank.webm").write_bytes(b"x" * 1457)
    (report_dir / "data" / "shot.png").write_bytes(b"x")

    stats = {"total": 3, "expected": 1, "unexpected": 1, "flaky": 1, "skipped": 0}
    tests = [
        _test("ok", "expected", [_result([])]),
        # older Playwright versions have plain strings as errors
        _test("flaky", "flaky", [_result(["Error: once"]), _result([])]),
        _test(
            "<i>broken</i>",
            "unexpected",
            [
                _result([{"message": "Error: first attempt"}]),
                _result(
                    [FAILED],
                    ("blank.webm", "video/webm"),
                    ("used.webm", "video/webm"),
                    ("shot.png", "image/png"),
                    ("missing.png", "image/png"),
                ),
            ],
        ),
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "report.json",
            json.dumps(
                {
                    "stats": stats,
                    "duration": 61000,
                    "errors": [],
                    "files": [{"fileId": "f1", "stats": stats}],
                }
            ),
        )
        archive.writestr("f1.json", json.dumps({"tests": tests}))
    data = base64.b64encode(buffer.getvalue()).decode()
    (report_dir / "index.html").write_text(
        '<script>x.startsWith("data:application/zip;base64,")</script>'
        '<template id="playwrightReportBase64">'
        f"data:application/zip;base64,{data}</template>"
    )
    return report_dir


def test_load_e2e_tests(tmp_path, report_dir, e2e_result):
    result = load_e2e_tests(e2e_result, tmp_path, SilentProgress())

    assert result["report_dir"] == "artifacts/e2e/patched_playwright-report"
    assert (result["total"], result["passed"], result["failed"]) == (3, 1, 1)
    failed, flaky = result["tests"]
    assert failed == {
        "title": "Suite › <i>broken</i>",
        "project": "chromium",
        "file": "invenio-e2e/src/a.ts",
        "line": 12,
        "outcome": "failed",
        "attempts": 2,
        "errors": ["Error: <b>bad</b>\ndetails"],
        "link": "index.html#?testId=f1-%3Ci%3Ebroken%3C/i%3E",
        "screenshots": ["data/shot.png"],
        "videos": ["data/used.webm"],
    }
    # the last attempt passed, the error is of the failed one
    assert (flaky["outcome"], flaky["errors"]) == ("flaky", ["Error: once"])


def test_missing_playwright_report(tmp_path, e2e_result):
    assert load_e2e_tests(e2e_result, tmp_path, SilentProgress()) is None
    assert load_e2e_tests(None, tmp_path, SilentProgress()) is None


@pytest.mark.parametrize(
    "content", ["<html></html>", "data:application/zip;base64,AAAA"]
)
def test_unreadable_playwright_report(tmp_path, report_dir, e2e_result, content):
    (report_dir / "index.html").write_text(content)
    assert load_e2e_tests(e2e_result, tmp_path, SilentProgress()) == {
        "report_dir": "artifacts/e2e/patched_playwright-report"
    }


@pytest.mark.parametrize("state", ["loaded", "unreadable", "missing"])
def test_report_section(tmp_path, monkeypatch, report_dir, e2e_result, state):
    monkeypatch.setattr(main_report, "build_base_jinja_context", lambda config: {})
    if state == "unreadable":
        (report_dir / "index.html").write_text("")
    elif state == "missing":
        (report_dir / "index.html").unlink()

    main_report.generate_report(
        None,
        True,
        [],
        e2e_result,
        e2e_result,
        None,
        report_output_path=tmp_path / "out",
        progress=SilentProgress(),
        e2e_tests=load_e2e_tests(e2e_result, tmp_path, SilentProgress()),
    )

    html = (tmp_path / "out" / "index.html").read_text()
    base = "artifacts/e2e/patched_playwright-report"
    assert (f'"{base}/index.html"' in html) is (state != "missing")
    assert ('id="e2e-tests"' in html) is (state == "loaded")
    if state == "loaded":
        assert "1 failed, 1 flaky, 1 passed" in html
        assert f'"{base}/data/used.webm"' in html
        assert "blank.webm" not in html
        assert "<b>bad</b>" not in html and "&lt;b&gt;bad&lt;/b&gt;" in html
        assert "<i>broken</i>" not in html
        data = json.loads((tmp_path / "out" / "data.json").read_text())
        assert data["e2e_tests"]["failed"] == 1
