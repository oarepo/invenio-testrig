# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Reading of the results from the Playwright HTML report.

The HTML report embeds its data as a base64 zip archive: ``report.json`` with the summary
and one ``<fileId>.json`` with the details (attempts, errors, attachments) for each test
file. Reading it needs no extra reporter in the Playwright configuration, which belongs to
the tested repository, and gives the names of the attachments copied to the report.
"""

import base64
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

_EMBEDDED_DATA_RE = re.compile(r"data:application/zip;base64,([A-Za-z0-9+/=]+)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

MAX_ERROR_LENGTH = 3000
"""Longest error message kept, the whole one is in the Playwright report."""

BLANK_VIDEO_SIZE = 2048
"""Videos up to this size (bytes) are of a page that was opened but never used."""


def load_playwright_report(report_dir: Path) -> dict[str, Any]:
    """Return the statistics and the failed and flaky tests of a Playwright HTML report.

    All links are relative to ``report_dir``.

    :param report_dir: Directory with the ``index.html`` of the report.
    :raises Exception: If the report can not be read, e.g. its format has changed.
    """
    match = _EMBEDDED_DATA_RE.search(
        (report_dir / "index.html").read_text(encoding="utf-8")
    )
    if match is None:
        raise ValueError("No data embedded in the Playwright report")

    tests: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(match.group(1)))) as archive:
        report = json.loads(archive.read("report.json"))
        for file in report["files"]:
            if not (file["stats"]["unexpected"] or file["stats"]["flaky"]):
                continue
            details = json.loads(archive.read(f"{file['fileId']}.json"))
            tests.extend(
                _convert_test(test, report_dir)
                for test in details["tests"]
                if test["outcome"] in ("unexpected", "flaky")
            )

    stats = report["stats"]
    return {
        "total": stats["total"],
        "passed": stats["expected"],
        "failed": stats["unexpected"],
        "flaky": stats["flaky"],
        "skipped": stats["skipped"],
        "duration_seconds": round(report.get("duration", 0) / 1000),
        # errors outside of the tests, e.g. a test file that can not be loaded
        "errors": [_error_message(error) for error in report.get("errors", [])],
        # failed first, otherwise in the order of the Playwright report
        "tests": sorted(tests, key=lambda test: test["outcome"] != "failed"),
    }


def _convert_test(test: dict[str, Any], report_dir: Path) -> dict[str, Any]:
    """Convert a failed or flaky test, with the error and files of its last failed attempt."""
    results = test["results"]
    result = next((r for r in reversed(results) if r.get("errors")), None)
    if result is None:
        result = results[-1] if results else {}
    location = test["location"]
    return {
        "title": " › ".join([*test["path"], test["title"]]),
        "project": test["projectName"],
        "file": "/".join(
            part for part in PurePosixPath(location["file"]).parts if part != ".."
        ),
        "line": location["line"],
        "outcome": "failed" if test["outcome"] == "unexpected" else "flaky",
        "attempts": len(results),
        "errors": [_error_message(error) for error in result.get("errors", [])],
        "link": f"index.html#?testId={quote(test['testId'])}",
        "screenshots": _attachments(result, "image/", report_dir),
        "videos": _attachments(result, "video/", report_dir),
    }


def _attachments(
    result: dict[str, Any], content_type: str, report_dir: Path
) -> list[str]:
    """Return the links to the attached files of the given type, without blank videos."""
    paths = [
        attachment["path"]
        for attachment in result.get("attachments", [])
        if attachment["contentType"].startswith(content_type)
        and attachment.get("path")
        and (report_dir / attachment["path"]).is_file()
    ]
    if content_type == "video/":
        used = [p for p in paths if (report_dir / p).stat().st_size > BLANK_VIDEO_SIZE]
        paths = used or paths
    return [quote(path) for path in paths]


def _error_message(error: dict[str, Any] | str) -> str:
    """Return the message of an error (a plain string in older Playwright versions)."""
    message = error if isinstance(error, str) else error.get("message") or ""
    message = _ANSI_RE.sub("", message).strip()
    if len(message) > MAX_ERROR_LENGTH:
        message = f"{message[:MAX_ERROR_LENGTH]}\n... [truncated]"
    return message
