# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 CESNET z.s.p.o.
#
# invenio-testrig is free software; you can redistribute it and/or
# modify it under the terms of the MIT License; see LICENSE file for more
# details.
"""GitHub workflow automation command implementation.

Provides the github command that initiates remote testing inside a GitHub repository
by creating/updating a test repository, dispatching a workflow run with optional patches,
and opening the workflow page in a browser.
"""

import base64
import difflib
import hashlib
import json
import lzma
import re
import shutil
import subprocess
import time
import webbrowser
from importlib.resources import files
from pathlib import Path

import click
import yaml

from invenio_testrig.cli.base import with_progress
from invenio_testrig.github.ref_parser import parse_string_reference
from invenio_testrig.progress import Progress
from invenio_testrig.utils import call_executable_quietly

# region CLI Command

DEFAULT_SEED_REPOSITORY = "oarepo/inveniordm-reference-repo@master"
"""Seed repository used by the ``github`` command when no configuration file is given."""

DEFAULT_E2E_REPOSITORY = "oarepo/invenio-e2e@main"
"""End-to-end test package used by the ``github`` command when no configuration file is given."""

RUN_LOOKUP_ATTEMPTS = 15
"""How often to look for the dispatched run by its name (GitHub creates it asynchronously)."""

RUN_LOOKUP_DELAY = 2.0
"""Seconds between run lookups."""


