# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""Test execution command implementation.

Provides the test command that runs package tests for patched and/or unpatched
versions, manages virtual environments, captures test output, and saves
execution status for report generation.
"""

import os
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO

import click
import psutil

from invenio_testrig.cli.base import (
    with_config,
    with_debug,
    with_progress,
    with_verbose,
)
from invenio_testrig.cli.utils import test_run_context
from invenio_testrig.config import Config, TestedPackageInfo
from invenio_testrig.progress import Progress
from invenio_testrig.python_api import PythonAPI

from .repo_test import (
    cmd_repo,
    install_repository_with_patches,
    repository_artifact_paths,
    save_freeze,
    save_skipped_status,
)

# region CLI Command


@cmd_repo.command("e2e")
@click.option("--ignore-uv-lock", is_flag=True, default=False)
@click.option("--apply-patches", is_flag=True, default=False)
@click.option("--thorough-ui", is_flag=True, default=False)
@click.option("--smoketest-ui", is_flag=True, default=False)
@click.option(
    "--a11y-warnings",
    is_flag=True,
    default=False,
    help="Report accessibility violations as warnings instead of failing the tests.",
)
@with_progress
@with_config
@with_verbose
@with_debug
def cmd_repo_test(
    config: Config,
    progress: Progress,
    ignore_uv_lock: bool,
    apply_patches: bool,
    thorough_ui: bool,
    smoketest_ui: bool,
    a11y_warnings: bool,
):
    """Run tests for the given repository."""
    progress.info("Will run E2E tests for the repository")
    progress.info(f"Apply patches: {apply_patches}")
    progress.info(f"Thorough UI: {thorough_ui}")
    progress.info(f"Smoketest UI: {smoketest_ui}")
    progress.info(f"Ignore UV lock: {ignore_uv_lock}")
    progress.info(f"Accessibility violations as warnings: {a11y_warnings}")

    paths = repository_artifact_paths(config, "e2e", apply_patches)
    log_dir = paths.status_file.parent
    variant = "patched" if apply_patches else "original"
    server_log_file = log_dir / f"{variant}_server_log.log"

    if not config.user.seed_repository.e2e:
        save_skipped_status(
            config, paths, progress, "No e2e configured for the seed repository."
        )
        return

    clone_path = config.workdir_path("cloned_repos")
    parent_directory = config.workdir / "e2e"
    test_repository_path = parent_directory / "repo"
    test_e2e_path = parent_directory / "invenio-e2e"
    patched_dependencies: list[TestedPackageInfo] = []
    repo_info = config.user.seed_repository.as_tested_package_info()

    runner_handle = None
    server_log_fh = None
    try:
        with test_run_context(
            paths=paths,
            package_info=repo_info,
            dependencies=patched_dependencies,
            timeout_cmd="npx playwright test",
            timeout_minutes=config.user.test_timeout,
            label="repository",
            progress=progress,
        ):
            # inside the context, so that a failed installation is reported as well
            shutil.copytree(clone_path / "invenio-e2e", test_e2e_path)
            patched_dependencies.extend(
                install_repository_with_patches(
                    config, test_repository_path, ignore_uv_lock, apply_patches, progress
                )
            )

            # pnpm workspace

            # 1. Create pnpm-workspace.yaml in parent directory
            workspace_yaml = parent_directory / "pnpm-workspace.yaml"
            workspace_yaml.write_text("packages:\n  - repo/e2e\n  - invenio-e2e\n")

            # 2. Copy the e2e template from invenio-e2e unless the repository has its own
            e2e_path = test_repository_path / "e2e"
            if not e2e_path.exists():
                shutil.copytree(test_e2e_path / "e2e", e2e_path)

            # 3. Install dependencies
            subprocess.run(
                ["pnpm", "install"],
                cwd=e2e_path,
                check=True,
                env=os.environ | config.user.env,
            )

            python_api = PythonAPI(config.user.env)

            python_api.run_in_venv(
                test_repository_path,
                ["invenio-cli", "install"],
            )

            progress.info(".invenio:")
            progress.info((test_repository_path / ".invenio").read_text())

            # The steps of the invenio-e2e README ("Steps"); its CI workflow does the same.
            # 5: test users (one set per Playwright worker, the admin), communities, records
            python_api.run_in_venv(
                test_repository_path,
                ["pnpm", "exec", "invenio-e2e-prepare-fixtures"],
                cwd=e2e_path,
            )

            # 6: services with the fixtures; the tests search users by their public
            # profile and email. e2e/env.sh may define the repository's own setup.
            python_api.run_in_venv(
                test_repository_path,
                ["bash", "-c", SETUP_SCRIPT],
                extra_env={
                    "INVENIO_ACCOUNTS_DEFAULT_USER_VISIBILITY": "public",
                    "INVENIO_ACCOUNTS_DEFAULT_EMAIL_VISIBILITY": "public",
                },
            )

            python_api.run_in_venv(
                test_repository_path,
                ["docker", "ps"],
            )

            # create an s3 bucket for the test data
            create_s3_location(python_api, test_repository_path, progress)

            # 7: translations for the locale-independent assertions, and the browser
            python_api.run_in_venv(
                test_repository_path,
                [
                    "pnpm",
                    "run",
                    "build-translations",
                    "-l",
                    "en",
                    "-l",
                    "de",
                    "-l",
                    "cs",
                ],
                cwd=e2e_path,
            )
            python_api.run_in_venv(
                test_repository_path,
                [
                    "pnpm",
                    "exec",
                    "playwright",
                    "install",
                    *(["--with-deps"] if os.environ.get("CI") else []),
                    "chromium",
                ],
                cwd=e2e_path,
            )

            # 8: the server (Granian, Celery worker and beat, Mailpit for the emails);
            # it sets the test-only settings (rate limit off, ...) itself
            server_log_fh = open(server_log_file, "w")
            runner_handle = start_server(
                ["pnpm", "exec", "invenio-e2e-run-server"],
                cwd=e2e_path,
                env=python_api.prepare_venv_environment(test_repository_path),
                log=server_log_fh,
            )
            wait_for_server(runner_handle, progress)

            # 9: the tests. Smoke test: the REST API tests only; thorough: everything,
            # the UI suites included.
            playwright_opts = ["--retries", "1"]
            if not thorough_ui:
                playwright_opts.extend(["--project", "API"])

            progress.info(f"Running Playwright tests with {' '.join(playwright_opts)}")

            python_api.run_in_venv(
                test_repository_path,
                ["bash", "-c", TEST_SCRIPT, "playwright", *playwright_opts],
                cwd=e2e_path,
                capture_to_file=paths.log_file,
                tee_output=True,
                # invenio-e2e fails the accessibility tests on violations only with this
                extra_env={"E2E_A11Y_FAIL": "0" if a11y_warnings else "1"},
                timeout=config.user.test_timeout * 60
                if config.user.test_timeout
                else None,
            )

            save_freeze(config, test_repository_path, paths.freeze_file)

        progress.success("Repository tests completed successfully")

    finally:
        if runner_handle is not None:
            stop_server(runner_handle)

        if server_log_fh is not None:
            server_log_fh.close()

        # Copy playwright report to artifacts regardless of test outcome —
        # Playwright always writes a report, even on failure.
        playwright_report_src = test_repository_path / "e2e" / "playwright-report"
        if playwright_report_src.exists():
            playwright_report_dst = log_dir / f"{variant}_playwright-report"
            if playwright_report_dst.exists():
                shutil.rmtree(playwright_report_dst)
            shutil.copytree(playwright_report_src, playwright_report_dst)


SETUP_SCRIPT = """
if [ -f e2e/env.sh ]; then source e2e/env.sh; fi
if type e2e_setup >/dev/null 2>&1; then e2e_setup; else invenio-cli services setup -N; fi
"""
"""Creates the services and loads the fixtures (README step 6), without demo records."""

TEST_SCRIPT = """
if [ -f env.sh ]; then source env.sh; fi
pnpm exec playwright test "$@"
"""
"""Runs Playwright with the repository's e2e/env.sh settings (e.g. RECORDS_API_PATH)."""

