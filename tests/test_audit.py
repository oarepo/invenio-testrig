# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests for the pip-audit of the repository."""

import json
from pathlib import Path
from types import SimpleNamespace

from invenio_testrig.cli.audit import _log_vulnerabilities
from invenio_testrig.cli.report.data import (
    load_audit_vulnerabilities,
    parse_audit_file,
)
from invenio_testrig.cli.report.report_utils import get_jinja_template
from invenio_testrig.progress import SilentProgress

VULN = {
    "id": "PYSEC-1",
    "fix_versions": ["3.1.3"],
    "aliases": ["CVE-2024-22195"],
    "description": "xmlattr accepts spaces",
}

AUDIT_OUTPUT = {
    "dependencies": [
        # pip-audit lists the same vulnerability more than once
        {"name": "jinja2", "version": "3.1.2", "vulns": [VULN, VULN]},
        {"name": "flask", "version": "3.1.0", "vulns": []},
        {"name": "my-local-lib", "skip_reason": "Dependency not found on PyPI"},
    ],
    "fixes": [],
}


def _write_audit(path: Path, content=AUDIT_OUTPUT) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content))
    return path


def test_parse_audit_file(tmp_path):
    vulnerabilities = parse_audit_file(_write_audit(tmp_path / "audit.json"))

    assert vulnerabilities == [
        {
            "package": "jinja2",
            "version": "3.1.2",
            "id": "PYSEC-1",
            "aliases": ["CVE-2024-22195"],
            "fix_versions": ["3.1.3"],
            "description": "xmlattr accepts spaces",
        }
    ]


def test_parse_audit_file_missing_or_broken(tmp_path):
    assert parse_audit_file(tmp_path / "missing.json") == []
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert parse_audit_file(broken) == []


def test_load_audit_vulnerabilities_uses_variant_that_ran(tmp_path):
    _write_audit(tmp_path / "audit" / "original_audit.json")
    ran_original = SimpleNamespace(
        patched=SimpleNamespace(status="skipped"),
        original=SimpleNamespace(status="failed"),
    )
    ran_patched = SimpleNamespace(
        patched=SimpleNamespace(status="success"),
        original=SimpleNamespace(status="pending"),
    )

    assert len(load_audit_vulnerabilities(ran_original, tmp_path)) == 1
    assert load_audit_vulnerabilities(ran_patched, tmp_path) == []
    assert load_audit_vulnerabilities(None, tmp_path) == []


def test_log_vulnerabilities_appends_to_log(tmp_path):
    log_file = tmp_path / "patched_log.log"
    log_file.write_text("pip-audit output\n")

    _log_vulnerabilities(
        _write_audit(tmp_path / "patched_audit.json"), log_file, SilentProgress()
    )

    log = log_file.read_text()
    assert log.startswith("pip-audit output\n")
    assert "Found 1 known vulnerabilities" in log
    assert "jinja2==3.1.2: PYSEC-1 (fixed in: 3.1.3)" in log


def test_report_template_shows_audit(tmp_path):
    status = SimpleNamespace(status="failed", dependencies=[])
    reference = SimpleNamespace(
        package="repo", github_url="https://github.com/org/repo", actual_version=None
    )
    repository = SimpleNamespace(
        info=SimpleNamespace(reference=reference),
        artefact_dir="artifacts/repo",
        patched=status,
        original=status,
    )
    audit = SimpleNamespace(
        info=repository.info,
        artefact_dir="artifacts/audit",
        patched=status,
        original=SimpleNamespace(status="skipped", dependencies=[]),
    )

    html = get_jinja_template("report.html").render(
        packages=[],
        repository=repository,
        repository_e2e=None,
        repository_audit=audit,
        audit_vulnerabilities=parse_audit_file(
            _write_audit(tmp_path / "audit.json")
        ),
    )

    assert "Audit Result" in html
    assert "1 vulnerability" in html
    assert "jinja2==3.1.2" in html
    assert "artifacts/audit/patched_audit.json" in html