@click.command("github")
@with_progress
@click.option(
    "--target",
    help="Target repository name (e.g., 'org/repo'). If not provided, forks to your account as 'invenio-testrig'",
)
@click.option(
    "--name",
    help="Test name (used in reports)",
)
@click.option(
    "--python-version",
    default="3.14",
    help="Python version to use for testing (e.g. '3.14' for the latest 3.14.x)",
)
@click.option(
    "--disable-codestyle-checks",
    is_flag=True,
    help="Disable codestyle checks (black/isort) during tests",
)
@click.option(
    "--patch-mode",
    type=click.Choice(["upstream", "pinned"]),
    default="upstream",
    help="Test upstream or pinned versions",
)
@click.option(
    "--test-scope",
    type=click.Choice(["affected", "all"]),
    default="all",
    help="Test scope: 'affected' (only packages affected by patches), 'all'",
)
@click.option(
    "--test-mode",
    type=click.Choice(["stop-on-success", "run-all"]),
    default="stop-on-success",
    help="Test selection for patched packages",
)
@click.option(
    "--overwrite-testrig-file",
    is_flag=True,
    help="Force overwrite testrig.yml with latest version, even if customized",
)
@click.option(
    "--testrig-repository",
    help="Repository containing invenio-testrig (owner/repo)",
)
@click.option(
    "--testrig-branch",
    help="Branch of invenio-testrig to use",
)
@click.option(
    "--repository",
    help="Override seed repository.git configuration (e.g., 'org/repo@branch' or GitHub URL)",
)
@click.option(
    "--seed-branch",
    help="Override the branch of the seed repository (e.g., 'master')",
)
@click.option(
    "--e2e",
    help="Override e2e test package for seed repository e2e tests (e.g., 'org/repo@branch' or GitHub URL)",
)
@click.option(
    "--e2e-ui",
    is_flag=True,
    default=False,
    help="Run thorough UI tests in addition to API tests. If not set, only smoketests are run.",
)
@click.option(
    "--e2e-a11y-warnings",
    is_flag=True,
    default=False,
    help="Report accessibility violations of the E2E UI tests as warnings instead of failing them.",
)
@click.option(
    "--ignore-uv-lock",
    is_flag=True,
    help="Ignore uv.lock files and use latest compatible versions for tests",
)
@click.option(
    "--config-file",
    help="Path to the configuration file or URL (local files will be converted to data URLs)",
)
@click.option(
    "--slow-test-splitting/--no-slow-test-splitting",
    default=True,
    help="Enable or disable splitting of slow tests into multiple parts",
)
@click.option(
    "--editable/--installed",
    "use_editable_installation",
    default=True,
    help="Install packages in editable mode (--editable) or as built packages (--installed)",
)
@click.option(
    "--audit/--no-audit",
    default=True,
    help="Audit (default) or skip auditing the packages installed in the seed repository with pip-audit",
)
@click.option(
    "--pytest-opts",
    default="",
    help=(
        "Extra pytest options per tested package, space separated 'package:options' items; "
        "quote options containing spaces, e.g. pkg:-x other-pkg:\"-k slow -v\""
    ),
)
@click.option(
    "--non-interactive",
    is_flag=True,
    default=False,
    help=(
        "For automation: never open a browser, exit with an error when the workflow file "
        "can't be updated, and print 'run-id: <id>' / 'run-url: <url>' lines for the dispatched "
        "run. Use with a unique --name: the run is identified by its title."
    ),
)
@click.option(
    "--no-create-repository",
    is_flag=True,
    default=False,
    help=(
        "Exit with an error instead of creating the target repository when it doesn't exist "
        "(or isn't accessible). For automation whose token is limited to one existing repository."
    ),
)
@click.argument("patches", nargs=-1)
def github_cmd(
    target: str | None,
    name: str | None,
    python_version: str,
    disable_codestyle_checks: bool,
    patch_mode: str,
    test_scope: str,
    test_mode: str,
    overwrite_testrig_file: bool,
    testrig_repository: str | None,
    testrig_branch: str | None,
    repository: str | None,
    seed_branch: str | None,
    e2e: str | None,
    e2e_ui: bool,
    e2e_a11y_warnings: bool,
    ignore_uv_lock: bool,
    config_file: str | None,
    slow_test_splitting: bool,
    use_editable_installation: bool,
    audit: bool,
    pytest_opts: str,
    non_interactive: bool,
    no_create_repository: bool,
    patches: tuple[str, ...],
    progress: Progress,
):
    """Setup remote testing inside GitHub repository with optional patches.

    Creates or updates a fork of inveniosoftware/invenio-testrig and sets up
    the gh-pages branch. Optionally dispatches a workflow run with the provided patches.

    Examples:

    invenio-testrig github

    invenio-testrig github inveniosoftware/invenio-records-resources#123

    invenio-testrig github org/package#456 org/another#789

    invenio-testrig github --patch-mode upstream --test-scope all org/package#123

    invenio-testrig github --seed-branch develop org/package#123

    invenio-testrig github --non-interactive --name my-unique-id --target org/runner

    invenio-testrig github --non-interactive --no-create-repository --name my-id --target org/runner


    This function:
    1. Creates a repository if it doesn't exist (with testrig client files and gh-pages branch)
    2. Dispatches the testrig.yml workflow with the provided patches
    3. Opens a browser window with the workflow run
    """

    # Set defaults for testrig repository and branch
    if testrig_repository is None:
        testrig_repository = "oarepo/invenio-testrig"
    if testrig_branch is None:
        testrig_branch = "master"

    if not config_file:
        if repository is None:
            repository = DEFAULT_SEED_REPOSITORY
        if e2e is None:
            e2e = DEFAULT_E2E_REPOSITORY

    if seed_branch:
        if repository is None:
            raise click.UsageError(
                "--seed-branch needs a seed repository: pass --repository org/repo "
                "or drop --config-file so that the default seed repository is used."
            )
        repository = _seed_repository_with_branch(repository, seed_branch)

    if not e2e or e2e.lower() == "none":
        e2e = None

    username = _get_current_github_username()
    target_repo = _determine_target_repository(target, username, progress)
    repo_exists = _check_repository_exists(target_repo, progress)

    if not repo_exists and no_create_repository:
        # `gh repo view` fails the same way for a missing repository and for one the
        # credentials can't see (e.g. a fine-grained token scoped to another repository).
        progress.error(
            f"Repository {target_repo} does not exist or is not accessible with the current "
            "credentials. Create it first (or drop --no-create-repository)."
        )
        raise SystemExit(1)

    if not repo_exists:
        _create_repository(
            target_repo,
            username,
            progress,
            overwrite_testrig_file,
            testrig_repository,
            testrig_branch,
        )
    else:
        # Repository exists - check if workflow needs updating
        _update_existing_repository_workflow(
            target_repo,
            progress,
            overwrite_testrig_file,
            testrig_repository,
            testrig_branch,
            strict=non_interactive,
        )

    workflow_url, run_id = _dispatch_workflow(
        target_repo,
        list(patches),
        name,
        python_version,
        disable_codestyle_checks,
        patch_mode,
        test_scope,
        test_mode,
        testrig_repository,
        testrig_branch,
        repository,
        e2e,
        e2e_ui,
        e2e_a11y_warnings,
        ignore_uv_lock,
        config_file,
        slow_test_splitting,
        use_editable_installation,
        audit,
        pytest_opts,
        progress,
    )

    if non_interactive:
        # Machine-readable lines on stdout; printed only for a run identified by its name.
        if run_id is not None:
            click.echo(f"run-id: {run_id}")
            click.echo(f"run-url: {workflow_url}")
        elif name:
            progress.warning(f"Dispatched, but no run titled {name!r} appeared yet")
    else:
        _open_workflow_in_browser(workflow_url, progress)

    progress.success("GitHub repository setup complete!")
    progress.info(f"Repository: https://github.com/{target_repo}")


