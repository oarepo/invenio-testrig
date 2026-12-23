# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests for the pip-audit and pnpm audit of the repository."""

import json
from pathlib import Path
from types import SimpleNamespace

from invenio_testrig.cli.audit import (
    _add_python_severity,
    _log_vulnerabilities,
    _pnpm_dependencies,
)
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
    "description": 'xmlattr accepts "spaces" <b>',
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
            "ecosystem": "python",
            "id": "PYSEC-1",
            "aliases": ["CVE-2024-22195"],
            "fix_versions": ["3.1.3"],
            "description": VULN["description"],
            "severity": None,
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
    assert 'title="xmlattr accepts &#34;spaces&#34; &lt;b&gt;"' in html
    assert html.count("<div") == html.count("</div>")


def test_frozen_package_names(tmp_path):
    from invenio_testrig.cli.audit import _frozen_package_names

    freeze = tmp_path / "freeze.txt"
    freeze.write_text(
        "-e file:///work/repo\n"
        "Jinja2==3.1.2\n"
        "my_lib @ file:///work/my-lib\n"
        "# comment\n"
        "\n"
    )
    assert _frozen_package_names(freeze) == {"jinja2", "my-lib"}


def test_check_audited_environment_fails_when_packages_missing(tmp_path):
    import subprocess

    import pytest

    from invenio_testrig.cli.audit import _check_audited_environment

    freeze = tmp_path / "freeze.txt"
    log_file = tmp_path / "log.log"
    audit_file = _write_audit(tmp_path / "audit.json")

    # everything installed was audited (my-local-lib was seen, just skipped)
    freeze.write_text("jinja2==3.1.2\nflask==3.1.0\nmy-local-lib==1.0\n")
    _check_audited_environment(freeze, audit_file, log_file, SilentProgress())

    # pip-audit looked at another interpreter and did not see invenio-app-rdm
    freeze.write_text("jinja2==3.1.2\ninvenio-app-rdm==13.0.0\n")
    with pytest.raises(subprocess.CalledProcessError):
        _check_audited_environment(freeze, audit_file, log_file, SilentProgress())
    assert "invenio-app-rdm" in log_file.read_text()


def test_log_audit_summary_lists_skipped_packages(tmp_path):
    from invenio_testrig.cli.audit import _log_audit_summary

    log_file = tmp_path / "log.log"
    _log_audit_summary(
        _write_audit(tmp_path / "audit.json"), log_file, SilentProgress()
    )

    log = log_file.read_text()
    assert "pip-audit checked 2 of 3 installed packages, 1 with known vulnerabilities." in log
    assert "my-local-lib: Dependency not found on PyPI" in log


def test_pnpm_dependencies():
    # shape of ``pnpm audit --json``, two installed versions of one vulnerable package
    advisory = {
        "id": 1106913,
        "module_name": "lodash",
        "github_advisory_id": "GHSA-35jh-r3h4-6jhm",
        "cves": ["CVE-2021-23337"],
        "patched_versions": ">=4.17.21",
        "title": "Command Injection in lodash",
        "severity": "high",
        "findings": [{"version": "4.17.15"}, {"version": "4.17.20"}],
    }
    unfixed = {"id": 2, "module_name": "lodash", "patched_versions": "<0.0.0",
               "title": "No fix", "findings": [{"version": "4.17.15"}]}

    dependencies = _pnpm_dependencies({"advisories": {"1": advisory, "2": unfixed}})

    assert [(d["name"], d["version"], d["ecosystem"]) for d in dependencies] == [
        ("lodash", "4.17.15", "javascript"),
        ("lodash", "4.17.20", "javascript"),
    ]
    assert dependencies[0]["vulns"] == [
        {
            "id": "GHSA-35jh-r3h4-6jhm",
            "aliases": ["CVE-2021-23337"],
            "fix_versions": [">=4.17.21"],
            "description": "Command Injection in lodash",
            "severity": "high",
        },
        {
            "id": "2",
            "aliases": [],
            "fix_versions": [],
            "description": "No fix",
            "severity": None,
        },
    ]
    assert _pnpm_dependencies({}) == []


def test_add_python_severity(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "invenio_testrig.cli.audit._osv_severity",
        lambda ids: "moderate" if "GHSA-h5c8-rqwp-cp95" in ids else None,
    )
    audit_file = _write_audit(
        tmp_path / "audit.json",
        {
            "dependencies": [
                {
                    "name": "jinja2",
                    "vulns": [{**VULN, "aliases": ["GHSA-h5c8-rqwp-cp95"]}, VULN],
                },
                # pnpm entries already have it
                {"name": "lodash", "vulns": [{"id": "GHSA-x", "severity": "high"}]},
            ]
        },
    )

    _add_python_severity(audit_file)

    deps = json.loads(audit_file.read_text())["dependencies"]
    assert [v["severity"] for v in deps[0]["vulns"]] == ["moderate", None]
    assert deps[1]["vulns"][0]["severity"] == "high"


def test_parse_audit_file_keeps_versions_and_all_fields(tmp_path):
    vuln = {"id": "GHSA-1", "severity": "high", "future_field": 1}
    audit_file = _write_audit(
        tmp_path / "audit.json",
        {
            "dependencies": [
                {"name": "lodash", "version": "1", "ecosystem": "javascript", "vulns": [vuln]},
                {"name": "lodash", "version": "2", "ecosystem": "javascript", "vulns": [vuln]},
            ]
        },
    )

    vulnerabilities = parse_audit_file(audit_file)

    assert [v["version"] for v in vulnerabilities] == ["1", "2"]
    assert vulnerabilities[0]["severity"] == "high"
    assert vulnerabilities[0]["future_field"] == 1
