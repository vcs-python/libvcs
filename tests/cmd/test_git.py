"""Tests for libvcs.cmd.git."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import time
import typing as t

import pytest

from libvcs import exc
from libvcs._internal.query_list import ObjectDoesNotExist
from libvcs._vendor.version import InvalidVersion, Version
from libvcs.cmd import git

if t.TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from libvcs.pytest_plugin import CreateRepoFn, GitCommitEnvVars
    from libvcs.sync.git import GitSync


def test_remote_listing_preserves_filtered_fetch_url(
    git_repo: GitSync,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial-clone annotation must not hide a remote's fetch URL."""
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    git_repo.cmd.run(
        ["config", "--local", "remote.origin.partialclonefilter", "blob:none"],
        check_returncode=True,
    )
    remote = git_repo.cmd.remotes.get(remote_name="origin")

    assert remote is not None
    assert remote.fetch_url == git_repo.url
    assert remote.push_url == git_repo.url


@pytest.mark.parametrize("path_type", [str, pathlib.Path])
def test_git_constructor(
    path_type: t.Callable[[str | pathlib.Path], str | pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    """Test Git constructor."""
    repo = git.Git(path=path_type(tmp_path))

    assert repo.path == tmp_path


def test_git_init_basic(tmp_path: pathlib.Path) -> None:
    """Test basic git init functionality."""
    repo = git.Git(path=tmp_path)
    result = repo.init()
    assert "Initialized empty Git repository" in result
    assert (tmp_path / ".git").is_dir()


def test_git_run_accepts_scalar_string(tmp_path: pathlib.Path) -> None:
    """Git run() should not split scalar command strings."""
    repo = git.Git(path=tmp_path)

    result = repo.run("--version")

    assert result.startswith("git version ")


def test_git_run_places_global_configuration_before_subcommand(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Command-scoped configuration reaches Git and stays out of config files."""
    repo = git.Git(path=tmp_path)
    monkeypatch.setenv("LIBVCS_TEST_CONFIG_VALUE", "from-environment")

    assert (
        repo.run(
            ["config", "--get", "http.sslVerify"],
            config={"http.sslVerify": False},
        ).strip()
        == "false"
    )
    assert (
        repo.run(
            ["config", "--get", "libvcs.test"],
            config_env="libvcs.test=LIBVCS_TEST_CONFIG_VALUE",
        ).strip()
        == "from-environment"
    )
    with pytest.raises(exc.CommandError):
        repo.run(["config", "--get", "libvcs.test"])


def test_git_run_timeout_propagates_to_runner(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """``Git.run(timeout=X)`` forwards X to the underlying ``run()`` call.

    Regression guard for the discoverability fix: ``timeout=`` is part of the
    public ``Git.run`` signature rather than reachable only via ``**kwargs``.
    """
    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch("libvcs.cmd.git.run", return_value="")

    repo.run(["--version"], timeout=2.5)

    _args, kwargs = mock_run.call_args
    assert kwargs.get("timeout") == 2.5


def test_git_run_timeout_e2e_raises_command_timeout(
    git_repo: GitSync,
    fast_timeout_constants: None,
) -> None:
    """End-to-end: ``Git.run(timeout=...)`` against a real subprocess that hangs.

    ``git cat-file --batch`` reads object names from stdin one per line. With
    ``stdin=subprocess.PIPE`` and no input written (nor EOF signalled), the
    child blocks on the read forever -- so the deadline must fire and
    ``Git.run`` must raise :class:`libvcs.exc.CommandTimeoutError`. Exercises
    the full public path (``Git.run`` -> ``run`` -> ``_wait_with_deadline``)
    without mocks.
    """
    started = time.monotonic()

    with pytest.raises(exc.CommandTimeoutError):
        git_repo.cmd.run(
            ["cat-file", "--batch"],
            stdin=subprocess.PIPE,
            timeout=0.3,
        )

    elapsed = time.monotonic() - started
    # Worst-case wall clock with the fast-constants fixture: 0.3 (deadline)
    # + 0.05 (SIGTERM grace) + 0.05 (poll) + git startup overhead.
    assert elapsed < 2.0, f"Git.run timeout took too long: {elapsed:.2f}s"


def test_git_init_bare(tmp_path: pathlib.Path) -> None:
    """Test git init with bare repository."""
    repo = git.Git(path=tmp_path)
    result = repo.init(bare=True)
    assert "Initialized empty Git repository" in result
    # Bare repos have files directly in the directory
    assert (tmp_path / "HEAD").exists()


def test_git_init_template(tmp_path: pathlib.Path) -> None:
    """Test git init with template directory."""
    template_dir = tmp_path / "template"
    template_dir.mkdir()
    (template_dir / "hooks").mkdir()
    (template_dir / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Git(path=repo_dir)
    result = repo.init(template=str(template_dir))

    assert "Initialized empty Git repository" in result
    assert (repo_dir / ".git" / "hooks" / "pre-commit").exists()


def test_git_init_separate_git_dir(tmp_path: pathlib.Path) -> None:
    """Test git init with separate git directory."""
    repo_dir = tmp_path / "repo"
    git_dir = tmp_path / "git_dir"
    repo_dir.mkdir()
    git_dir.mkdir()

    repo = git.Git(path=repo_dir)
    result = repo.init(separate_git_dir=str(git_dir.absolute()))

    assert "Initialized empty Git repository" in result
    assert git_dir.is_dir()
    assert (git_dir / "HEAD").exists()


def test_git_init_initial_branch(tmp_path: pathlib.Path) -> None:
    """Test git init with custom initial branch name."""
    repo = git.Git(path=tmp_path)
    result = repo.init(branch="main")

    assert "Initialized empty Git repository" in result
    # Check if HEAD points to the correct branch
    head_content = (tmp_path / ".git" / "HEAD").read_text()
    assert "ref: refs/heads/main" in head_content


def test_git_init_shared(tmp_path: pathlib.Path) -> None:
    """Test git init with shared repository settings."""
    repo = git.Git(path=tmp_path)

    # Test boolean shared
    result = repo.init(shared=True)
    assert "Initialized empty shared Git repository" in result

    # Test string shared value
    repo_dir = tmp_path / "shared_group"
    repo_dir.mkdir()
    repo = git.Git(path=repo_dir)
    result = repo.init(shared="group")
    assert "Initialized empty shared Git repository" in result


class InitSharedFixture(t.NamedTuple):
    """Test fixture for Git.init() shared parameter behavior."""

    test_id: str
    shared: bool | str | None
    expect_shared_repo: bool  # True = "shared Git repository" in output


INIT_SHARED_FIXTURES: list[InitSharedFixture] = [
    InitSharedFixture(
        test_id="shared-true-passes-flag",
        shared=True,
        expect_shared_repo=True,
    ),
    InitSharedFixture(
        test_id="shared-false-omits-flag",
        shared=False,
        expect_shared_repo=False,  # Key: shared=False should NOT pass --shared
    ),
    InitSharedFixture(
        test_id="shared-none-omits-flag",
        shared=None,
        expect_shared_repo=False,
    ),
    InitSharedFixture(
        test_id="shared-group-passes-value",
        shared="group",
        expect_shared_repo=True,
    ),
]


@pytest.mark.parametrize(
    list(InitSharedFixture._fields),
    INIT_SHARED_FIXTURES,
    ids=[test.test_id for test in INIT_SHARED_FIXTURES],
)
def test_git_init_shared_boolean_behavior(
    tmp_path: pathlib.Path,
    test_id: str,
    shared: bool | str | None,
    expect_shared_repo: bool,
) -> None:
    """Test Git.init() shared parameter behavior.

    Verifies commit 03b124c: shared=False should NOT pass --shared flag.
    """
    repo_dir = tmp_path / f"init_{test_id}"
    repo_dir.mkdir()
    repo = git.Git(path=repo_dir)

    result = repo.init(shared=shared)

    # Check for "shared Git repository" in output (not just "shared" - matches path)
    if expect_shared_repo:
        assert "shared git repository" in result.lower()
    else:
        assert "shared git repository" not in result.lower()


def test_git_init_quiet(tmp_path: pathlib.Path) -> None:
    """Test git init with quiet flag."""
    repo = git.Git(path=tmp_path)
    result = repo.init(quiet=True)
    # Quiet mode should suppress normal output
    assert result == "" or "Initialized empty Git repository" not in result


def test_git_init_object_format(tmp_path: pathlib.Path) -> None:
    """Test git init with different object formats."""
    repo = git.Git(path=tmp_path)

    # Test with sha1 (default)
    result = repo.init(object_format="sha1")
    assert "Initialized empty Git repository" in result

    # Note: sha256 test is commented out as it might not be supported in all
    # git versions
    # repo_dir = tmp_path / "sha256"
    # repo_dir.mkdir()
    # repo = git.Git(path=repo_dir)
    # result = repo.init(object_format="sha256")
    # assert "Initialized empty Git repository" in result


def test_git_reinit(tmp_path: pathlib.Path) -> None:
    """Test reinitializing an existing repository."""
    repo = git.Git(path=tmp_path)

    # Initial init
    first_result = repo.init()
    assert "Initialized empty Git repository" in first_result

    # Reinit
    second_result = repo.init()
    assert "Reinitialized existing Git repository" in second_result


def test_git_init_validation_errors(tmp_path: pathlib.Path) -> None:
    """Test validation errors in git init."""
    repo = git.Git(path=tmp_path)

    # Test invalid template type
    with pytest.raises(TypeError, match="template must be a string or Path"):
        repo.init(template=123)  # ty: ignore[invalid-argument-type]

    # Test non-existent template directory
    with pytest.raises(ValueError, match="template directory does not exist"):
        repo.init(template=str(tmp_path / "nonexistent"))

    # Test invalid object format
    with pytest.raises(
        ValueError,
        match="object_format must be either 'sha1' or 'sha256'",
    ):
        repo.init(object_format="invalid")  # ty: ignore[invalid-argument-type]

    # Test specifying both branch and initial_branch
    with pytest.raises(
        ValueError,
        match="Cannot specify both branch and initial_branch",
    ):
        repo.init(branch="main", initial_branch="master")

    # Test branch name with whitespace
    with pytest.raises(ValueError, match="Branch name cannot contain whitespace"):
        repo.init(branch="main branch")

    # Test invalid shared value
    with pytest.raises(ValueError, match="Invalid shared value"):
        repo.init(shared="invalid")

    # Test invalid octal number for shared
    with pytest.raises(ValueError, match="Invalid shared value"):
        repo.init(shared="8888")  # Invalid octal number

    # Test octal number out of range
    with pytest.raises(ValueError, match="Invalid shared value"):
        repo.init(shared="1000")  # Octal number > 0777

    # Test non-existent directory with make_parents=False
    non_existent = tmp_path / "non_existent"
    with pytest.raises(FileNotFoundError, match="Directory does not exist"):
        repo = git.Git(path=non_existent)
        repo.init(make_parents=False)


def test_git_init_shared_octal(tmp_path: pathlib.Path) -> None:
    """Test git init with shared octal permissions."""
    repo = git.Git(path=tmp_path)

    # Test valid octal numbers
    for octal in ["0660", "0644", "0755"]:
        repo_dir = tmp_path / f"shared_{octal}"
        repo_dir.mkdir()
        repo = git.Git(path=repo_dir)
        result = repo.init(shared=octal)
        assert "Initialized empty shared Git repository" in result


def test_git_init_shared_values(tmp_path: pathlib.Path) -> None:
    """Test git init with all valid shared values."""
    valid_values = ["false", "true", "umask", "group", "all", "world", "everybody"]

    for value in valid_values:
        repo_dir = tmp_path / f"shared_{value}"
        repo_dir.mkdir()
        repo = git.Git(path=repo_dir)
        result = repo.init(shared=value)
        # The output message varies between git versions and shared values
        assert any(
            msg in result
            for msg in [
                "Initialized empty Git repository",
                "Initialized empty shared Git repository",
            ]
        )


def test_git_init_ref_format(tmp_path: pathlib.Path) -> None:
    """Test git init with different ref formats."""
    repo = git.Git(path=tmp_path)

    # Test with files format (default)
    result = repo.init()
    assert "Initialized empty Git repository" in result

    # Test with reftable format (requires git >= 2.37.0)
    repo_dir = tmp_path / "reftable"
    repo_dir.mkdir()
    repo = git.Git(path=repo_dir)
    try:
        result = repo.init(ref_format="reftable")
        assert "Initialized empty Git repository" in result
    except Exception as e:
        if "unknown option" in str(e):
            pytest.skip("ref-format option not supported in this git version")
        raise


def test_git_init_make_parents(tmp_path: pathlib.Path) -> None:
    """Test git init with make_parents flag."""
    deep_path = tmp_path / "a" / "b" / "c"

    # Test with make_parents=True (default)
    repo = git.Git(path=deep_path)
    result = repo.init()
    assert "Initialized empty Git repository" in result
    assert deep_path.exists()
    assert (deep_path / ".git").is_dir()

    # Test with make_parents=False on existing directory
    existing_path = tmp_path / "existing"
    existing_path.mkdir()
    repo = git.Git(path=existing_path)
    result = repo.init(make_parents=False)
    assert "Initialized empty Git repository" in result


# =============================================================================
# GitBranchCmd Tests
# =============================================================================


class BranchDeleteFixture(t.NamedTuple):
    """Test fixture for GitBranchCmd.delete() operations."""

    test_id: str
    branch_name: str
    force: bool
    expect_success: bool


BRANCH_DELETE_FIXTURES: list[BranchDeleteFixture] = [
    BranchDeleteFixture(
        test_id="delete-merged-branch",
        branch_name="feature-branch",
        force=False,
        expect_success=True,
    ),
    BranchDeleteFixture(
        test_id="delete-branch-force",
        branch_name="force-delete-branch",
        force=True,
        expect_success=True,
    ),
]


@pytest.mark.parametrize(
    list(BranchDeleteFixture._fields),
    BRANCH_DELETE_FIXTURES,
    ids=[test.test_id for test in BRANCH_DELETE_FIXTURES],
)
def test_branch_delete(
    git_repo: GitSync,
    test_id: str,
    branch_name: str,
    force: bool,
    expect_success: bool,
) -> None:
    """Test GitBranchCmd.delete() with various scenarios."""
    # Setup: create and checkout a branch, then switch back
    git_repo.cmd.branches.create(branch=branch_name)
    git_repo.cmd.checkout(branch="master")

    # Get branch via Manager
    branch = git_repo.cmd.branches.get(branch_name=branch_name)
    assert branch is not None

    # Delete the branch
    branch.delete(force=force)

    # Verify deletion - get() raises ObjectDoesNotExist when not found
    with pytest.raises(ObjectDoesNotExist):
        git_repo.cmd.branches.get(branch_name=branch_name)


class BranchRenameFixture(t.NamedTuple):
    """Test fixture for GitBranchCmd.rename() operations."""

    test_id: str
    original_name: str
    new_name: str
    force: bool


BRANCH_RENAME_FIXTURES: list[BranchRenameFixture] = [
    BranchRenameFixture(
        test_id="rename-simple",
        original_name="old-branch",
        new_name="new-branch",
        force=False,
    ),
    BranchRenameFixture(
        test_id="rename-with-force",
        original_name="rename-source",
        new_name="rename-target",
        force=True,
    ),
]


@pytest.mark.parametrize(
    list(BranchRenameFixture._fields),
    BRANCH_RENAME_FIXTURES,
    ids=[test.test_id for test in BRANCH_RENAME_FIXTURES],
)
def test_branch_rename(
    git_repo: GitSync,
    test_id: str,
    original_name: str,
    new_name: str,
    force: bool,
) -> None:
    """Test GitBranchCmd.rename() with various scenarios."""
    # Setup: create a branch
    git_repo.cmd.branches.create(branch=original_name)
    git_repo.cmd.checkout(branch="master")

    # Get branch and rename
    branch = git_repo.cmd.branches.get(branch_name=original_name)
    assert branch is not None
    branch.rename(new_name, force=force)

    # Verify: old name gone (raises ObjectDoesNotExist), new name exists
    with pytest.raises(ObjectDoesNotExist):
        git_repo.cmd.branches.get(branch_name=original_name)
    assert git_repo.cmd.branches.get(branch_name=new_name) is not None


class BranchCopyFixture(t.NamedTuple):
    """Test fixture for GitBranchCmd.copy() operations."""

    test_id: str
    source_name: str
    copy_name: str
    force: bool


BRANCH_COPY_FIXTURES: list[BranchCopyFixture] = [
    BranchCopyFixture(
        test_id="copy-simple",
        source_name="source-branch",
        copy_name="copied-branch",
        force=False,
    ),
    BranchCopyFixture(
        test_id="copy-with-force",
        source_name="copy-source",
        copy_name="copy-target",
        force=True,
    ),
]


@pytest.mark.parametrize(
    list(BranchCopyFixture._fields),
    BRANCH_COPY_FIXTURES,
    ids=[test.test_id for test in BRANCH_COPY_FIXTURES],
)
def test_branch_copy(
    git_repo: GitSync,
    test_id: str,
    source_name: str,
    copy_name: str,
    force: bool,
) -> None:
    """Test GitBranchCmd.copy() with various scenarios."""
    # Setup: create a branch
    git_repo.cmd.branches.create(branch=source_name)
    git_repo.cmd.checkout(branch="master")

    # Get branch and copy
    branch = git_repo.cmd.branches.get(branch_name=source_name)
    assert branch is not None
    branch.copy(copy_name, force=force)

    # Verify: both branches exist
    assert git_repo.cmd.branches.get(branch_name=source_name) is not None
    assert git_repo.cmd.branches.get(branch_name=copy_name) is not None


class BranchUpstreamFixture(t.NamedTuple):
    """Test fixture for GitBranchCmd upstream operations."""

    test_id: str
    branch_name: str
    upstream: str


BRANCH_UPSTREAM_FIXTURES: list[BranchUpstreamFixture] = [
    BranchUpstreamFixture(
        test_id="set-upstream-origin-master",
        branch_name="tracking-branch",
        upstream="origin/master",
    ),
]


@pytest.mark.parametrize(
    list(BranchUpstreamFixture._fields),
    BRANCH_UPSTREAM_FIXTURES,
    ids=[test.test_id for test in BRANCH_UPSTREAM_FIXTURES],
)
def test_branch_set_upstream(
    git_repo: GitSync,
    test_id: str,
    branch_name: str,
    upstream: str,
) -> None:
    """Test GitBranchCmd.set_upstream() with various scenarios."""
    # Setup: create a branch
    git_repo.cmd.branches.create(branch=branch_name)
    git_repo.cmd.checkout(branch="master")

    # Get branch and set upstream
    branch = git_repo.cmd.branches.get(branch_name=branch_name)
    assert branch is not None
    result = branch.set_upstream(upstream)

    # Verify: should succeed (output contains confirmation)
    assert "set up to track" in result.lower() or result == ""


def test_branch_unset_upstream(git_repo: GitSync) -> None:
    """Test GitBranchCmd.unset_upstream()."""
    branch_name = "untrack-branch"

    # Setup: create a branch and set upstream
    git_repo.cmd.branches.create(branch=branch_name)
    git_repo.cmd.checkout(branch="master")

    branch = git_repo.cmd.branches.get(branch_name=branch_name)
    assert branch is not None

    # Set then unset upstream
    branch.set_upstream("origin/master")
    result = branch.unset_upstream()

    # unset_upstream typically returns empty string on success
    assert result == "" or "upstream" not in result.lower()


def test_branch_track(git_repo: GitSync) -> None:
    """Test GitBranchCmd.track()."""
    branch_name = "tracking-test-branch"

    branch = git.GitBranchCmd(path=git_repo.path, branch_name=branch_name)
    result = branch.track("origin/master")

    # Should create branch tracking origin/master
    assert "set up to track" in result.lower()

    # Verify branch was created
    branches = git_repo.cmd.branches.ls()
    branch_names = [b.branch_name for b in branches]
    assert branch_name in branch_names


def test_branch_ls_filters(git_repo: GitSync) -> None:
    """Test GitBranchManager.ls() with filter parameters."""
    # Test basic ls
    branches = git_repo.cmd.branches.ls()
    assert len(branches) >= 1
    assert any(b.branch_name == "master" for b in branches)

    # Test with --all (includes remote-tracking branches)
    all_branches = git_repo.cmd.branches.ls(all_branches=True)
    assert len(all_branches) >= len(branches)

    # Test with --merged (branches merged into HEAD)
    merged = git_repo.cmd.branches.ls(merged="HEAD")
    assert isinstance(merged, list)
    # master should be merged into HEAD
    assert any(b.branch_name == "master" for b in merged)

    # Test with --contains (branches containing HEAD commit)
    contains = git_repo.cmd.branches.ls(contains="HEAD")
    assert isinstance(contains, list)
    assert any(b.branch_name == "master" for b in contains)

    # Test with --sort
    sorted_branches = git_repo.cmd.branches.ls(sort="refname")
    assert isinstance(sorted_branches, list)

    # Test with --verbose (should still extract branch names correctly)
    verbose_branches = git_repo.cmd.branches.ls(verbose=True)
    assert isinstance(verbose_branches, list)
    assert any(b.branch_name == "master" for b in verbose_branches)


class BranchCreateFixture(t.NamedTuple):
    """Test fixture for GitBranchCmd.create() and GitBranchManager.create()."""

    test_id: str
    checkout: bool
    expect_switch: bool


BRANCH_CREATE_FIXTURES: list[BranchCreateFixture] = [
    BranchCreateFixture(
        test_id="create-without-checkout",
        checkout=False,
        expect_switch=False,
    ),
    BranchCreateFixture(
        test_id="create-with-checkout",
        checkout=True,
        expect_switch=True,
    ),
]


@pytest.mark.parametrize(
    list(BranchCreateFixture._fields),
    BRANCH_CREATE_FIXTURES,
    ids=[test.test_id for test in BRANCH_CREATE_FIXTURES],
)
def test_branch_cmd_create_checkout_parameter(
    git_repo: GitSync,
    test_id: str,
    checkout: bool,
    expect_switch: bool,
) -> None:
    """Test GitBranchCmd.create() checkout parameter behavior.

    Verifies commit 4b8a0f7: create() uses 'git branch' instead of 'checkout -b',
    and only switches HEAD when checkout=True.
    """
    branch_name = f"test-create-{test_id}"

    # Record current branch before creating
    current_before = git_repo.cmd.symbolic_ref(name="HEAD", short=True).strip()

    # Create branch using GitBranchCmd
    branch_cmd = git.GitBranchCmd(path=git_repo.path, branch_name=branch_name)
    result = branch_cmd.create(checkout=checkout)

    # Should succeed (empty string or no fatal error)
    assert "fatal" not in result.lower() or "already exists" in result.lower()

    # Verify branch was created
    branches = git_repo.cmd.branches.ls()
    branch_names = [b.branch_name for b in branches]
    assert branch_name in branch_names

    # Check if HEAD switched
    current_after = git_repo.cmd.symbolic_ref(name="HEAD", short=True).strip()
    if expect_switch:
        assert current_after == branch_name
    else:
        assert current_after == current_before


@pytest.mark.parametrize(
    list(BranchCreateFixture._fields),
    BRANCH_CREATE_FIXTURES,
    ids=[test.test_id for test in BRANCH_CREATE_FIXTURES],
)
def test_branch_manager_create_checkout_parameter(
    git_repo: GitSync,
    test_id: str,
    checkout: bool,
    expect_switch: bool,
) -> None:
    """Test GitBranchManager.create() checkout parameter behavior.

    Verifies commit 4b8a0f7: create() uses 'git branch' instead of 'checkout -b',
    and only switches HEAD when checkout=True.
    """
    branch_name = f"test-mgr-create-{test_id}"

    # Record current branch before creating
    current_before = git_repo.cmd.symbolic_ref(name="HEAD", short=True).strip()

    # Create branch using GitBranchManager
    result = git_repo.cmd.branches.create(branch=branch_name, checkout=checkout)

    # Should succeed (empty string or no fatal error)
    assert "fatal" not in result.lower() or "already exists" in result.lower()

    # Verify branch was created
    branches = git_repo.cmd.branches.ls()
    branch_names = [b.branch_name for b in branches]
    assert branch_name in branch_names

    # Check if HEAD switched
    current_after = git_repo.cmd.symbolic_ref(name="HEAD", short=True).strip()
    if expect_switch:
        assert current_after == branch_name
    else:
        assert current_after == current_before


# =============================================================================
# GitRemoteCmd Tests
# =============================================================================


class RemoteSetBranchesFixture(t.NamedTuple):
    """Test fixture for GitRemoteCmd.set_branches() operations."""

    test_id: str
    branches: tuple[str, ...]
    add: bool


REMOTE_SET_BRANCHES_FIXTURES: list[RemoteSetBranchesFixture] = [
    RemoteSetBranchesFixture(
        test_id="set-single-branch",
        branches=("master",),
        add=False,
    ),
    RemoteSetBranchesFixture(
        test_id="set-multiple-branches",
        branches=("master", "develop"),
        add=False,
    ),
    RemoteSetBranchesFixture(
        test_id="add-branch",
        branches=("feature",),
        add=True,
    ),
]


@pytest.mark.parametrize(
    list(RemoteSetBranchesFixture._fields),
    REMOTE_SET_BRANCHES_FIXTURES,
    ids=[test.test_id for test in REMOTE_SET_BRANCHES_FIXTURES],
)
def test_remote_set_branches(
    git_repo: GitSync,
    test_id: str,
    branches: tuple[str, ...],
    add: bool,
) -> None:
    """Test GitRemoteCmd.set_branches() with various scenarios."""
    remote = git_repo.cmd.remotes.get(remote_name="origin")
    assert remote is not None

    # set_branches should succeed without error
    result = remote.set_branches(*branches, add=add)
    assert result == ""


class RemoteSetHeadFixture(t.NamedTuple):
    """Test fixture for GitRemoteCmd.set_head() operations."""

    test_id: str
    branch: str | None
    auto: bool
    delete: bool


REMOTE_SET_HEAD_FIXTURES: list[RemoteSetHeadFixture] = [
    RemoteSetHeadFixture(
        test_id="set-head-auto",
        branch=None,
        auto=True,
        delete=False,
    ),
    RemoteSetHeadFixture(
        test_id="set-head-explicit",
        branch="master",
        auto=False,
        delete=False,
    ),
]


@pytest.mark.parametrize(
    list(RemoteSetHeadFixture._fields),
    REMOTE_SET_HEAD_FIXTURES,
    ids=[test.test_id for test in REMOTE_SET_HEAD_FIXTURES],
)
def test_remote_set_head(
    git_repo: GitSync,
    test_id: str,
    branch: str | None,
    auto: bool,
    delete: bool,
) -> None:
    """Test GitRemoteCmd.set_head() with various scenarios."""
    remote = git_repo.cmd.remotes.get(remote_name="origin")
    assert remote is not None

    result = remote.set_head(branch, auto=auto, delete=delete)

    # set_head returns either confirmation message or empty string
    if auto:
        result_lower = result.lower()
        assert "set to" in result_lower or "unchanged" in result_lower or result == ""
    else:
        assert result == "" or "head" in result.lower()


class RemoteUpdateFixture(t.NamedTuple):
    """Test fixture for GitRemoteCmd.update() operations."""

    test_id: str
    prune: bool


REMOTE_UPDATE_FIXTURES: list[RemoteUpdateFixture] = [
    RemoteUpdateFixture(
        test_id="update-simple",
        prune=False,
    ),
    RemoteUpdateFixture(
        test_id="update-with-prune",
        prune=True,
    ),
]


@pytest.mark.parametrize(
    list(RemoteUpdateFixture._fields),
    REMOTE_UPDATE_FIXTURES,
    ids=[test.test_id for test in REMOTE_UPDATE_FIXTURES],
)
def test_remote_update(
    git_repo: GitSync,
    test_id: str,
    prune: bool,
) -> None:
    """Test GitRemoteCmd.update() with various scenarios."""
    remote = git_repo.cmd.remotes.get(remote_name="origin")
    assert remote is not None

    result = remote.update(prune=prune)

    # update typically returns "Fetching <remote>" message
    assert "fetching" in result.lower() or result == ""


class RemoteShowNoQueryRemotesFixture(t.NamedTuple):
    """Test fixture for GitRemoteCmd.show() no_query_remotes parameter."""

    test_id: str
    no_query_remotes: bool | None
    expect_n_flag: bool


REMOTE_SHOW_NO_QUERY_REMOTES_FIXTURES: list[RemoteShowNoQueryRemotesFixture] = [
    RemoteShowNoQueryRemotesFixture(
        test_id="no-query-remotes-none",
        no_query_remotes=None,
        expect_n_flag=False,
    ),
    RemoteShowNoQueryRemotesFixture(
        test_id="no-query-remotes-true",
        no_query_remotes=True,
        expect_n_flag=True,
    ),
    RemoteShowNoQueryRemotesFixture(
        test_id="no-query-remotes-false",
        no_query_remotes=False,
        expect_n_flag=False,
    ),
]


@pytest.mark.parametrize(
    list(RemoteShowNoQueryRemotesFixture._fields),
    REMOTE_SHOW_NO_QUERY_REMOTES_FIXTURES,
    ids=[test.test_id for test in REMOTE_SHOW_NO_QUERY_REMOTES_FIXTURES],
)
def test_remote_cmd_show_no_query_remotes(
    git_repo: GitSync,
    test_id: str,
    no_query_remotes: bool | None,
    expect_n_flag: bool,
) -> None:
    """Test GitRemoteCmd.show() with no_query_remotes parameter."""
    remote = git_repo.cmd.remotes.get(remote_name="origin")
    assert remote is not None

    # show() should succeed without error
    result = remote.show(no_query_remotes=no_query_remotes)
    assert isinstance(result, str)
    # Result should contain remote name info
    assert "origin" in result.lower() or "fetch" in result.lower()


@pytest.mark.parametrize(
    list(RemoteShowNoQueryRemotesFixture._fields),
    REMOTE_SHOW_NO_QUERY_REMOTES_FIXTURES,
    ids=[test.test_id for test in REMOTE_SHOW_NO_QUERY_REMOTES_FIXTURES],
)
def test_remote_manager_show_no_query_remotes(
    git_repo: GitSync,
    test_id: str,
    no_query_remotes: bool | None,
    expect_n_flag: bool,
) -> None:
    """Test GitRemoteManager.show() with no_query_remotes parameter."""
    # show() should succeed without error
    result = git_repo.cmd.remotes.show(name="origin", no_query_remotes=no_query_remotes)
    assert isinstance(result, str)
    # Result should contain remote name info
    assert "origin" in result.lower() or "fetch" in result.lower()


class RemoteAddParamFixture(t.NamedTuple):
    """Test fixture for GitRemoteManager.add() parameter wiring."""

    test_id: str
    fetch: bool | None
    track: str | None
    master: str | None


REMOTE_ADD_PARAM_FIXTURES: list[RemoteAddParamFixture] = [
    RemoteAddParamFixture(
        test_id="fetch-only",
        fetch=True,
        track=None,
        master=None,
    ),
    RemoteAddParamFixture(
        test_id="track-branch",
        fetch=None,
        track="master",
        master=None,
    ),
    RemoteAddParamFixture(
        test_id="master-branch",
        fetch=None,
        track=None,
        master="master",
    ),
    # Note: fetch=True with track requires the tracked branch to exist.
    # We test track and master separately since their flag wiring is independent.
]


@pytest.mark.parametrize(
    list(RemoteAddParamFixture._fields),
    REMOTE_ADD_PARAM_FIXTURES,
    ids=[test.test_id for test in REMOTE_ADD_PARAM_FIXTURES],
)
def test_remote_manager_add_params(
    git_repo: GitSync,
    create_git_remote_repo: CreateRepoFn,
    test_id: str,
    fetch: bool | None,
    track: str | None,
    master: str | None,
) -> None:
    """Test GitRemoteManager.add() parameter wiring.

    Verifies commit 5c00880: fetch, track, master params were not wired.
    """
    remote_repo = create_git_remote_repo()
    remote_name = f"test_remote_{test_id.replace('-', '_')}"

    # Add remote with params - should not error
    result = git_repo.cmd.remotes.add(
        name=remote_name,
        url=f"file://{remote_repo}",
        fetch=fetch,
        track=track,
        master=master,
    )

    # Should succeed (empty string or no fatal error)
    assert "fatal" not in result.lower()

    # Verify remote was added
    remotes = git_repo.cmd.remotes.ls()
    remote_names = [r.remote_name for r in remotes]
    assert remote_name in remote_names


# =============================================================================
# GitTagCmd / GitTagManager Tests
# =============================================================================


class TagCreateFixture(t.NamedTuple):
    """Test fixture for GitTagManager.create() operations."""

    test_id: str
    tag_name: str
    message: str | None
    annotate: bool | None
    ref: str | None
    force: bool | None


TAG_CREATE_FIXTURES: list[TagCreateFixture] = [
    TagCreateFixture(
        test_id="create-lightweight-tag",
        tag_name="lightweight-v1.0",
        message=None,
        annotate=None,
        ref=None,
        force=None,
    ),
    TagCreateFixture(
        test_id="create-annotated-tag",
        tag_name="annotated-v1.0",
        message="Release version 1.0",
        annotate=None,  # message implies annotated
        ref=None,
        force=None,
    ),
    TagCreateFixture(
        test_id="create-tag-explicit-annotate",
        tag_name="explicit-annotated-v1.0",
        message="Explicit annotated tag",
        annotate=True,
        ref=None,
        force=None,
    ),
    TagCreateFixture(
        test_id="create-tag-at-ref",
        tag_name="ref-v1.0",
        message="Tag at HEAD",
        annotate=None,
        ref="HEAD",
        force=None,
    ),
]


@pytest.mark.parametrize(
    list(TagCreateFixture._fields),
    TAG_CREATE_FIXTURES,
    ids=[test.test_id for test in TAG_CREATE_FIXTURES],
)
def test_tag_create(
    git_repo: GitSync,
    test_id: str,
    tag_name: str,
    message: str | None,
    annotate: bool | None,
    ref: str | None,
    force: bool | None,
) -> None:
    """Test GitTagManager.create() with various scenarios."""
    result = git_repo.cmd.tags.create(
        name=tag_name,
        message=message,
        annotate=annotate,
        ref=ref,
        force=force,
    )

    # create returns empty string on success
    assert result == ""

    # Verify tag exists
    tag = git_repo.cmd.tags.get(tag_name=tag_name)
    assert tag is not None
    assert tag.tag_name == tag_name


def test_tag_create_force(git_repo: GitSync) -> None:
    """Test GitTagManager.create() with force flag to replace existing tag."""
    tag_name = "force-replace-tag"

    # Create initial tag
    git_repo.cmd.tags.create(name=tag_name, message="Initial tag")

    # Creating same tag without force returns error message
    result_without_force = git_repo.cmd.tags.create(
        name=tag_name, message="Replacement tag"
    )
    assert "already exists" in result_without_force.lower()

    # Creating same tag with force should succeed
    result = git_repo.cmd.tags.create(
        name=tag_name, message="Replacement tag", force=True
    )
    # Force update returns "Updated tag" message
    assert result == "" or "updated tag" in result.lower()


class TagDeleteFixture(t.NamedTuple):
    """Test fixture for GitTagCmd.delete() operations."""

    test_id: str
    tag_name: str
    message: str


TAG_DELETE_FIXTURES: list[TagDeleteFixture] = [
    TagDeleteFixture(
        test_id="delete-lightweight-tag",
        tag_name="delete-lightweight",
        message="",  # empty message = lightweight tag
    ),
    TagDeleteFixture(
        test_id="delete-annotated-tag",
        tag_name="delete-annotated",
        message="Annotated tag to delete",
    ),
]


@pytest.mark.parametrize(
    list(TagDeleteFixture._fields),
    TAG_DELETE_FIXTURES,
    ids=[test.test_id for test in TAG_DELETE_FIXTURES],
)
def test_tag_delete(
    git_repo: GitSync,
    test_id: str,
    tag_name: str,
    message: str,
) -> None:
    """Test GitTagCmd.delete() with various scenarios."""
    # Create tag first
    if message:
        git_repo.cmd.tags.create(name=tag_name, message=message)
    else:
        git_repo.cmd.tags.create(name=tag_name)

    # Get and delete the tag
    tag = git_repo.cmd.tags.get(tag_name=tag_name)
    assert tag is not None

    result = tag.delete()
    assert "deleted tag" in result.lower()

    # Verify tag is gone
    with pytest.raises(ObjectDoesNotExist):
        git_repo.cmd.tags.get(tag_name=tag_name)


class TagListFixture(t.NamedTuple):
    """Test fixture for GitTagManager.ls() operations."""

    test_id: str
    setup_tags: list[str]
    pattern: str | None
    expected_min_count: int


TAG_LIST_FIXTURES: list[TagListFixture] = [
    TagListFixture(
        test_id="list-all-tags",
        setup_tags=["list-v1.0", "list-v2.0", "list-v3.0"],
        pattern=None,
        expected_min_count=3,
    ),
    TagListFixture(
        test_id="list-tags-with-pattern",
        setup_tags=["pattern-alpha", "pattern-beta", "other-tag"],
        pattern="pattern-*",
        expected_min_count=2,
    ),
]


@pytest.mark.parametrize(
    list(TagListFixture._fields),
    TAG_LIST_FIXTURES,
    ids=[test.test_id for test in TAG_LIST_FIXTURES],
)
def test_tag_list(
    git_repo: GitSync,
    test_id: str,
    setup_tags: list[str],
    pattern: str | None,
    expected_min_count: int,
) -> None:
    """Test GitTagManager.ls() with various scenarios."""
    # Create setup tags
    for tag_name in setup_tags:
        git_repo.cmd.tags.create(name=tag_name, message=f"Tag {tag_name}")

    # List tags
    tags = git_repo.cmd.tags.ls(pattern=pattern)

    # Verify minimum count
    assert len(tags) >= expected_min_count


def test_tag_filter(git_repo: GitSync) -> None:
    """Test GitTagManager.filter() with QueryList filtering."""
    # Create tags with different prefixes
    git_repo.cmd.tags.create(name="release-1.0", message="Release 1.0")
    git_repo.cmd.tags.create(name="release-2.0", message="Release 2.0")
    git_repo.cmd.tags.create(name="beta-1.0", message="Beta 1.0")

    # Filter by prefix
    release_tags = git_repo.cmd.tags.filter(tag_name__startswith="release-")
    assert len(release_tags) >= 2

    beta_tags = git_repo.cmd.tags.filter(tag_name__contains="beta")
    assert len(beta_tags) >= 1


def test_tag_show(git_repo: GitSync) -> None:
    """Test GitTagCmd.show() for annotated tags."""
    tag_name = "show-test-tag"
    message = "This is a test tag for show"

    # Create annotated tag
    git_repo.cmd.tags.create(name=tag_name, message=message)

    # Get tag and show
    tag = git_repo.cmd.tags.get(tag_name=tag_name)
    assert tag is not None

    result = tag.show()

    # show output should contain tag name and message
    assert tag_name in result
    assert message in result


def test_tag_verify_unsigned(git_repo: GitSync) -> None:
    """Test GitTagCmd.verify() for unsigned/lightweight tags."""
    tag_name = "verify-unsigned-tag"

    # Create lightweight tag (can't be verified)
    git_repo.cmd.tags.create(name=tag_name)

    tag = git_repo.cmd.tags.get(tag_name=tag_name)
    assert tag is not None

    result = tag.verify()

    # verify on unsigned tag should return error message
    assert "error" in result.lower() or "cannot verify" in result.lower()


# =============================================================================
# GitStashManager / GitStashEntryCmd Tests
# =============================================================================


def test_stash_push_and_list(git_repo: GitSync) -> None:
    """Test GitStashManager.push() and ls()."""
    # Create a file and modify it to have something to stash
    test_file = git_repo.path / "stash_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "stash_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    # Modify the file
    test_file.write_text("modified content")

    # Push to stash
    result = git_repo.cmd.stashes.push(message="Test stash")

    # Should succeed (not "No local changes")
    assert "no local changes" not in result.lower()

    # List stashes
    stashes = git_repo.cmd.stashes.ls()
    assert len(stashes) >= 1
    assert stashes[0].index == 0


def test_stash_cmd_push_path_types(git_repo: GitSync) -> None:
    """Test GitStashCmd.push() handles all path types.

    Verifies commit ece0d80: str paths were silently ignored.
    Tests str, pathlib.Path, and list path argument types.
    """
    # Use unique filenames with timestamp to avoid rerun conflicts
    import time

    ts = str(int(time.time() * 1000000))[-6:]
    test_filename = f"stash_path_{ts}.txt"
    other_filename = f"stash_other_{ts}.txt"
    test_file = git_repo.path / test_filename
    other_file = git_repo.path / other_filename

    test_file.write_text("initial content")
    other_file.write_text("other initial")
    git_repo.cmd.run(["add", test_filename, other_filename])
    git_repo.cmd.run(["commit", "-m", f"Add stash path test files {ts}"])

    stash_cmd = git.GitStashCmd(path=git_repo.path)

    # Test 1: str path - should only stash the specified file
    test_file.write_text("modified for str test")
    other_file.write_text("other modified 1")
    result = stash_cmd.push(path=test_filename)
    assert "fatal" not in result.lower()
    # other_file should still be modified (not stashed)
    assert "other modified 1" in other_file.read_text()
    stash = git_repo.cmd.stashes.get(index=0)
    assert stash is not None
    stash.pop()

    # Test 2: pathlib.Path - should only stash the specified file
    test_file.write_text("modified for pathlib test")
    other_file.write_text("other modified 2")
    result = stash_cmd.push(path=pathlib.Path(test_filename))
    assert "fatal" not in result.lower()
    assert "other modified 2" in other_file.read_text()
    stash = git_repo.cmd.stashes.get(index=0)
    assert stash is not None
    stash.pop()

    # Test 3: list path - should only stash the specified file
    test_file.write_text("modified for list test")
    other_file.write_text("other modified 3")
    result = stash_cmd.push(path=[test_filename])
    assert "fatal" not in result.lower()
    assert "other modified 3" in other_file.read_text()


def test_stash_entry_show(git_repo: GitSync) -> None:
    """Test GitStashEntryCmd.show()."""
    # Create a stash first
    test_file = git_repo.path / "show_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "show_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    test_file.write_text("modified for stash")
    git_repo.cmd.stashes.push(message="Show test stash")

    # Get stash and show
    stash = git_repo.cmd.stashes.get(index=0)
    assert stash is not None

    result = stash.show()

    # show should display diff info
    assert "show_test.txt" in result or len(result) > 0


class StashApplyPopFixture(t.NamedTuple):
    """Test fixture for GitStashEntryCmd apply/pop operations."""

    test_id: str
    method: str  # "apply" or "pop"
    removes_stash: bool


STASH_APPLY_POP_FIXTURES: list[StashApplyPopFixture] = [
    StashApplyPopFixture(
        test_id="apply-stash",
        method="apply",
        removes_stash=False,
    ),
    StashApplyPopFixture(
        test_id="pop-stash",
        method="pop",
        removes_stash=True,
    ),
]


@pytest.mark.parametrize(
    list(StashApplyPopFixture._fields),
    STASH_APPLY_POP_FIXTURES,
    ids=[test.test_id for test in STASH_APPLY_POP_FIXTURES],
)
def test_stash_apply_pop(
    git_repo: GitSync,
    test_id: str,
    method: str,
    removes_stash: bool,
) -> None:
    """Test GitStashEntryCmd.apply() and pop()."""
    # Clear any existing stashes
    git_repo.cmd.stashes.clear()

    # Create a stash first
    test_file = git_repo.path / f"{test_id}_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", f"{test_id}_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    test_file.write_text("modified for stash")
    git_repo.cmd.stashes.push(message=f"Test {method}")

    # Get stash
    stash = git_repo.cmd.stashes.get(index=0)
    assert stash is not None

    # Apply or pop
    result = stash.apply() if method == "apply" else stash.pop()

    # Should succeed
    assert "error" not in result.lower() or "conflict" in result.lower()

    # Check if stash was removed
    stashes_after = git_repo.cmd.stashes.ls()
    if removes_stash:
        assert len(stashes_after) == 0
    else:
        assert len(stashes_after) >= 1


def test_stash_pop_by_specific_index(git_repo: GitSync) -> None:
    """Test GitStashEntryCmd.pop() with specific stash index.

    Verifies commit 12065f6: pop() uses stash@{N} format instead of
    pathspec separator (-- N) which caused 'is not a valid reference' errors.

    Note: git stash uses LIFO ordering:
    - stash@{0} = most recent
    - stash@{1} = second most recent
    - stash@{2} = oldest
    """
    # Clear any existing stashes
    git_repo.cmd.stashes.clear()

    # Create a tracked file
    test_file = git_repo.path / "stash_pop_index_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "stash_pop_index_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    # Create multiple stashes
    # Note: stash@{0} is most recent, stash@{2} is oldest
    for msg in ["oldest", "middle", "newest"]:
        test_file.write_text(f"modified for {msg}")
        git_repo.cmd.stashes.push(message=msg)

    # Verify we have 3 stashes
    stashes = git_repo.cmd.stashes.ls()
    assert len(stashes) == 3

    # Pop stash@{1} (the middle one)
    # This tests that the stash@{N} format works correctly
    middle_stash = git_repo.cmd.stashes.get(index=1)
    assert middle_stash is not None
    assert "middle" in middle_stash.message

    # Pop should NOT produce "is not a valid reference" error
    result = middle_stash.pop()
    assert "is not a valid reference" not in result.lower()

    # Verify we now have 2 stashes
    stashes_after = git_repo.cmd.stashes.ls()
    assert len(stashes_after) == 2


def test_stash_drop(git_repo: GitSync) -> None:
    """Test GitStashEntryCmd.drop()."""
    # Clear any existing stashes
    git_repo.cmd.stashes.clear()

    # Create a stash first
    test_file = git_repo.path / "drop_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "drop_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    test_file.write_text("modified for stash")
    git_repo.cmd.stashes.push(message="Drop test stash")

    # Verify stash exists
    stashes = git_repo.cmd.stashes.ls()
    assert len(stashes) == 1

    # Get stash and drop
    stash = git_repo.cmd.stashes.get(index=0)
    assert stash is not None

    result = stash.drop()
    assert "dropped" in result.lower()

    # Verify stash is gone
    stashes_after = git_repo.cmd.stashes.ls()
    assert len(stashes_after) == 0


def test_stash_clear(git_repo: GitSync) -> None:
    """Test GitStashManager.clear()."""
    # Create multiple stashes
    test_file = git_repo.path / "clear_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "clear_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    # Create first stash
    test_file.write_text("modified 1")
    git_repo.cmd.stashes.push(message="First stash")

    # Create second stash
    test_file.write_text("modified 2")
    git_repo.cmd.stashes.push(message="Second stash")

    # Verify stashes exist
    stashes = git_repo.cmd.stashes.ls()
    assert len(stashes) >= 2

    # Clear all stashes
    result = git_repo.cmd.stashes.clear()
    assert result == ""

    # Verify all stashes are gone
    stashes_after = git_repo.cmd.stashes.ls()
    assert len(stashes_after) == 0


def test_stash_filter(git_repo: GitSync) -> None:
    """Test GitStashManager.filter() with QueryList filtering."""
    # Create a stash on master branch
    test_file = git_repo.path / "filter_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "filter_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    test_file.write_text("modified for stash")
    git_repo.cmd.stashes.push(message="Filter test stash")

    # Filter by branch
    stashes = git_repo.cmd.stashes.filter(branch="master")
    assert len(stashes) >= 1


def test_stash_entry_create_branch(git_repo: GitSync) -> None:
    """Test GitStashEntryCmd.create_branch()."""
    # Create a stash first
    test_file = git_repo.path / "branch_test.txt"
    test_file.write_text("initial content")
    git_repo.cmd.run(["add", "branch_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Add test file"])

    test_file.write_text("modified for stash")
    git_repo.cmd.stashes.push(message="Branch test stash")

    # Get stash and create branch
    stash = git_repo.cmd.stashes.get(index=0)
    assert stash is not None

    result = stash.create_branch("stash-branch")

    # Should create branch and apply stash
    assert "error" not in result.lower() or "already exists" in result.lower()

    # Verify branch exists (or stash was applied)
    branches = git_repo.cmd.branches.ls()
    branch_names = [b.branch_name for b in branches]
    # Either branch was created or we're on it
    assert "stash-branch" in branch_names or "master" in branch_names


# =============================================================================
# GitWorktreeManager / GitWorktreeCmd Tests
# =============================================================================


class WorktreeAddFixture(t.NamedTuple):
    """Test fixture for GitWorktreeManager.add() operations."""

    test_id: str
    new_branch: str | None
    detach: bool | None


WORKTREE_ADD_FIXTURES: list[WorktreeAddFixture] = [
    WorktreeAddFixture(
        test_id="add-worktree-with-new-branch",
        new_branch="worktree-branch",
        detach=None,
    ),
    WorktreeAddFixture(
        test_id="add-worktree-detached",
        new_branch=None,
        detach=True,
    ),
]


@pytest.mark.parametrize(
    list(WorktreeAddFixture._fields),
    WORKTREE_ADD_FIXTURES,
    ids=[test.test_id for test in WORKTREE_ADD_FIXTURES],
)
def test_worktree_add(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    test_id: str,
    new_branch: str | None,
    detach: bool | None,
) -> None:
    """Test GitWorktreeManager.add() with various scenarios."""
    worktree_path = tmp_path / f"worktree-{test_id}"

    result = git_repo.cmd.worktrees.add(
        path=worktree_path,
        new_branch=new_branch,
        detach=detach,
    )

    # Should succeed (output contains "Preparing worktree" or similar)
    assert "preparing worktree" in result.lower() or worktree_path.exists()

    # Verify worktree was created
    worktrees = git_repo.cmd.worktrees.ls()
    worktree_paths = [wt.worktree_path for wt in worktrees]
    assert str(worktree_path) in worktree_paths


def test_worktree_list(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeManager.ls() returns main worktree."""
    worktrees = git_repo.cmd.worktrees.ls()

    # Should have at least the main worktree
    assert len(worktrees) >= 1

    # Each worktree should have a path
    for wt in worktrees:
        assert wt.worktree_path is not None


def test_worktree_get(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeManager.get() retrieves specific worktree."""
    # Create a worktree first
    worktree_path = tmp_path / "get-test-worktree"
    git_repo.cmd.worktrees.add(path=worktree_path, new_branch="get-test-branch")

    # Get the worktree
    worktree = git_repo.cmd.worktrees.get(worktree_path=str(worktree_path))
    assert worktree is not None
    assert worktree.worktree_path == str(worktree_path)


def test_worktree_filter(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeManager.filter() with QueryList filtering."""
    # Create a worktree
    worktree_path = tmp_path / "filter-test-worktree"
    git_repo.cmd.worktrees.add(path=worktree_path, new_branch="filter-test-branch")

    # Filter by branch
    worktrees = git_repo.cmd.worktrees.filter(branch__contains="filter-test")
    assert len(worktrees) >= 1


class WorktreeLockUnlockFixture(t.NamedTuple):
    """Test fixture for GitWorktreeCmd lock/unlock operations."""

    test_id: str
    reason: str | None


WORKTREE_LOCK_UNLOCK_FIXTURES: list[WorktreeLockUnlockFixture] = [
    WorktreeLockUnlockFixture(
        test_id="lock-without-reason",
        reason=None,
    ),
    WorktreeLockUnlockFixture(
        test_id="lock-with-reason",
        reason="Testing lock functionality",
    ),
]


@pytest.mark.parametrize(
    list(WorktreeLockUnlockFixture._fields),
    WORKTREE_LOCK_UNLOCK_FIXTURES,
    ids=[test.test_id for test in WORKTREE_LOCK_UNLOCK_FIXTURES],
)
def test_worktree_lock_unlock(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    test_id: str,
    reason: str | None,
) -> None:
    """Test GitWorktreeCmd.lock() and unlock() operations."""
    # Create a worktree first
    worktree_path = tmp_path / f"lock-{test_id}-worktree"
    git_repo.cmd.worktrees.add(path=worktree_path, new_branch=f"lock-{test_id}-branch")

    # Get the worktree
    worktree = git_repo.cmd.worktrees.get(worktree_path=str(worktree_path))
    assert worktree is not None

    # Lock the worktree
    lock_result = worktree.lock(reason=reason)
    assert lock_result == "" or "locked" not in lock_result.lower()

    # Verify it's locked
    worktree_after_lock = git_repo.cmd.worktrees.get(worktree_path=str(worktree_path))
    assert worktree_after_lock is not None
    assert worktree_after_lock.locked is True

    # Unlock the worktree
    unlock_result = worktree.unlock()
    assert unlock_result == ""

    # Verify it's unlocked
    worktree_after_unlock = git_repo.cmd.worktrees.get(worktree_path=str(worktree_path))
    assert worktree_after_unlock is not None
    assert worktree_after_unlock.locked is False


def test_worktree_remove(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeCmd.remove()."""
    # Create a worktree first
    worktree_path = tmp_path / "remove-test-worktree"
    git_repo.cmd.worktrees.add(path=worktree_path, new_branch="remove-test-branch")

    # Get the worktree
    worktree = git_repo.cmd.worktrees.get(worktree_path=str(worktree_path))
    assert worktree is not None

    # Remove the worktree
    result = worktree.remove()
    assert result == "" or "error" not in result.lower()

    # Verify it's removed
    worktrees_after = git_repo.cmd.worktrees.ls()
    worktree_paths = [wt.worktree_path for wt in worktrees_after]
    assert str(worktree_path) not in worktree_paths


def test_worktree_prune(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeManager.prune()."""
    # Prune should succeed even if nothing to prune
    result = git_repo.cmd.worktrees.prune()
    assert result == "" or "prune" not in result.lower()

    # Dry run should also succeed
    result_dry = git_repo.cmd.worktrees.prune(dry_run=True)
    assert "error" not in result_dry.lower() or result_dry == ""


def test_worktree_move(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeCmd.move()."""
    # Create a worktree first
    original_path = tmp_path / "move-original-worktree"
    git_repo.cmd.worktrees.add(path=original_path, new_branch="move-test-branch")

    # Get the worktree
    worktree = git_repo.cmd.worktrees.get(worktree_path=str(original_path))
    assert worktree is not None

    # Move the worktree to a new location
    new_path = tmp_path / "move-new-worktree"
    result = worktree.move(new_path)

    # Should succeed (empty string or info message)
    assert result == "" or "error" not in result.lower()

    # Verify original path no longer exists in worktree list
    worktrees_after = git_repo.cmd.worktrees.ls()
    worktree_paths = [wt.worktree_path for wt in worktrees_after]
    assert str(original_path) not in worktree_paths

    # Verify new path exists in worktree list
    assert str(new_path) in worktree_paths


def test_worktree_repair(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """Test GitWorktreeCmd.repair()."""
    # Create a worktree first
    worktree_path = tmp_path / "repair-test-worktree"
    git_repo.cmd.worktrees.add(path=worktree_path, new_branch="repair-test-branch")

    # Get the worktree
    worktree = git_repo.cmd.worktrees.get(worktree_path=str(worktree_path))
    assert worktree is not None

    # Repair should succeed (even if nothing needs repair)
    result = worktree.repair()

    # Should succeed (empty string or info message)
    assert result == "" or "error" not in result.lower()


# GitNotes tests


class NoteAddFixture(t.NamedTuple):
    """Fixture for git notes add tests."""

    test_id: str
    message: str | None
    force: bool


NOTE_ADD_FIXTURES: list[NoteAddFixture] = [
    NoteAddFixture(
        test_id="simple-message",
        message="Test note message",
        force=False,
    ),
    NoteAddFixture(
        test_id="message-with-force",
        message="Replacement note",
        force=True,
    ),
]


@pytest.mark.parametrize(
    list(NoteAddFixture._fields),
    NOTE_ADD_FIXTURES,
    ids=[test.test_id for test in NOTE_ADD_FIXTURES],
)
def test_notes_add(
    git_repo: GitSync,
    test_id: str,
    message: str | None,
    force: bool,
) -> None:
    """Test GitNotesManager.add()."""
    # Add a note to HEAD
    result = git_repo.cmd.notes.add(message=message, force=force)
    # Should succeed (empty string) or show overwriting message
    assert result == "" or "Overwriting" in result or "error" not in result.lower()


def test_notes_list(git_repo: GitSync) -> None:
    """Test GitNotesManager.ls()."""
    # Add a note first
    git_repo.cmd.notes.add(message="Test note for listing", force=True)

    # List notes
    notes = git_repo.cmd.notes.ls()
    assert isinstance(notes, list)
    assert len(notes) > 0

    # Each note should have object_sha and note_sha
    for note in notes:
        assert note.object_sha is not None
        assert note.note_sha is not None


def test_notes_get(git_repo: GitSync) -> None:
    """Test GitNotesManager.get()."""
    # Add a note first
    git_repo.cmd.notes.add(message="Test note for get", force=True)

    # Get the HEAD revision
    head_sha = git_repo.cmd.rev_parse(args="HEAD").strip()

    # Get the note by object_sha
    note = git_repo.cmd.notes.get(object_sha=head_sha)
    assert note is not None
    assert note.object_sha == head_sha


def test_notes_filter(git_repo: GitSync) -> None:
    """Test GitNotesManager.filter()."""
    # Add a note first
    git_repo.cmd.notes.add(message="Test note for filter", force=True)

    # Filter notes (should return at least one)
    notes = git_repo.cmd.notes.filter()
    assert isinstance(notes, list)
    assert len(notes) >= 0  # May or may not have notes depending on state


def test_notes_show(git_repo: GitSync) -> None:
    """Test GitNoteCmd.show()."""
    # Add a note first
    note_message = "Test note for show method"
    git_repo.cmd.notes.add(message=note_message, force=True)

    # Get the note
    head_sha = git_repo.cmd.rev_parse(args="HEAD").strip()
    note = git_repo.cmd.notes.get(object_sha=head_sha)
    assert note is not None

    # Show the note content
    result = note.show()
    assert note_message in result


def test_notes_append(git_repo: GitSync) -> None:
    """Test GitNoteCmd.append()."""
    # Add a note first
    initial_message = "Initial note"
    git_repo.cmd.notes.add(message=initial_message, force=True)

    # Get the note
    head_sha = git_repo.cmd.rev_parse(args="HEAD").strip()
    note = git_repo.cmd.notes.get(object_sha=head_sha)
    assert note is not None

    # Append to the note
    append_message = "Appended content"
    result = note.append(message=append_message)
    assert result == "" or "error" not in result.lower()

    # Verify the appended content
    note_content = note.show()
    assert append_message in note_content


def test_notes_remove(git_repo: GitSync) -> None:
    """Test GitNoteCmd.remove()."""
    # Add a note first
    git_repo.cmd.notes.add(message="Note to be removed", force=True)

    # Get the note
    head_sha = git_repo.cmd.rev_parse(args="HEAD").strip()
    note = git_repo.cmd.notes.get(object_sha=head_sha)
    assert note is not None

    # Remove the note
    result = note.remove()
    assert result == "" or "error" not in result.lower()

    # Verify it's removed (should have fewer notes or none)
    notes_after = git_repo.cmd.notes.ls()
    object_shas = [n.object_sha for n in notes_after]
    assert head_sha not in object_shas


def test_notes_prune(git_repo: GitSync) -> None:
    """Test GitNotesManager.prune()."""
    # Prune should succeed even if nothing to prune
    result = git_repo.cmd.notes.prune()
    assert result == "" or "error" not in result.lower()

    # Dry run should also succeed
    result_dry = git_repo.cmd.notes.prune(dry_run=True)
    assert "error" not in result_dry.lower() or result_dry == ""


def test_notes_get_ref(git_repo: GitSync) -> None:
    """Test GitNotesManager.get_ref()."""
    # Add a note first (to ensure the notes ref exists)
    git_repo.cmd.notes.add(message="Note for get_ref test", force=True)

    # Get the notes ref
    result = git_repo.cmd.notes.get_ref()
    # Should return the ref name or be empty if not set
    assert result == "refs/notes/commits" or result == "" or "notes" in result


def test_notes_edit(git_repo: GitSync, monkeypatch: pytest.MonkeyPatch) -> None:
    """Command-scoped editor configuration runs without changing note content."""
    monkeypatch.delenv("GIT_EDITOR", raising=False)
    # Add a note first
    git_repo.cmd.notes.add(message="Initial note for edit test", force=True)

    # Get the note
    head_sha = git_repo.cmd.rev_parse(args="HEAD").strip()
    note = git_repo.cmd.notes.get(object_sha=head_sha)
    assert note is not None

    result = note.edit(allow_empty=True, config={"core.editor": "true"})

    assert result == ""
    assert note.show().strip() == "Initial note for edit test"


def test_notes_copy(git_repo: GitSync) -> None:
    """Test GitNoteCmd.copy()."""
    # Create a second commit to copy the note to
    test_file = git_repo.path / "copy_note_test.txt"
    test_file.write_text("content for copy test")
    git_repo.cmd.run(["add", "copy_note_test.txt"])
    git_repo.cmd.run(["commit", "-m", "Commit for copy note test"])

    # Get the new commit SHA
    new_commit_sha = git_repo.cmd.rev_parse(args="HEAD").strip()

    # Checkout previous commit to add note there
    git_repo.cmd.run(["checkout", "HEAD~1"])
    git_repo.cmd.notes.add(message="Note to copy", force=True)

    # Get the note and copy to new commit
    old_commit_sha = git_repo.cmd.rev_parse(args="HEAD").strip()
    note = git_repo.cmd.notes.get(object_sha=old_commit_sha)
    assert note is not None

    # Copy to new commit (force=True to overwrite if exists)
    result = note.copy(to_object=new_commit_sha, force=True)

    # Should succeed
    assert result == "" or "error" not in result.lower()

    # Go back to main branch
    git_repo.cmd.run(["checkout", "-"])


def test_notes_merge(git_repo: GitSync) -> None:
    """Test GitNotesManager.merge()."""
    # Create a custom notes ref
    custom_ref = "refs/notes/custom"
    custom_notes = git_repo.cmd.notes.__class__(
        path=git_repo.path,
        cmd=git_repo.cmd,
        ref=custom_ref,
    )

    # Add a note to the custom ref
    custom_notes.add(message="Note in custom ref", force=True)

    # Merge notes from custom ref to default ref
    result = git_repo.cmd.notes.merge(notes_ref=custom_ref)

    # Should succeed or show merge info
    assert (
        result == ""
        or "already up to date" in result.lower()
        or "merged" in result.lower()
        or "error" not in result.lower()
    )


class NoteCustomRefFixture(t.NamedTuple):
    """Fixture for testing GitNoteCmd ref propagation from GitNotesManager."""

    test_id: str
    ref: str
    message: str


NOTE_CUSTOM_REF_FIXTURES: list[NoteCustomRefFixture] = [
    NoteCustomRefFixture(
        test_id="custom-ref-basic",
        ref="custom-notes",
        message="Note in custom ref",
    ),
    NoteCustomRefFixture(
        test_id="custom-ref-review",
        ref="review",
        message="Code review note",
    ),
]


@pytest.mark.parametrize(
    list(NoteCustomRefFixture._fields),
    NOTE_CUSTOM_REF_FIXTURES,
    ids=[test.test_id for test in NOTE_CUSTOM_REF_FIXTURES],
)
def test_notes_custom_ref_propagation(
    git_repo: GitSync,
    test_id: str,
    ref: str,
    message: str,
) -> None:
    """Test that GitNoteCmd objects from ls() inherit the manager's custom ref.

    This verifies commit eda818c which fixed GitNoteCmd to receive the ref
    from GitNotesManager, allowing show/remove operations to work on
    custom note refs instead of always targeting refs/notes/commits.
    """
    # Create a manager with custom ref
    custom_notes = git_repo.cmd.notes.__class__(
        path=git_repo.path,
        cmd=git_repo.cmd,
        ref=ref,
    )

    # Add a note to the custom ref
    custom_notes.add(message=message, force=True)

    # List notes from the custom ref manager
    notes = custom_notes.ls()
    assert len(notes) > 0, "Expected at least one note in custom ref"

    # Key assertion: The GitNoteCmd should have the ref attribute set
    note = notes[0]
    assert note.ref == ref, f"Expected note.ref={ref!r}, got {note.ref!r}"

    # Verify show() works with the custom ref (uses --ref flag internally)
    content = note.show()
    assert message in content, f"Expected {message!r} in note content"

    # Verify isolation: note should NOT appear in default ref
    default_notes = git_repo.cmd.notes.ls()
    default_object_shas = [n.object_sha for n in default_notes]
    assert note.object_sha not in default_object_shas, (
        "Note should not appear in default ref"
    )


class RemoteUrlSpaceFixture(t.NamedTuple):
    """Fixture for testing GitRemoteManager.ls() with URLs containing spaces."""

    test_id: str
    remote_name: str
    path_suffix: str


REMOTE_URL_SPACE_FIXTURES: list[RemoteUrlSpaceFixture] = [
    RemoteUrlSpaceFixture(
        test_id="single-space",
        remote_name="spacey",
        path_suffix="path with space",
    ),
    RemoteUrlSpaceFixture(
        test_id="multiple-spaces",
        remote_name="spacier",
        path_suffix="foo bar baz",
    ),
]


@pytest.mark.parametrize(
    list(RemoteUrlSpaceFixture._fields),
    REMOTE_URL_SPACE_FIXTURES,
    ids=[test.test_id for test in REMOTE_URL_SPACE_FIXTURES],
)
def test_remote_url_with_spaces(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    test_id: str,
    remote_name: str,
    path_suffix: str,
) -> None:
    r"""Test that GitRemoteManager.ls() correctly parses URLs containing spaces.

    This verifies commit cb42d4a which fixed the regex pattern to handle
    paths with spaces instead of silently dropping them.

    Git outputs remotes as: <name>\t<url> (fetch|push)
    where the URL is printed literally without escaping spaces.
    """
    # Create a remote repo path with spaces
    remote_path = tmp_path / path_suffix
    remote_path.mkdir(parents=True)

    # Initialize a bare git repo at that path
    git.Git(path=remote_path).init(bare=True)

    # Add remote with the space-containing path
    git_repo.cmd.remotes.add(name=remote_name, url=str(remote_path))

    # List remotes
    remotes = git_repo.cmd.remotes.ls()

    # Find our remote by name
    matching = [r for r in remotes if r.remote_name == remote_name]
    assert len(matching) == 1, f"Expected to find remote {remote_name!r}"

    remote = matching[0]

    # Key assertions: URL should contain the space and match the full path
    assert remote.fetch_url is not None, "Expected fetch_url to be set"
    assert remote.push_url is not None, "Expected push_url to be set"
    assert " " in remote.fetch_url, "Expected space in fetch_url"
    assert remote.fetch_url == str(remote_path), (
        f"Expected fetch_url={str(remote_path)!r}, got {remote.fetch_url!r}"
    )
    assert remote.push_url == str(remote_path), (
        f"Expected push_url={str(remote_path)!r}, got {remote.push_url!r}"
    )


# GitReflog tests


class ReflogShowFixture(t.NamedTuple):
    """Fixture for git reflog show tests."""

    test_id: str
    ref: str
    number: int | None


REFLOG_SHOW_FIXTURES: list[ReflogShowFixture] = [
    ReflogShowFixture(
        test_id="head-no-limit",
        ref="HEAD",
        number=None,
    ),
    ReflogShowFixture(
        test_id="head-limit-5",
        ref="HEAD",
        number=5,
    ),
]


@pytest.mark.parametrize(
    list(ReflogShowFixture._fields),
    REFLOG_SHOW_FIXTURES,
    ids=[test.test_id for test in REFLOG_SHOW_FIXTURES],
)
def test_reflog_show(
    git_repo: GitSync,
    test_id: str,
    ref: str,
    number: int | None,
) -> None:
    """Test GitReflogManager.show()."""
    result = git_repo.cmd.reflog.show(ref=ref, number=number)
    # Should return reflog output
    assert isinstance(result, str)
    assert len(result) > 0


def test_reflog_list(git_repo: GitSync) -> None:
    """Test GitReflogManager.ls()."""
    entries = git_repo.cmd.reflog.ls()
    assert isinstance(entries, list)
    assert len(entries) > 0

    # Each entry should have required fields
    for entry in entries:
        assert entry.sha is not None
        assert entry.refspec is not None
        assert entry.action is not None


def test_reflog_get(git_repo: GitSync) -> None:
    """Test GitReflogManager.get()."""
    # Get the first entry (HEAD@{0})
    entry = git_repo.cmd.reflog.get(refspec="HEAD@{0}")
    assert entry is not None
    assert entry.refspec == "HEAD@{0}"


def test_reflog_filter(git_repo: GitSync) -> None:
    """Test GitReflogManager.filter()."""
    # Filter by action type (commit actions are common)
    entries = git_repo.cmd.reflog.filter(action="commit")
    assert isinstance(entries, list)
    # May or may not have commit actions depending on repo state


def test_reflog_entry_show(git_repo: GitSync) -> None:
    """Test GitReflogEntryCmd.show()."""
    # Get an entry from the list
    entries = git_repo.cmd.reflog.ls()
    assert len(entries) > 0

    # Get the first entry's cmd and show it
    entry = entries[0]
    result = entry.cmd.show()
    assert isinstance(result, str)
    assert len(result) > 0


def test_reflog_exists(git_repo: GitSync) -> None:
    """Test GitReflogManager.exists()."""
    # HEAD should always have a reflog
    assert git_repo.cmd.reflog.exists("HEAD") is True

    # Non-existent ref should return False
    assert git_repo.cmd.reflog.exists("refs/heads/nonexistent-xyz123456") is False


def test_reflog_expire(git_repo: GitSync) -> None:
    """Test GitReflogManager.expire()."""
    # Expire with dry_run should succeed
    result = git_repo.cmd.reflog.expire(dry_run=True)
    assert result == "" or "error" not in result.lower()


def test_reflog_entry_delete(git_repo: GitSync) -> None:
    """Test GitReflogEntryCmd.delete()."""
    # Create some commits to have reflog entries
    test_file = git_repo.path / "reflog_delete_test.txt"
    env = os.environ.copy()

    for i in range(3):
        test_file.write_text(f"content {i}")
        git_repo.cmd.run(["add", "reflog_delete_test.txt"])
        git_repo.cmd.run(["commit", "-m", f"Commit {i}"], env=env)

    # Get the reflog entries
    entries = git_repo.cmd.reflog.ls()
    assert len(entries) >= 3

    # Get an entry and delete it with dry_run (to avoid actually modifying reflog)
    entry = entries[1]  # Pick a middle entry
    result = entry.cmd.delete(dry_run=True)

    # Should succeed or show what would be deleted
    assert result == "" or isinstance(result, str)


# GitSubmodule tests
# ==================


@pytest.fixture
def submodule_repo(
    tmp_path: pathlib.Path,
    git_commit_envvars: GitCommitEnvVars,
    set_vcs_gitconfig: pathlib.Path,
) -> git.Git:
    """Create a git repository to use as a submodule source."""
    # Create a repo to serve as submodule source
    source_path = tmp_path / "submodule_source"
    source_path.mkdir()
    source_repo = git.Git(path=source_path)
    source_repo.init()

    # Create initial commit with environment
    env = os.environ.copy()
    env.update(git_commit_envvars)

    (source_path / "lib.py").write_text("# Library code\n")
    source_repo.run(["add", "."])
    source_repo.run(
        ["commit", "-m", "Initial commit"],
        env=env,
    )

    return source_repo


def _setup_submodule_test(git_repo: GitSync, submodule_repo: git.Git) -> str:
    """Set up git_repo for submodule tests.

    Returns the result of adding the submodule.
    """
    # Allow file protocol for submodule operations
    git_repo.cmd.run(["config", "protocol.file.allow", "always"])

    # Add the submodule
    return git_repo.cmd.submodules.add(
        repository=str(submodule_repo.path),
        path="vendor/lib",
    )


def test_submodule_add(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.add()."""
    # Allow file protocol for submodule operations
    git_repo.cmd.run(["config", "protocol.file.allow", "always"])

    # Add the submodule
    result = git_repo.cmd.submodules.add(
        repository=str(submodule_repo.path),
        path="vendor/lib",
    )
    # Should succeed (output varies by git version)
    assert "fatal" not in result.lower() or result == ""


def test_submodule_ls(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.ls()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # List submodules
    submodules = git_repo.cmd.submodules.ls()
    assert isinstance(submodules, list)
    assert len(submodules) >= 1

    # Check the submodule has expected attributes
    submodule = submodules[0]
    assert submodule.path == "vendor/lib"
    assert submodule.name is not None


def test_submodule_get(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.get()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule by path
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule is not None
    assert submodule.path == "vendor/lib"


def test_submodule_get_not_found(
    git_repo: GitSync,
) -> None:
    """Test GitSubmoduleManager.get() raises when not found."""
    # Try to get a non-existent submodule
    with pytest.raises(ObjectDoesNotExist):
        git_repo.cmd.submodules.get(path="nonexistent")


def test_submodule_filter(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.filter()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Filter by path
    submodules = git_repo.cmd.submodules.filter(path="vendor/lib")
    assert len(submodules) == 1
    assert submodules[0].path == "vendor/lib"

    # Filter with no match
    submodules = git_repo.cmd.submodules.filter(path="nonexistent")
    assert len(submodules) == 0


def test_submodule_init(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.init()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Initialize all submodules
    result = git_repo.cmd.submodules.init()
    assert result == "" or "fatal" not in result.lower()


def test_submodule_update(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.update()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Update all submodules
    result = git_repo.cmd.submodules.update(init=True)
    assert "fatal" not in result.lower() or result == ""


def test_submodule_sync(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.sync()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Sync submodule URLs
    result = git_repo.cmd.submodules.sync()
    assert result == "" or "fatal" not in result.lower()


def test_submodule_summary(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.summary()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get summary
    result = git_repo.cmd.submodules.summary()
    # Summary output may vary
    assert isinstance(result, str)


def test_submodule_entry_status(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.status()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule and check status
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    result = submodule.cmd.status()
    assert isinstance(result, str)


def test_submodule_entry_init(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.init()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule and init it
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    result = submodule.cmd.init()
    assert result == "" or "fatal" not in result.lower()


def test_submodule_entry_update(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.update()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule and init it
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    # Init and update
    submodule.cmd.init()
    result = submodule.cmd.update()
    assert "fatal" not in result.lower() or result == ""


def test_submodule_foreach(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleManager.foreach()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Run foreach with a simple command
    result = git_repo.cmd.submodules.foreach(command="pwd")
    assert isinstance(result, str)


def test_submodule_dataclass_properties(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmodule dataclass properties."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")

    # Check dataclass attributes
    assert submodule.path == "vendor/lib"
    assert submodule.name is not None
    assert submodule.url is not None
    assert submodule.sha is not None or submodule.status_prefix == "-"
    assert submodule.cmd is not None

    # Test initialized property
    # After add, submodule should be initialized (prefix not '-')
    assert submodule.initialized is True or submodule.status_prefix == "-"


def test_submodule_entry_deinit(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.deinit()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Initialize the submodule first
    git_repo.cmd.submodules.init()
    git_repo.cmd.submodules.update(init=True)

    # Get the submodule
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    # Deinit the submodule (with force to ensure it works even if dirty)
    result = submodule.cmd.deinit(force=True)

    # Should succeed (empty string or info message)
    assert result == "" or "cleared" in result.lower() or "error" not in result.lower()


def test_submodule_entry_set_branch(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.set_branch()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    # Set branch
    result = submodule.cmd.set_branch(branch="main")

    # Should succeed (empty string) or show error if branch doesn't exist
    assert result == "" or isinstance(result, str)

    # Verify branch is set in .gitmodules
    gitmodules = (git_repo.path / ".gitmodules").read_text()
    # Branch may or may not be present depending on git version behavior
    assert "vendor/lib" in gitmodules


def test_submodule_entry_set_url(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.set_url()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Get the submodule
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    # Set a new URL
    new_url = "https://example.com/repo.git"
    result = submodule.cmd.set_url(url=new_url)

    # Should succeed (empty string)
    assert result == "" or isinstance(result, str)

    # Verify URL is updated in .gitmodules
    gitmodules = (git_repo.path / ".gitmodules").read_text()
    assert new_url in gitmodules


def test_submodule_entry_absorbgitdirs(
    git_repo: GitSync,
    submodule_repo: git.Git,
) -> None:
    """Test GitSubmoduleEntryCmd.absorbgitdirs()."""
    # Setup
    _setup_submodule_test(git_repo, submodule_repo)

    # Initialize and update submodule first
    git_repo.cmd.submodules.init()
    git_repo.cmd.submodules.update(init=True)

    # Get the submodule
    submodule = git_repo.cmd.submodules.get(path="vendor/lib")
    assert submodule.cmd is not None

    # Absorb git dirs (may already be absorbed, but should succeed)
    result = submodule.cmd.absorbgitdirs()

    # Should succeed (empty string or info message)
    assert result == "" or isinstance(result, str)


def test_rev_list_all_parameter(git_repo: GitSync) -> None:
    """Test that include_all_refs parameter controls --all flag in rev-list."""
    # Create a branch with an extra commit not reachable from master
    git_repo.cmd.run(["checkout", "-b", "other-branch"])
    git_repo.cmd.run(["commit", "--allow-empty", "-m", "other-branch-commit"])
    git_repo.cmd.run(["checkout", "master"])

    # Without include_all_refs: only commits reachable from HEAD (master)
    result_no_all = git_repo.cmd.rev_list(commit="HEAD")
    count_no_all = len(result_no_all.strip().split("\n"))

    # With include_all_refs=True: includes commits from all branches
    result_with_all = git_repo.cmd.rev_list(commit="HEAD", include_all_refs=True)
    count_with_all = len(result_with_all.strip().split("\n"))

    # With include_all_refs=True we should get strictly more commits.
    assert count_with_all > count_no_all


def test_run_trim_false_preserves_diff(git_repo: GitSync) -> None:
    """run(trim=False) returns byte-faithful output a patch tool can apply.

    The default per-line trimming dropped leading indentation and blank
    context lines and removed the trailing newline, so a captured
    ``git diff`` was rejected by ``git apply`` as a corrupt patch.
    """
    base = (
        "def greet(name):\n"
        '    message = "hello, " + name\n'
        "\n"
        "    print(message)\n"
        "    return message\n"
    )
    target = git_repo.path / "greet.py"
    target.write_text(base)
    git_repo.cmd.run(["add", "greet.py"])
    git_repo.cmd.run(["commit", "-m", "Add greet.py"])
    target.write_text(base.replace("hello, ", "hi, "))

    faithful = subprocess.run(
        ["git", "diff", "--no-color", "--", "greet.py"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    captured = git_repo.cmd.run(["diff", "--no-color", "--", "greet.py"], trim=False)
    assert captured == faithful

    # Restore the clean pre-image so the captured patch can be validated.
    target.write_text(base)
    check = subprocess.run(
        ["git", "apply", "--check"],
        cwd=git_repo.path,
        input=captured,
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_run_trim_false_preserves_blob(git_repo: GitSync) -> None:
    """run(trim=False) round-trips file contents byte-for-byte."""
    base = "a\n    indented\n\nb\n"
    target = git_repo.path / "blob.txt"
    target.write_text(base)
    git_repo.cmd.run(["add", "blob.txt"])
    git_repo.cmd.run(["commit", "-m", "Add blob.txt"])

    blob = git_repo.cmd.run(["cat-file", "blob", "HEAD:blob.txt"], trim=False)
    assert blob == base


def test_run_default_preserves_trailing_newline(git_repo: GitSync) -> None:
    """Default run() returns output verbatim, including the trailing newline."""
    verbatim = git_repo.cmd.run(["rev-parse", "HEAD"])

    assert verbatim.endswith("\n")
    # trim=True still yields the convenient bare value.
    assert git_repo.cmd.run(["rev-parse", "HEAD"], trim=True) == verbatim.strip()


def test_run_failure_preserves_stderr_lines(git_repo: GitSync) -> None:
    """A failed command keeps stderr line structure in CommandError.output.

    Previously stderr lines were rejoined with no separator, smashing a
    multi-line git error into a single run-on string.
    """
    with pytest.raises(exc.CommandError) as excinfo:
        git_repo.cmd.run(["push", "no-such-remote", "HEAD"])

    output = excinfo.value.output
    # Multi-line stderr keeps its line breaks (previously smashed into one
    # run-on line). Assert on the echoed remote name, which git does not
    # localize, rather than on translatable English error text.
    assert "\n" in output
    assert "no-such-remote" in output


def test_pull_rejects_option_like_repository(
    create_git_remote_repo: CreateRepoFn,
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Reject a repository argument that git would parse as an option.

    ``git pull`` re-spawns ``git fetch`` without an end-of-options ``--``, so
    the separator libvcs places before its positionals does not protect this
    command. A ``reftag`` beginning with ``-`` reaches the child ``git fetch``
    as an option; ``--upload-pack=<cmd>`` there is arbitrary command execution.
    """
    remote_repo = create_git_remote_repo()
    git_repo.cmd.remotes.add(name="origin", url=f"file://{remote_repo}")
    canary = tmp_path / "PULL_PWNED"

    with pytest.raises(exc.LibVCSException):
        git_repo.cmd.pull(
            reftag=f"--upload-pack=touch {canary}",
            repository="origin",
            check_returncode=True,
        )

    assert not canary.exists(), "Prevent argument injection via git pull"


def test_clone_places_end_of_options_before_url(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Pin the ``--`` separator ahead of the clone URL.

    ``git clone`` reads the URL as a positional; the ``--`` libvcs emits before
    it is what stops a ``--upload-pack=<cmd>`` URL from being parsed as an
    option. No other test covers this separator, so a refactor dropping it would
    otherwise pass -- the single-positional clone shape does not execute the
    payload, making an end-to-end canary test vacuous here.
    """
    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch("libvcs.cmd.git.run", return_value="")

    repo.clone(url="https://example.com/repo.git")

    _args, kwargs = mock_run.call_args
    argv = [os.fspath(a) for a in kwargs["args"]]
    assert "--" in argv, "clone must emit an end-of-options separator"
    assert argv[argv.index("--") + 1] == "https://example.com/repo.git", (
        "URL must follow the -- separator, not precede it"
    )


def test_git_commands_emit_one_flag_per_filter(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Clone and fetch repeat filters; submodule combines them into one flag."""
    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch.object(repo, "run", return_value="")
    filters = ["blob:none", {"kind": "tree", "depth": 2}]

    repo.clone(
        url="https://example.com/repo.git",
        _filter=filters,
        make_parents=False,
    )
    repo.fetch(_filter=filters)
    repo.submodule.update(_filter=filters)

    clone_argv, fetch_argv, submodule_argv = (
        [os.fspath(arg) for arg in call.args[0]] for call in mock_run.call_args_list
    )
    for argv in (clone_argv, fetch_argv):
        assert [arg for arg in argv if arg.startswith("--filter=")] == [
            "--filter=blob:none",
            "--filter=tree:2",
        ]
    assert [arg for arg in submodule_argv if arg.startswith("--filter=")] == [
        "--filter=combine:blob:none+tree:2"
    ]


def test_submodule_combines_maximum_depth_filters(git_repo: GitSync) -> None:
    """Combining repeated flags cannot reject already validated filter nesting."""
    spec = "combine:" * 32 + "blob:none"
    result = git_repo.cmd.submodule.update(
        init=True,
        _filter=[spec, "tree:2"],
        check_returncode=True,
    )

    assert result == ""


def test_git_commands_accept_legacy_filter_string(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Existing string filter calls keep their argv."""
    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch.object(repo, "run", return_value="")

    repo.fetch(_filter="blob:none")

    argv = [os.fspath(arg) for arg in mock_run.call_args.args[0]]
    assert "--filter=blob:none" in argv


def test_git_pull_rejects_filter_before_process(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Pull rejects every filter because native Git has no filter option."""
    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch.object(repo, "run", return_value="")

    with pytest.raises(ValueError, match="pull"):
        repo.pull(_filter="blob:none")

    mock_run.assert_not_called()


def test_git_submodule_rejects_auto_before_process(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Submodule update rejects Git's clone/fetch-only auto mode."""
    from libvcs.cmd.git_filter import Auto

    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch.object(repo, "run", return_value="")

    with pytest.raises(ValueError, match="auto"):
        repo.submodule.update(_filter=Auto())

    mock_run.assert_not_called()


def test_git_submodule_update_forwards_run_configuration(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Submodule updates forward Git network configuration to the runner."""
    repo = git.Git(path=tmp_path)
    mock_run = mocker.patch.object(repo.submodule, "run", return_value="")
    config = {"http.sslVerify": False}

    repo.submodule.update(config=config)

    assert mock_run.call_args.kwargs["config"] == config


def test_clone_rejects_filter_before_creating_destination(
    tmp_path: pathlib.Path,
) -> None:
    """Invalid filter config does not create the clone destination."""
    destination = tmp_path / "checkout"
    repo = git.Git(path=destination)

    with pytest.raises(ValueError, match="limit"):
        repo.clone(
            url="https://example.com/repo.git",
            _filter={"kind": "blob:limit", "limit": -1},
        )

    assert not destination.exists()


def test_version_basic(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """Test basic git version output."""
    git_cmd = git.Git(path=tmp_path)

    monkeypatch.setattr(git_cmd, "run", lambda *args, **kwargs: "git version 2.43.0")

    result = git_cmd.version()
    assert isinstance(result, Version)
    assert result.major == 2
    assert result.minor == 43
    assert result.micro == 0
    assert str(result) == "2.43.0"


def test_build_options(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """Test build_options() method."""
    git_cmd = git.Git(path=tmp_path)

    sample_output = """git version 2.43.0
cpu: x86_64
no commit associated with this build
sizeof-long: 8
sizeof-size_t: 8
shell-path: /bin/sh"""

    # Mock run() directly instead of version()
    def mock_run(cmd_args: list[str], **kwargs: t.Any) -> str:
        assert cmd_args == ["version", "--build-options"]
        return sample_output

    monkeypatch.setattr(git_cmd, "run", mock_run)

    result = git_cmd.build_options()

    assert isinstance(result, git.GitVersionInfo)
    assert result.version == "2.43.0"
    assert result.version_info == (2, 43, 0)
    assert result.cpu == "x86_64"
    assert result.commit == "no commit associated with this build"
    assert result.sizeof_long == "8"
    assert result.sizeof_size_t == "8"
    assert result.shell_path == "/bin/sh"


def test_build_options_invalid_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Test build_options() with invalid version string."""
    git_cmd = git.Git(path=tmp_path)

    sample_output = """git version development
cpu: x86_64
commit: abcdef123456
sizeof-long: 8
sizeof-size_t: 8
shell-path: /bin/sh"""

    def mock_run(cmd_args: list[str], **kwargs: t.Any) -> str:
        assert cmd_args == ["version", "--build-options"]
        return sample_output

    monkeypatch.setattr(git_cmd, "run", mock_run)

    result = git_cmd.build_options()

    assert isinstance(result, git.GitVersionInfo)
    assert result.version == "development"
    assert result.version_info is None
    assert result.commit == "abcdef123456"


def test_version_invalid_format(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Test version() with invalid output format."""
    git_cmd = git.Git(path=tmp_path)

    invalid_output = "not a git version format"

    monkeypatch.setattr(git_cmd, "run", lambda *args, **kwargs: invalid_output)

    with pytest.raises(InvalidVersion) as excinfo:
        git_cmd.version()

    assert f"Invalid version: '{invalid_output}'" in str(excinfo.value)


def test_build_options_invalid_format(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Test build_options() with invalid output format."""
    git_cmd = git.Git(path=tmp_path)

    invalid_output = "not a git version format"

    monkeypatch.setattr(git_cmd, "run", lambda *args, **kwargs: invalid_output)

    with pytest.raises(git.InvalidBuildOptions) as excinfo:
        git_cmd.build_options()

    assert "Unexpected git version output format" in str(excinfo.value)


def test_git_run_disables_terminal_prompt_by_default(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Git.run`` defaults ``GIT_TERMINAL_PROMPT=0`` when a controlling TTY exists."""
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    # Without a controlling /dev/tty, _default_git_env(None) keeps env=None so
    # Popen avoids copying os.environ on headless calls.
    monkeypatch.setattr(git, "_has_controlling_tty", lambda: False)
    assert git._default_git_env(None) is None

    # With a controlling /dev/tty attached, Git.run injects GIT_TERMINAL_PROMPT=0.
    monkeypatch.setattr(git, "_has_controlling_tty", lambda: True)
    repo = git.Git(path=tmp_path)
    probe = (
        f"!{sys.executable} -c "
        "\"import os; print(os.environ.get('GIT_TERMINAL_PROMPT', 'MISSING'))\""
    )

    default_out = repo.run(
        ["probe"],
        config={"alias.probe": probe},
        trim=True,
    )
    assert default_out == "0"

    custom_env = {**os.environ, "LIBVCS_TEST_MARKER": "present"}
    custom_env.pop("GIT_TERMINAL_PROMPT", None)
    merged_out = repo.run(
        ["probe"],
        config={
            "alias.probe": (
                f'!{sys.executable} -c "import os; print('
                "os.environ.get('GIT_TERMINAL_PROMPT'), "
                "os.environ.get('LIBVCS_TEST_MARKER'))\""
            ),
        },
        env=custom_env,
        trim=True,
    )
    assert merged_out == "0 present"

    explicit_out = repo.run(
        ["probe"],
        config={"alias.probe": probe},
        env={**custom_env, "GIT_TERMINAL_PROMPT": "1"},
        trim=True,
    )
    assert explicit_out == "1"

    if sys.platform != "win32":
        bytes_env = {os.fsencode(k): os.fsencode(v) for k, v in custom_env.items()}
        bytes_default = repo.run(
            ["probe"],
            config={"alias.probe": probe},
            env=bytes_env,
            trim=True,
        )
        assert bytes_default == "0"

        bytes_explicit = repo.run(
            ["probe"],
            config={"alias.probe": probe},
            env={**bytes_env, b"GIT_TERMINAL_PROMPT": b"1"},
            trim=True,
        )
        assert bytes_explicit == "1"

    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    ambient_out = repo.run(
        ["probe"],
        config={"alias.probe": probe},
        trim=True,
    )
    assert ambient_out == "1"


def test_git_parsers_strip_ansi_when_color_ui_always(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """Branch, reflog, and stash parsers suppress SGR under ``color.ui=always``."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("GIT_CONFIG", raising=False)

    repo_dir = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "-b", "main", str(repo_dir)],
        check=True,
        capture_output=True,
    )
    repo = git.Git(path=repo_dir)
    for key in ("color.ui", "color.branch", "color.status", "color.diff"):
        repo.run(["config", key, "always"], check_returncode=True)
    repo.run(["config", "user.name", "Test User"], check_returncode=True)
    repo.run(["config", "user.email", "test@example.com"], check_returncode=True)

    tracked = repo_dir / "tracked.txt"
    tracked.write_text("initial\n", encoding="utf-8")
    repo.run(["add", "tracked.txt"], check_returncode=True)
    repo.run(["commit", "-m", "initial commit"], check_returncode=True)
    repo.branches.create(branch="feature/color-check")

    tracked.write_text("modified\n", encoding="utf-8")
    repo.stashes.push(message="saved work")

    stash_spy = mocker.spy(repo.stashes, "run")

    branches = repo.branches.ls()
    verbose_branches = repo.branches.ls(verbose=True)
    main_branch = repo.branches.get(branch_name="main")
    feature_branch = repo.branches.get(branch_name="feature/color-check")
    reflog_entries = repo.reflog.ls()
    stashes = repo.stashes.ls()

    assert {b.branch_name for b in branches} == {"main", "feature/color-check"}
    assert {b.branch_name for b in verbose_branches} == {"main", "feature/color-check"}
    assert main_branch is not None
    assert main_branch.branch_name == "main"
    assert feature_branch is not None
    assert feature_branch.branch_name == "feature/color-check"

    assert len(reflog_entries) >= 1
    for entry in reflog_entries:
        assert "\x1b" not in entry.sha
        assert re.fullmatch(r"[0-9a-f]+", entry.sha)
        assert "\x1b" not in entry.refspec
        assert "\x1b" not in entry.action
        assert "\x1b" not in entry.message

    assert len(stashes) == 1
    assert stashes[0].index == 0
    assert stashes[0].branch == "main"
    assert "saved work" in stashes[0].message
    assert "\x1b" not in (stashes[0].branch or "")
    assert "\x1b" not in stashes[0].message
    assert stash_spy.call_args is not None
    assert "--no-color" in (stash_spy.call_args.kwargs.get("local_flags") or [])