# endregion


def _seed_repository_with_branch(repository: str, seed_branch: str) -> str:
    """Return the seed repository reference using the given branch.

    :param repository: Seed repository reference in any of the supported formats
                       (``org/repo``, ``org/repo@branch``, GitHub URLs, ...).
    :param seed_branch: Branch to use instead of the one contained in the reference.
    :return: Reference in the ``org/repo@branch`` format.
    """
    reference = parse_string_reference(repository)
    reference.branch = seed_branch
    return str(reference)


# region Repository Setup


def _get_latest_testrig_version() -> tuple[int, int, int]:
    """Find the latest testrig workflow version.

    Searches for testrig-X.Y.Z.yml files and returns the highest version.

    :return: Tuple of (major, minor, patch) version numbers
    """
    testrig_client_path = files("invenio_testrig.testrig_client")
    workflows_path = testrig_client_path / ".github" / "workflows"

    versions = []
    for item in workflows_path.iterdir():
        if item.name.startswith("testrig-") and item.name.endswith(".yml"):
            # Extract version from filename: testrig-X.Y.Z.yml
            version_str = item.name[8:-4]  # Remove "testrig-" and ".yml"
            try:
                parts = version_str.split(".")
                if len(parts) == 3:
                    version = tuple(int(p) for p in parts)
                    versions.append(version)
            except ValueError:
                continue

    if not versions:
        raise RuntimeError("No versioned testrig workflow files found")

    return max(versions)


def _get_testrig_version_md5s(
    testrig_repository: str = "oarepo/invenio-testrig",
    testrig_branch: str = "master",
) -> dict[tuple[int, int, int], str]:
    """Get MD5 hashes for all versioned testrig workflow files.

    :param testrig_repository: Repository containing invenio-testrig
    :param testrig_branch: Branch of invenio-testrig to use
    :return: Dictionary mapping version tuples to MD5 hashes
    """
    testrig_client_path = files("invenio_testrig.testrig_client")
    workflows_path = testrig_client_path / ".github" / "workflows"

    version_md5s = {}
    for item in workflows_path.iterdir():
        if item.name.startswith("testrig-") and item.name.endswith(".yml"):
            version_str = item.name[8:-4]
            try:
                parts = version_str.split(".")
                if len(parts) == 3:
                    version = tuple(int(p) for p in parts)
                    content = item.read_text()
                    # Interpolate placeholders before computing MD5
                    content = content.replace(
                        '"${{ inputs.testrig-repository }}/.github/workflows/verify-patches.yml@${{ inputs.testrig-branch }}"',
                        f'"{testrig_repository}/.github/workflows/verify-patches.yml@{testrig_branch}"',
                    )
                    md5 = hashlib.md5(content.encode("utf-8")).hexdigest()
                    version_md5s[version] = md5
            except ValueError:
                continue

    return version_md5s


def _get_file_md5(
    file_path: Path,
    testrig_repository: str = "oarepo/invenio-testrig",
    testrig_branch: str = "master",
) -> str:
    """Calculate MD5 hash of a file after interpolating placeholders.

    :param file_path: Path to the file
    :param testrig_repository: Repository containing invenio-testrig
    :param testrig_branch: Branch of invenio-testrig to use
    :return: MD5 hash as hex string
    """
    content = file_path.read_text()
    # Interpolate placeholders before computing MD5
    content = content.replace(
        '"${{ inputs.testrig-repository }}/.github/workflows/verify-patches.yml@${{ inputs.testrig-branch }}"',
        f'"{testrig_repository}/.github/workflows/verify-patches.yml@{testrig_branch}"',
    )
    return hashlib.md5(content.encode("utf-8")).hexdigest()


