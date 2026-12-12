# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests for the configurable ``install`` command."""

import os
import stat

import pytest

from invenio_testrig.python_api import PythonAPI

RUN_SH = """#!/usr/bin/env bash
set -e
echo "$1 $MY_VAR" > called.txt
if [ "$1" = "venv" ]; then
    mkdir -p "$VIRTUAL_ENV/bin"
    ln -s "$(command -v python3)" "$VIRTUAL_ENV/bin/python"
fi
"""


@pytest.fixture
def project(tmp_path):
    (tmp_path / "run.sh").write_text(RUN_SH)
    os.chmod(tmp_path / "run.sh", stat.S_IRWXU)
    # would be used by the built-in strategy, must be ignored
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\nversion='1'\n")
    return tmp_path


def test_install_command_replaces_builtin_install(project):
    api = PythonAPI({"MY_VAR": "from-config"})
    api.install_project(project, install_command=["./run.sh", "venv"])

    assert (project / "called.txt").read_text().strip() == "venv from-config"
    assert (project / ".venv" / "bin" / "python").exists()


def test_install_command_must_create_venv(project):
    api = PythonAPI({"MY_VAR": ""})
    with pytest.raises(RuntimeError, match="did not create a virtual environment"):
        api.install_project(project, install_command=["./run.sh", "install"])
