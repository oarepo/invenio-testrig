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
import subprocess
import tempfile
import time
from pathlib import Path

import click
import psutil

from invenio_testrig.cli.base import (
    with_config,
    with_debug,
    with_progress,
    with_verbose,
)
from invenio_testrig.cli.utils import test_run_context
from invenio_testrig.config import Config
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
):
    """Run tests for the given repository."""
    progress.info("Will run E2E tests for the repository")
    progress.info(f"Apply patches: {apply_patches}")
    progress.info(f"Thorough UI: {thorough_ui}")
    progress.info(f"Smoketest UI: {smoketest_ui}")
    progress.info(f"Ignore UV lock: {ignore_uv_lock}")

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
    shutil.copytree(clone_path / "invenio-e2e", test_e2e_path)

    patched_dependencies = install_repository_with_patches(
        config, test_repository_path, ignore_uv_lock, apply_patches, progress
    )
    repo_info = config.user.seed_repository.as_tested_package_info()

    # pnpm workspace

    # 1. Create pnpm-workspace.yaml in parent directory
    workspace_yaml = parent_directory / "pnpm-workspace.yaml"
    workspace_yaml.write_text("packages:\n  - repo/e2e\n  - invenio-e2e\n")

    # 2. Copy e2e directory from invenio-e2e into the repository
    shutil.copytree(test_e2e_path / "e2e", test_repository_path / "e2e")

    # 3. Install dependencies
    subprocess.run(
        ["pnpm", "install"],
        cwd=test_repository_path / "e2e",
        check=True,
        env=os.environ | config.user.env,
    )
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
            python_api = PythonAPI(config.user.env)

            python_api.run_in_venv(
                test_repository_path,
                ["invenio-cli", "install"],
            )

            progress.info(".invenio:")
            progress.info((test_repository_path / ".invenio").read_text())

            python_api.run_in_venv(
                test_repository_path,
                ["invenio-cli", "services", "setup"],
            )

            python_api.run_in_venv(
                test_repository_path,
                ["docker", "ps"],
            )

            python_api.run_in_venv(
                test_repository_path,
                [
                    "invenio",
                    "roles",
                    "create",
                    "admin",
                ],
            )
            python_api.run_in_venv(
                test_repository_path,
                [
                    "invenio",
                    "access",
                    "allow",
                    "administration-access",
                    "role",
                    "admin",
                ],
            )
            python_api.run_in_venv(
                test_repository_path,
                [
                    "invenio",
                    "users",
                    "create",
                    "admin@demo.org",
                    "--password",
                    "123456",
                    "--active",
                    "--confirm",
                ],
            )
            python_api.run_in_venv(
                test_repository_path,
                [
                    "invenio",
                    "roles",
                    "add",
                    "admin@demo.org",
                    "admin",
                ],
            )
            python_api.run_in_venv(
                test_repository_path,
                [
                    "invenio",
                    "access",
                    "allow",
                    "superuser-access",
                    "user",
                    "admin@demo.org",
                ],
            )

            # create an s3 bucket for the test data
            create_s3_location(python_api, test_repository_path, progress)

            # run the invenio-cli run in a background process
            #
            # invenio-cli may live outside the repository venv (it is installed
            # into its own virtualenv and exposed on PATH), so resolve it via
            # the same PATH that run_in_venv uses (repo venv bin first).
            server_log_fh = open(server_log_file, "w")
            runner_handle = subprocess.Popen(
                ["invenio-cli", "run", "all", "--no-debug"],
                cwd=test_repository_path,
                env={
                    **python_api.prepare_venv_environment(test_repository_path),
                    "INVENIO_RATELIMIT_ENABLED": "False",
                    "INVENIO_RECORDS_RESOURCES_FILES_ALLOWED_DOMAINS": '["inveniordm.docs.cern.ch"]',
                    "FLASK_DEBUG": "False",
                    "INVENIO_SITE_UI_URL": "https://127.0.0.1:5000",
                    "INVENIO_SITE_API_URL": "https://127.0.0.1:5000/api",
                },
                stdout=server_log_fh,
                stderr=server_log_fh,
            )
            #
            # we need to wait cca 1 minute for the output to be ready
            time.sleep(60)

            for locale in ["en", "de", "cs"]:
                python_api.run_in_venv(
                    test_repository_path,
                    [
                        "pnpm",
                        "run",
                        "build-translations",
                        "--",
                        "-l",
                        locale,
                    ],
                    cwd=test_repository_path / "e2e",
                )

            # for now, remove the ui tests, only run api tests
            # ui_spec = test_repository_path / "e2e" / "tests" / "invenio.spec.ts"
            # if ui_spec.exists():
            #     ui_spec.unlink()

            subprocess.run(
                ["npx", "playwright", "install"],
                cwd=test_repository_path / "e2e",
                check=True,
                env=os.environ | config.user.env,
            )

            playwright_opts = ["--max-failures", "10", "--retries", "1"]

            if not thorough_ui:
                # always run API tests
                playwright_grep = [
                    "@api",
                ]
                if smoketest_ui:
                    playwright_grep.append("@smoke")
                playwright_opts.extend(["--grep", "|".join(playwright_grep)])

            progress.info(f"Running Playwright tests with {' '.join(playwright_opts)}")

            subprocess.run(
                ["npx", "playwright", "test", *playwright_opts],
                cwd=test_repository_path / "e2e",
                check=True,
                env={
                    **os.environ,
                    **config.user.env,
                    "INVENIO_USER_EMAIL": os.environ.get(
                        "INVENIO_USER_EMAIL", "user@demo.org"
                    ),
                    "INVENIO_USER_PASSWORD": os.environ.get(
                        "INVENIO_USER_PASSWORD", "123456"
                    ),
                    # "CI": "1",
                },
                timeout=config.user.test_timeout * 60
                if config.user.test_timeout
                else None,
            )

            save_freeze(config, test_repository_path, paths.freeze_file)

        progress.success("Repository tests completed successfully")

    finally:
        if runner_handle is not None:
            try:
                proc = psutil.Process(runner_handle.pid)
                children = proc.children(recursive=True)
            except psutil.NoSuchProcess:
                children = []

            runner_handle.terminate()
            for child in children:
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass

            runner_handle.wait()
            psutil.wait_procs(children, timeout=10)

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
"""


def create_s3_location(
    python_api: PythonAPI, repository_path: Path, progress: Progress
):
    """Create the 'default' bucket in the repository's S3 service.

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