def _update_workflow_file(
    temp_dir: Path,
    progress: Progress,
    force_overwrite: bool = False,
    testrig_repository: str = "oarepo/invenio-testrig",
    testrig_branch: str = "master",
) -> bool:
    """Update or create testrig.yml workflow file with version management.

    For new repositories: Copy the latest version as testrig.yml
    For existing repositories: Check MD5 and update if it matches a known version,
                              otherwise show diff and warning

    :param temp_dir: Temporary directory with cloned repository
    :param progress: Progress reporter for status updates
    :param force_overwrite: If True, always overwrite testrig.yml regardless of customizations
    :param testrig_repository: Repository containing invenio-testrig
    :param testrig_branch: Branch of invenio-testrig to use
    :return: False when the file is customized and was left unchanged, True otherwise
    """
    workflows_dir = temp_dir / ".github" / "workflows"
    target_file = workflows_dir / "testrig.yml"

    # Get latest version
    latest_version = _get_latest_testrig_version()
    version_str = f"{latest_version[0]}.{latest_version[1]}.{latest_version[2]}"

    # Get path to latest versioned file
    testrig_client_path = files("invenio_testrig.testrig_client")
    source_file = (
        testrig_client_path / ".github" / "workflows" / f"testrig-{version_str}.yml"
    )
    latest_content = source_file.read_text()

    # Interpolate testrig-repository and testrig-branch placeholders
    latest_content = latest_content.replace(
        '"${{ inputs.testrig-repository }}/.github/workflows/verify-patches.yml@${{ inputs.testrig-branch }}"',
        f'"{testrig_repository}/.github/workflows/verify-patches.yml@{testrig_branch}"',
    )

    # Check if target file exists
    if not target_file.exists():
        # New repository - just copy the latest version
        workflows_dir.mkdir(parents=True, exist_ok=True)
        target_file.write_text(latest_content)
        progress.info(f"Created testrig.yml (version {version_str})")
        return True

    # Existing repository - check if we should update
    current_md5 = _get_file_md5(target_file, testrig_repository, testrig_branch)
    version_md5s = _get_testrig_version_md5s(testrig_repository, testrig_branch)

    # Check if force overwrite is requested
    if force_overwrite:
        target_file.write_text(latest_content)
        progress.success(f"Forced overwrite of testrig.yml to version {version_str}")
        return True

    # Check if current file matches any known version
    matching_version = None
    for version, md5 in version_md5s.items():
        if md5 == current_md5:
            matching_version = version
            break

    if matching_version:
        # File matches a known version
        if matching_version == latest_version:
            progress.info(f"testrig.yml is already at latest version {version_str}")
        else:
            # Update to latest version
            old_version_str = (
                f"{matching_version[0]}.{matching_version[1]}.{matching_version[2]}"
            )
            target_file.write_text(latest_content)
            progress.success(
                f"Updated testrig.yml from {old_version_str} to {version_str}"
            )
        return True
    else:
        # File doesn't match any known version - user has customized it
        progress.warning(
            "testrig.yml has been customized (doesn't match any known version)"
        )
        progress.warning("Please review the diff below and update manually if needed:")
        progress.warning(
            "Alternatively, use --overwrite-testrig-file to force update to the latest version, removing any customizations you may have added."
        )
        progress.text("")

        # Show diff
        current_content = target_file.read_text()
        current_lines = current_content.splitlines(keepends=True)
        latest_lines = latest_content.splitlines(keepends=True)

        diff = difflib.unified_diff(
            current_lines,
            latest_lines,
            fromfile="testrig.yml (current/customized)",
            tofile=f"testrig.yml (latest version {version_str})",
            lineterm="",
        )

        for line in diff:
            line = line.rstrip()
            if line.startswith("+"):
                progress.text(line, fg="green")
            elif line.startswith("-"):
                progress.text(line, fg="red")
            elif line.startswith("@@"):
                progress.text(line, fg="cyan")
            else:
                progress.text(line, dim=True)

        progress.text("")
        progress.warning("testrig.yml was NOT updated automatically")
        progress.info(
            f"To update manually, replace .github/workflows/testrig.yml with version {version_str}"
        )
        progress.info(
            "Alternatively, use --overwrite-testrig-file to force update to the latest version, removing any customizations you may have added."
        )
        return False


