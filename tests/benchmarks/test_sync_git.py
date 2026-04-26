"""Benchmark suite for git sync operations via pytest-codspeed."""

from __future__ import annotations

import shutil
import typing as t

import pytest

from libvcs.pytest_plugin import CreateRepoFn
from libvcs.sync.git import GitSync

if t.TYPE_CHECKING:
    import pathlib

    from pytest_codspeed.plugin import BenchmarkFixture


@pytest.mark.benchmark
def test_git_obtain_initial_commit_repo(
    create_git_remote_repo: CreateRepoFn,
    tmp_path: pathlib.Path,
    benchmark: BenchmarkFixture,
) -> None:
    """Benchmark `GitSync.obtain` against a remote with one initial commit."""
    remote = create_git_remote_repo()
    checkout = tmp_path / "checkout"
    repo = GitSync(url=f"file://{remote}", path=checkout)

    def clear_checkout() -> None:
        shutil.rmtree(checkout, ignore_errors=True)

    benchmark.pedantic(repo.obtain, setup=clear_checkout, rounds=5, warmup_rounds=1)

    assert repo.get_revision() == "initial"