SERVER_URL = "https://127.0.0.1:5000/"


def start_server(
    command: list[str], cwd: Path, env: dict[str, str], log: IO[str]
) -> subprocess.Popen:
    """Start the server in its own session (and thus its own process group).

    ``invenio-e2e-run-server`` stops its workers with ``kill 0``, which signals the
    whole process group. In a shared group that would also kill the testrig and, on
    GitHub, the runner: the job is cancelled and its results are never uploaded.
    """
    return subprocess.Popen(
        command, cwd=cwd, env=env, stdout=log, stderr=log, start_new_session=True
    )


def stop_server(handle: subprocess.Popen) -> None:
    """Terminate the server with all its child processes and wait for them."""
    try:
        children = psutil.Process(handle.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        children = []

    handle.terminate()
    for child in children:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass

    handle.wait()
    psutil.wait_procs(children, timeout=10)


def wait_for_server(
    handle: subprocess.Popen, progress: Progress, timeout: float = 600
) -> None:
    """Wait until the server answers, or fail if it exits or does not start in time."""
    context = ssl._create_unverified_context()  # the test certificate is self-signed
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if handle.poll() is not None:
            raise RuntimeError(f"The server exited with {handle.returncode}")
        try:
            urllib.request.urlopen(SERVER_URL, context=context, timeout=10)
            progress.info("The server is up")
            return
        except urllib.error.URLError, OSError:
            time.sleep(5)
    raise RuntimeError(f"The server did not answer at {SERVER_URL} in {timeout} s")


CREATE_S3_BUCKET_SCRIPT = """
import s3fs
from flask import current_app

if "invenio-s3" not in current_app.extensions:
    print("invenio-s3 is not installed, skipping S3 bucket creation")
else:
    info = current_app.extensions["invenio-s3"].init_s3fs_info
    print(
        "Creating S3 bucket 'default' at",
        info["client_kwargs"].get("endpoint_url", "<default AWS endpoint>"),
    )
    fs = s3fs.S3FileSystem(**info)
    if fs.exists("default"):
        print("Bucket 'default' already exists.")
    else:
        fs.mkdir("default")
        print("Bucket 'default' created.")
    # multipart uploads go from the browser straight to S3 (pre-signed part URLs):
    # without CORS the browser blocks them and the upload is never committed
    fs.call_s3(
        "put_bucket_cors",
        Bucket="default",
        CORSConfiguration={
            "CORSRules": [
                {
                    "AllowedOrigins": ["*"],
                    "AllowedMethods": ["GET", "PUT", "POST", "HEAD"],
                    "AllowedHeaders": ["*"],
                    "ExposeHeaders": ["ETag"],
                }
            ]
        },
    )
    print("Bucket 'default' CORS set.")
"""


def create_s3_location(
    python_api: PythonAPI, repository_path: Path, progress: Progress
):
    """Create the 'default' bucket in the repository's S3 service, with CORS.

    The bucket is created from within ``invenio shell`` with invenio-s3's own
    connection settings, so endpoint, credentials and TLS handling are exactly
    those the running application uses (including ``INVENIO_S3_*`` environment
    overrides). A self-signed S3 certificate can be trusted via the standard
    ``AWS_CA_BUNDLE`` environment variable.
    """
    progress.info("Creating S3 bucket 'default' via invenio shell")
    with tempfile.NamedTemporaryFile(suffix=".py", mode="wt") as f:
        f.write(CREATE_S3_BUCKET_SCRIPT)
        f.flush()
        python_api.run_in_venv(repository_path, ["invenio", "shell", f.name])