def _get_current_github_username() -> str:
    """Get the current GitHub username using the gh CLI."""
    stdout, _ = call_executable_quietly(["gh", "api", "user", "--jq", ".login"])
    return stdout.strip()


def _determine_target_repository(target: str | None, username: str, progress: Progress):
    """Determine the target repository for forking.

    :param target: Target repository name in format 'org/repo' or None
    :param username: GitHub username of the current user
    :param progress: Progress reporter for status updates

    :return: Target repository name in format 'org/repo'

    :raises SystemExit: If target is None and GitHub username cannot be determined
    """
    if target:
        if "/" not in target:
            target = f"{target}/invenio-testrig-client"
        progress.info(f"Using target repository: {target}")
        return target

    # Put the testrig into the user's namespace by default
    target_repo = f"{username}/invenio-testrig-client"
    progress.info(f"Will use default target: {target_repo}")
    return target_repo


def _check_repository_exists(target_repo: str, progress: Progress) -> bool:
    """Check if the target repository exists.

    :param target_repo: Repository name in format 'org/repo'
    :param progress: Progress reporter for status updates

    :return: True if repository exists, False otherwise
    """
    progress.start("Checking if target repository exists", icon="🔍")
    try:
        call_executable_quietly(["gh", "repo", "view", target_repo], always_quiet=True)
        progress.info(f"Repository {target_repo} already exists")
        return True
    except subprocess.CalledProcessError:
        progress.info(f"Repository {target_repo} does not exist")
        return False


def _create_repository(
    target_repo: str,
    username: str,
    progress: Progress,
    force_overwrite: bool = False,
    testrig_repository: str = "oarepo/invenio-testrig",
    testrig_branch: str = "master",
) -> None:
    """Create a new empty repository with testrig client files and gh-pages branch.

    :param target_repo: Repository name in format 'org/repo'
    :param username: GitHub username of the current user
    :param progress: Progress reporter for status updates
    :param force_overwrite: If True, always overwrite testrig.yml regardless of customizations
    :param testrig_repository: Repository containing invenio-testrig
    :param testrig_branch: Branch of invenio-testrig to use

    :raises SystemExit: If repository creation fails
    """
    progress.start(f"Creating repository {target_repo}", icon="🏗️")
    try:
        # Create empty repository
        call_executable_quietly(
            [
                "gh",
                "repo",
                "create",
                target_repo,
                "--public",
            ]
        )
        progress.success(f"Created repository {target_repo}")

        # Add testrig.yml workflow file
        progress.start("Adding testrig client files", icon="📝")

        # Create a temporary directory for cloning
        temp_dir = Path.cwd() / ".tmp_invenio_testrig_client"
        if temp_dir.exists():
            shutil.rmtree(temp_dir)

        try:
            # Clone the repository
            call_executable_quietly(
                [
                    "gh",
                    "repo",
                    "clone",
                    target_repo,
                    str(temp_dir),
                    "--",
                    "--single-branch",
                    "--depth=1",
                ]
            )

            # Copy all files from testrig_client to the repository (except versioned workflows)
            testrig_client_path = files("invenio_testrig.testrig_client")

            def copy_resources(source_path, dest_path: Path):
                """Recursively copy all files from importlib.resources to destination."""
                if source_path.is_file():
                    # Skip versioned testrig workflow files (testrig-X.Y.Z.yml)
                    if source_path.name.startswith(
                        "testrig-"
                    ) and source_path.name.endswith(".yml"):
                        if re.match(r"testrig-\d+\.\d+\.\d+\.yml", source_path.name):
                            return

                    # It's a file, copy it
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_text(source_path.read_text())
                else:
                    # It's a directory, iterate through its contents
                    try:
                        for item in source_path.iterdir():
                            item_name = item.name
                            if item_name.startswith(
                                "__pycache__"
                            ) or item_name.endswith(".pyc"):
                                continue
                            copy_resources(item, dest_path / item_name)
                    except NotADirectoryError, AttributeError:
                        pass

            copy_resources(testrig_client_path, temp_dir)

            # Handle testrig.yml workflow file with version management
            _update_workflow_file(
                temp_dir, progress, force_overwrite, testrig_repository, testrig_branch
            )

            # Commit and push
            call_executable_quietly(["git", "add", "."], cwd=temp_dir)
            call_executable_quietly(
                ["git", "commit", "-m", "Add testrig client files"], cwd=temp_dir
            )
            call_executable_quietly(["git", "push", "origin", "HEAD"], cwd=temp_dir)

            progress.success("Added testrig client files")

            # Create gh-pages branch
            progress.start("Creating gh-pages branch", icon="📄")
            call_executable_quietly(
                ["git", "checkout", "--orphan", "gh-pages"], cwd=temp_dir
            )
            call_executable_quietly(["git", "rm", "-rf", "."], cwd=temp_dir)
            call_executable_quietly(
                ["git", "commit", "--allow-empty", "-m", "Initialize gh-pages branch"],
                cwd=temp_dir,
            )
            call_executable_quietly(["git", "push", "origin", "gh-pages"], cwd=temp_dir)
            progress.success("Created gh-pages branch")

        finally:
            # Cleanup
            if temp_dir.exists():
                shutil.rmtree(temp_dir)

    except subprocess.CalledProcessError as e:
        progress.error(f"Failed to create repository: {e}")
        raise SystemExit(1)


