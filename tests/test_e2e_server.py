# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Tests for starting and stopping the e2e server."""

import subprocess
import sys

import psutil

# like invenio-e2e-run-server: workers in the background, stopped with "kill 0"
SERVER = """
trap 'kill 0' EXIT
sleep 60 &
echo "worker $!"
echo ready
sleep 60
"""

# Runs in a separate process: a regression kills the whole process group.
TESTRIG = """
import os, sys, time
from pathlib import Path
from invenio_testrig.cli.e2e_test import start_server, stop_server

log_file = Path(sys.argv[1])
with log_file.open("w") as log:
    handle = start_server(["bash", "-c", sys.argv[2]], Path.cwd(), dict(os.environ), log)
    deadline = time.monotonic() + 20
    while "ready" not in log_file.read_text() and time.monotonic() < deadline:
        time.sleep(0.05)
    stop_server(handle)
print("testrig survived")
"""


def test_stopping_server_does_not_kill_testrig(tmp_path):
    log_file = tmp_path / "server.log"
    result = subprocess.run(
        [sys.executable, "-c", TESTRIG, str(log_file), SERVER],
        capture_output=True,
        text=True,
        timeout=50,
        start_new_session=True,
    )

    assert result.returncode == 0, result.stderr
    assert "testrig survived" in result.stdout
    worker = int(log_file.read_text().split("worker ")[1].split()[0])
    assert not psutil.pid_exists(worker)
