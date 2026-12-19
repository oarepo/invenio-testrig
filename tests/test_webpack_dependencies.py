# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests for collecting npm dependencies of the installed webpack bundles."""

import subprocess
import sys

import pytest

from invenio_testrig.python_api import PythonAPI

# minimal stand-ins for pywebpack.WebpackBundle and invenio_assets.WebpackThemeBundle
WEBPACK_PY = """
class Bundle:
    def __init__(self, **deps):
        self.dependencies = {
            "dependencies": deps.get("dependencies", {}),
            "devDependencies": {},
            "peerDependencies": {},
        }

class ThemeBundle:
    def __init__(self, themes):
        self.themes = {name: Bundle(**kw) for name, kw in themes.items()}

    def __getattr__(self, attr):  # like invenio-assets outside app context
        raise RuntimeError("working outside of application context")

themed = ThemeBundle({"semantic-ui": {"dependencies": {"hugerte": "^1.0.10"}}})
plain = Bundle(dependencies={"react": "^18.3.1"})
"""

ENTRY_POINTS = """
[invenio_assets.webpack]
themed = fakepkg.webpack:themed
plain = fakepkg.webpack:plain
broken = fakepkg.missing:theme
"""


@pytest.fixture
def project(tmp_path):
    subprocess.check_call([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / ".venv")])
    python = tmp_path / ".venv" / "bin" / "python"
    purelib = subprocess.check_output(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        text=True,
    ).strip()
    site = tmp_path / ".venv" / purelib.split(".venv/", 1)[1]
    (site / "fakepkg").mkdir()
    (site / "fakepkg" / "__init__.py").write_text("")
    (site / "fakepkg" / "webpack.py").write_text(WEBPACK_PY)
    dist_info = site / "fakepkg-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: fakepkg\nVersion: 1.0\n")
    (dist_info / "entry_points.txt").write_text(ENTRY_POINTS)
    return tmp_path


def test_collects_dependencies_of_all_bundles(project):
    deps = PythonAPI({}).get_webpack_dependencies(project)

    assert deps["themed"] == {
        "distribution": "fakepkg",
        "themes": {
            "semantic-ui": {
                "dependencies": {"hugerte": "^1.0.10"},
                "devDependencies": {},
                "peerDependencies": {},
            }
        },
    }
    assert deps["plain"]["themes"]["*"]["dependencies"] == {"react": "^18.3.1"}
    assert deps["broken"]["distribution"] == "fakepkg"
    assert deps["broken"]["error"].startswith("ModuleNotFoundError")


def test_no_venv_returns_none(tmp_path):
    assert PythonAPI({}).get_webpack_dependencies(tmp_path) is None