def _update_existing_repository_workflow(
    target_repo: str,
    progress: Progress,
    force_overwrite: bool = False,
    testrig_repository: str = "oarepo/invenio-testrig",
    testrig_branch: str = "master",
    strict: bool = False,
) -> None:
    """Update workflow file in existing repository if needed.

    :param target_repo: Repository name in format 'org/repo'
    :param progress: Progress reporter for status updates
    :param force_overwrite: If True, always overwrite testrig.yml regardless of customizations
    :param testrig_repository: Repository containing invenio-testrig
    :param testrig_branch: Branch of invenio-testrig to use
    :param strict: Exit with an error instead of a warning when the workflow file can't be
                   updated (customized, or clone/push failed); used by --non-interactive
    """
    progress.start("Checking workflow file version", icon="🔍")

    temp_dir = Path.cwd() / ".tmp_invenio_testrig_client_update"
    if temp_dir.exists():
        shutil.rmtree(temp_dir)

    try:
        # Clone the repository
        call_executable_quietly(
            [
                "gh",
                "repo",
                "clone",
                target_repo,
                str(temp_dir),
                "--",
                "--single-branch",
                "--depth=1",
            ]
        )

        # Update workflow file
        up_to_date = _update_workflow_file(
            temp_dir, progress, force_overwrite, testrig_repository, testrig_branch
        )
        if strict and not up_to_date:
            progress.error(
                "testrig.yml is customized and was not updated; "
                "use --overwrite-testrig-file to replace it"
            )
            raise SystemExit(1)

        # Check if there are changes to commit
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=temp_dir,
            capture_output=True,
            text=True,
        )

        if result.stdout.strip():
            # There are changes, commit and push
            call_executable_quietly(
                ["git", "add", ".github/workflows/testrig.yml"], cwd=temp_dir
            )
            call_executable_quietly(
                ["git", "commit", "-m", "Update testrig.yml workflow"], cwd=temp_dir
            )
            call_executable_quietly(["git", "push", "origin", "HEAD"], cwd=temp_dir)
            progress.success("Workflow file updated in repository")

    except subprocess.CalledProcessError as e:
        if strict:
            progress.error(
                f"Could not update workflow file in existing repository: {e}"
            )
            raise SystemExit(1)
        progress.warning("Could not update workflow file in existing repository")
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir)


# endregion


# region Workflow Management


def _convert_config_to_data_url(config_path: str) -> str:
    """Convert config file to data URL, handling local files and URLs.

    Args:
        config_path: Path to local config file or URL

    Returns:
        URL (unchanged if already URL) or data URL with xz-compressed content
    """
    # If it's already a URL (http/https or data URL), return as-is
    if config_path.startswith(("http://", "https://", "data:")):
        return config_path

    # Local file - read, parse YAML, and convert to xz-compressed data URL
    with open(config_path, "r") as f:
        config_data = yaml.safe_load(f)

    # Dump YAML without comments to minimize size
    yaml_str = yaml.safe_dump(config_data, default_flow_style=False)

    # Compress with xz
    compressed = lzma.compress(yaml_str.encode("utf-8"))

    # Encode as base64
    encoded = base64.b64encode(compressed).decode("ascii")

    # Create data URL
    return f"data:application/x-xz;base64,{encoded}"


def _dispatch_workflow(
    target_repo: str,
    patches: list[str],
    name: str | None,
    python_version: str,
    disable_codestyle_checks: bool,
    patch_mode: str,
    test_scope: str,
    test_mode: str,
    testrig_repository: str | None,
    testrig_branch: str | None,
    repository: str | None,
    e2e: str | None,
    e2e_ui: bool,
    e2e_a11y_warnings: bool,
    ignore_uv_lock: bool,
    config_file: str | None,
    slow_test_splitting: bool,
    use_editable_installation: bool,
    audit: bool,
    pytest_opts: str,
    progress: Progress,
) -> tuple[str | None, int | None]:
    """Dispatch the workflow and find the run it created.

    :param target_repo: Repository name in format 'org/repo'
    :param patches: List of patch references to test
    :param name: Test name (used in reports)
    :param python_version: Python version to use for testing
    :param disable_codestyle_checks: Disable codestyle checks during tests
    :param patch_mode: Test upstream or pinned versions
    :param test_scope: Test scope ('affected' or 'all')
    :param test_mode: Test selection for patched packages
    :param testrig_repository: Repository containing invenio-testrig (owner/repo)
    :param testrig_branch: Branch of invenio-testrig to use
    :param repository: Override repository.git configuration
    :param e2e: Override repository.e2e configuration
    :param e2e_ui: Run thorough UI tests in addition to API tests
    :param e2e_a11y_warnings: Report accessibility violations as warnings, not failures
    :param ignore_uv_lock: Ignore uv.lock files and use latest compatible versions
    :param config_file: Path to configuration file or URL
    :param slow_test_splitting: Enable splitting of slow tests into multiple parts
    :param use_editable_installation: Install packages in editable mode (-e flag)
    :param audit: Audit the installed repository packages with pip-audit
    :param pytest_opts: Extra pytest options per package ('package:options' items)
    :param progress: Progress reporter for status updates

    :return: (run URL, run id). The id is only set when the run was identified by its name
             (its title, see ``run-name`` in the workflow); without a name, the URL is the
             latest run's, which may belong to another dispatch.
    :raises SystemExit: If the workflow can't be dispatched
    """
    workflow_url: str | None = None

    # Dispatch workflow even without patches (use empty string)
    patches_str = " ".join(patches) if patches else ""

    if patches:
        progress.start("Dispatching workflow with patches", icon="🚀")
    else:
        progress.start("Dispatching workflow", icon="🚀")

    try:
        # Build workflow dispatch command
        workflow_cmd = [
            "gh",
            "workflow",
            "run",
            "testrig.yml",
            "--repo",
            target_repo,
            "-f",
            f"python-version={python_version}",
            "-f",
            f"disable-codestyle-checks={str(disable_codestyle_checks).lower()}",
            "-f",
            f"patch-mode={patch_mode}",
            "-f",
            f"test-scope={test_scope}",
            "-f",
            f"test-mode={test_mode}",
        ]

        # Add patches if provided
        if patches_str:
            workflow_cmd.extend(["-f", f"patches={patches_str}"])

        # Add name if provided
        if name:
            workflow_cmd.extend(["-f", f"name={name}"])

        # Add testrig-repository if provided
        if testrig_repository:
            workflow_cmd.extend(["-f", f"testrig-repository={testrig_repository}"])

        # Add testrig-branch if provided
        if testrig_branch:
            workflow_cmd.extend(["-f", f"testrig-branch={testrig_branch}"])

        # Add repository if provided
        if repository:
            workflow_cmd.extend(["-f", f"repository={repository}"])

        # Add e2e if provided
        if e2e:
            workflow_cmd.extend(["-f", f"e2e={e2e}"])

        if e2e_ui:
            workflow_cmd.extend(["-f", f"e2e-ui={str(e2e_ui).lower()}"])

        # Only sent when set: the input was added in template 1.9.0
        if e2e_a11y_warnings:
            workflow_cmd.extend(["-f", "e2e-a11y-warnings=true"])

        # Add ignore-uv-lock if provided
        if ignore_uv_lock:
            workflow_cmd.extend(["-f", f"ignore-uv-lock={str(ignore_uv_lock).lower()}"])

        # Add slow-test-splitting
        workflow_cmd.extend(
            ["-f", f"slow-test-splitting={str(slow_test_splitting).lower()}"]
        )

        # Add use-editable-installation
        workflow_cmd.extend(
            [
                "-f",
                f"use-editable-installation={str(use_editable_installation).lower()}",
            ]
        )

        # Only sent when disabled, so that dispatching still works against
        # repositories with an older workflow file that lacks this input.
        if not audit:
            workflow_cmd.extend(["-f", "skip-audit=true"])

        # Only sent when given, for the same reason (input added in template 1.8.0).
        if pytest_opts:
            workflow_cmd.extend(["-f", f"pytest-opts={pytest_opts}"])

        # Add config-file if provided (convert local files to data URLs)
        if config_file:
            config_url = _convert_config_to_data_url(config_file)
            workflow_cmd.extend(["-f", f"config-file={config_url}"])

        # Dispatch the workflow
        call_executable_quietly(workflow_cmd)
    except subprocess.CalledProcessError as e:
        progress.error(f"Failed to dispatch workflow: {e}")
        progress.info(
            f"You can start it manually: https://github.com/{target_repo}/actions/workflows/testrig.yml"
        )
        raise SystemExit(1)

    if name:
        run = _find_run_by_name(target_repo, name)
        if run is not None:
            progress.success("Workflow dispatched successfully")
            progress.info(f"Workflow URL: {run['url']}")
            return run["url"], int(run["databaseId"])
        return None, None

    try:
        # Without a name, fall back to the latest run (fine for interactive use only)
        time.sleep(2)
        stdout, _ = call_executable_quietly(
            [
                "gh",
                "run",
                "list",
                "--repo",
                target_repo,
                "--workflow=testrig.yml",
                "--limit",
                "1",
                "--json",
                "databaseId,url",
            ]
        )

        runs = json.loads(stdout)
        if runs:
            workflow_url = runs[0]["url"]
            progress.success("Workflow dispatched successfully")
            progress.info(f"Workflow URL: {workflow_url}")
    except subprocess.CalledProcessError:
        # The dispatch itself succeeded; only finding the run failed.
        progress.warning("Workflow dispatched, but the run could not be looked up")

    return workflow_url, None


def _find_run_by_name(target_repo: str, name: str) -> dict | None:
    """Find the dispatched run whose title is ``name`` (the workflow's ``run-name``).

    GitHub creates the run asynchronously, so poll a few times.

    :return: The run (``databaseId``, ``url``, ``displayTitle``) or None if it didn't appear
    """
    for attempt in range(RUN_LOOKUP_ATTEMPTS):
        if attempt:
            time.sleep(RUN_LOOKUP_DELAY)
        try:
            stdout, _ = call_executable_quietly(
                [
                    "gh",
                    "run",
                    "list",
                    "--repo",
                    target_repo,
                    "--workflow=testrig.yml",
                    "--event",
                    "workflow_dispatch",
                    "--limit",
                    "20",
                    "--json",
                    "databaseId,url,displayTitle",
                ],
                always_quiet=True,
            )
        except subprocess.CalledProcessError:
            continue
        for run in json.loads(stdout or "[]"):
            if run.get("displayTitle") == name:
                return run
    return None


def _open_workflow_in_browser(workflow_url: str | None, progress: Progress) -> None:
    """Open workflow URL in browser.

    :param workflow_url: Workflow URL to open
    :param progress: Progress reporter for status updates
    """
    if not workflow_url:
        return

    progress.info("Opening browser with workflow page...")
    try:
        webbrowser.open(workflow_url)
    except Exception as e:
        progress.warning(f"Failed to open browser: {e}")
        progress.info(f"Please visit: {workflow_url}")


# endregion
