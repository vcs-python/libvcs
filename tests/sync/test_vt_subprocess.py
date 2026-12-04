"""POSIX PTY and VT500 terminal tests for Git subprocess and progress handling."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import http.server
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import typing as t

import pytest

if t.TYPE_CHECKING:
    import datetime

    from libvt.contrib.pytest import PtyFactory, TerminalFactory
    from libvt.frame import Frame
    from libvt.terminal import Terminal
    from syrupy.assertion import SnapshotAssertion

_HAS_VT_SYRUPY = (
    importlib.util.find_spec("libvt") is not None
    and importlib.util.find_spec("syrupy") is not None
)

pytestmark = [
    pytest.mark.skipif(
        not _HAS_VT_SYRUPY,
        reason="requires libvt[pytest,syrupy] on Python >= 3.12",
    ),
    pytest.mark.skipif(
        shutil.which("git") is None,
        reason="git is not available",
    ),
]


class _BasicAuth401Handler(http.server.BaseHTTPRequestHandler):
    """HTTP handler returning ``401 Unauthorized`` with ``Basic`` challenge."""

    def _send_unauthorized(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        """Challenge ``GET`` smart-HTTP discovery requests."""
        self._send_unauthorized()

    def do_POST(self) -> None:
        """Challenge ``POST`` upload-pack requests."""
        self._send_unauthorized()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silence per-request stderr noise during tests."""


@contextlib.contextmanager
def _unauthorized_git_http_server() -> collections.abc.Generator[str, None, None]:
    """Run a loopback HTTP server challenging every request with ``401``."""
    held: list[http.server.ThreadingHTTPServer] = []
    server: http.server.ThreadingHTTPServer | None = None
    try:
        for _ in range(16):
            candidate = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), _BasicAuth401Handler
            )
            if candidate.server_address[1] >= 10_000:
                server = candidate
                break
            held.append(candidate)
        if server is None:
            server = held.pop()
    finally:
        for unused in held:
            unused.server_close()
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    host, port = server.server_address[:2]
    host_str = host.decode("ascii") if isinstance(host, bytes) else host
    try:
        yield f"http://{host_str}:{port}/repo.git"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _isolated_git_pty_env(home_dir: pathlib.Path) -> dict[str, str]:
    """Build a child environment stripped of ambient credential helpers."""
    stripped = {
        "GIT_ASKPASS",
        "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_TERMINAL_PROMPT",
        "GCM_INTERACTIVE",
        "SSH_ASKPASS",
    }
    env = {k: v for k, v in os.environ.items() if k not in stripped}
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["TERM"] = "xterm-256color"
    return env


def test_git_tty_401_fails_fast_without_credential_prompt(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
) -> None:
    """Controlling ``/dev/tty`` does not hang on 401 HTTPS remotes."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    child_env = _isolated_git_pty_env(home_dir)

    existing = tmp_path / "existing"
    subprocess.run(
        ["git", "init", "-b", "main", str(existing)],
        env=child_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(existing),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        env=child_env,
        check=True,
        capture_output=True,
    )

    clone_dest = tmp_path / "clone-dest"
    child_script = textwrap.dedent(
        """\
        import sys
        from libvcs import exc
        from libvcs.cmd.git import Git
        from libvcs.sync.git import GitSync

        auth_url, clone_dest, existing = sys.argv[1], sys.argv[2], sys.argv[3]

        try:
            GitSync(url=auth_url, path=clone_dest).obtain()
        except exc.CommandError:
            pass
        else:
            raise SystemExit("obtain() unexpectedly succeeded")

        git = Git(path=existing)
        git.remotes.add(name="origin", url=auth_url)
        try:
            git.fetch(check_returncode=True)
        except exc.CommandError:
            pass
        else:
            raise SystemExit("fetch() unexpectedly succeeded")

        result = GitSync(url=auth_url, path=existing).update_repo()
        if result.ok or not any(err.step == "fetch" for err in result.errors):
            raise SystemExit(f"unexpected update_repo result: {result!r}")

        print("NO_TTY_PROMPT_OK", flush=True)
        """
    )

    with _unauthorized_git_http_server() as auth_url:

        async def _exercise() -> tuple[str, int, bool]:
            async with vt_pty(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    child_script,
                    auth_url,
                    str(clone_dest),
                    str(existing),
                ],
                rows=12,
                cols=80,
                env=child_env,
                tty_mode="cooked",
            ) as pty:
                snap = await pty.wait_for(lambda _s: pty.eof, timeout=3.0)
                rc = await asyncio.wait_for(pty.process.wait(), timeout=1.0)
                return snap.text, rc, pty.eof

        screen_text, returncode, reached_eof = asyncio.run(_exercise())

    assert reached_eof is True
    assert returncode == 0, screen_text
    assert "Username for" not in screen_text
    assert "NO_TTY_PROMPT_OK" in screen_text


def test_git_run_caller_terminal_prompt_override_reaches_pty(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
) -> None:
    """Explicit ``GIT_TERMINAL_PROMPT=1`` in ``Git.run(env=...)`` is preserved."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    child_env = _isolated_git_pty_env(home_dir)

    repo_dir = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "-b", "main", str(repo_dir)],
        env=child_env,
        check=True,
        capture_output=True,
    )

    child_script = textwrap.dedent(
        """\
        import os, sys
        from libvcs.cmd.git import Git

        auth_url, repo_dir = sys.argv[1], sys.argv[2]
        Git(path=repo_dir).run(
            ["ls-remote", auth_url],
            env={**os.environ, "GIT_TERMINAL_PROMPT": "1"},
        )
        """
    )

    with _unauthorized_git_http_server() as auth_url:

        async def _exercise() -> str:
            async with vt_pty(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    child_script,
                    auth_url,
                    str(repo_dir),
                ],
                rows=12,
                cols=80,
                env=child_env,
                tty_mode="cooked",
            ) as pty:
                snap = await pty.wait_for("Username for", timeout=3.0)
                return snap.text

        screen_text = asyncio.run(_exercise())

    assert "Username for" in screen_text


def test_run_utf8_boundary_progress_overwrites_in_vt_terminal(
    vt_factory: TerminalFactory,
) -> None:
    r"""128-byte UTF-8 split ``\r`` progress overwrites cleanly in ``libvt``."""
    from libvt import Config, Terminal

    from libvcs._internal.run import run

    frame_1 = b"step 1: " + b"a" * 68 + b"\r"
    frame_2_prefix = b"step 2: " + b"b" * 42
    assert len(frame_1) + len(frame_2_prefix) == 127
    frame_2 = frame_2_prefix + "…日本 progress 50%\r".encode()
    frame_3 = ("…日本 progress 100%" + " " * 57 + "\r\n").encode()
    payload = frame_1 + frame_2 + frame_3

    chunks: list[str] = []
    run(
        [sys.executable, "-c", f"import os; os.write(2, {payload!r})"],
        callback=lambda output, timestamp: chunks.append(output),
    )

    joined = "".join(chunks)
    assert "…日本 progress 50%\r" in joined
    assert "\\xe2" not in joined
    assert "\ufffd" not in joined

    term_lnm = Terminal(rows=6, cols=80, config=Config(newline_mode=True))
    term_sm20 = vt_factory(rows=6, cols=80)
    term_sm20.feed(b"\x1b[20h")
    for chunk in chunks:
        encoded = chunk.encode("utf-8")
        term_lnm.feed(encoded)
        term_sm20.feed(encoded)

    lnm_lines = term_lnm.frame.lines
    assert lnm_lines[0].rstrip() == "…日本 progress 100%"
    assert all(line == "" for line in lnm_lines[1:])
    assert term_sm20.frame.lines == lnm_lines


def test_git_clone_color_ui_always_progress_renders_in_vt_terminal(
    tmp_path: pathlib.Path,
    vt_terminal: Terminal,
) -> None:
    """Real ``git -c color.ui=always clone --progress`` renders cleanly in ``libvt``."""
    from libvcs.cmd.git import Git

    remote = tmp_path / "remote"
    subprocess.run(
        ["git", "init", "-b", "main", str(remote)],
        check=True,
        capture_output=True,
    )
    for idx in range(4):
        (remote / f"file_{idx}.txt").write_text(
            f"payload {idx}\n" * 40, encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(remote), "add", f"file_{idx}.txt"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(remote),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                f"commit {idx}",
            ],
            check=True,
            capture_output=True,
        )

    clone_root = tmp_path / "clones"
    clone_root.mkdir()
    prefix_bytes = len(f"Cloning into '{clone_root}/".encode())
    pad = "p" * max(1, 127 - prefix_bytes)
    dest = clone_root / f"{pad}…日本-clone"

    vt_terminal.resize(rows=12, cols=160)
    vt_terminal.feed(b"\x1b[20h")
    chunks: list[str] = []

    def _on_progress(output: str, timestamp: datetime.datetime) -> None:
        del timestamp
        chunks.append(output)
        vt_terminal.feed(output.encode("utf-8"))

    Git(path=dest, progress_callback=_on_progress).clone(
        url=remote.as_uri(),
        progress=True,
        config={"color.ui": "always"},
        log_in_real_time=True,
        check_returncode=True,
    )

    joined = "".join(chunks)
    assert "\\xe2" not in joined
    assert "\ufffd" not in joined
    vt_frame = vt_terminal.frame
    assert "…日本-clone" in vt_frame.lines[0]
    assert any("100%" in line and "done." in line for line in vt_frame.lines)


def test_git_tty_401_error_screen_snapshot(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Snapshot 401 ``GitSync.obtain()`` and ``update_repo()`` PTY error screen."""
    from libvt.testing import vt_screen

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    child_env = _isolated_git_pty_env(home_dir)

    existing = tmp_path / "existing"
    subprocess.run(
        ["git", "init", "-b", "main", str(existing)],
        env=child_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(existing),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        env=child_env,
        check=True,
        capture_output=True,
    )

    child_script = textwrap.dedent(
        """\
        import sys
        from libvcs import exc
        from libvcs.cmd.git import Git
        from libvcs.sync.git import GitSync

        auth_url, clone_dest, existing = sys.argv[1], sys.argv[2], sys.argv[3]

        try:
            GitSync(url=auth_url, path=clone_dest).obtain()
        except exc.CommandError as err:
            print(f"\\x1b[1;31m[obtain]\\x1b[0m rc={err.returncode}", flush=True)
            print((err.output or "").rstrip("\\n"), flush=True)
        else:
            raise SystemExit("obtain() unexpectedly succeeded")

        Git(path=existing).remotes.add(name="origin", url=auth_url)
        result = GitSync(url=auth_url, path=existing).update_repo()
        if result.ok or not result.errors:
            raise SystemExit(f"unexpected update_repo result: {result!r}")
        for sync_err in result.errors:
            print(
                f"\\x1b[1;33m[update:{sync_err.step}]\\x1b[0m ok={result.ok}",
                flush=True,
            )
            print(sync_err.message.rstrip("\\n"), flush=True)
        """
    )

    diagnostic = "terminal prompts disabled"
    short_parent = pathlib.Path("/tmp")
    with (
        tempfile.TemporaryDirectory(
            prefix="lv-",
            dir=short_parent if short_parent.is_dir() else None,
        ) as clone_root_str,
        _unauthorized_git_http_server() as auth_url,
    ):
        clone_root = pathlib.Path(clone_root_str).resolve()
        clone_dest = clone_root / "clone-dest"

        async def _exercise() -> tuple[Frame, int, bool]:
            async with vt_pty(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    child_script,
                    auth_url,
                    str(clone_dest),
                    str(existing),
                ],
                rows=12,
                cols=80,
                env=child_env,
                tty_mode="cooked",
            ) as pty:
                diagnostic_snapshot = await pty.wait_for(diagnostic, timeout=3.0)
                assert diagnostic not in diagnostic_snapshot.text
                snap = await pty.wait_for(lambda _s: pty.eof, timeout=3.0)
                rc = await asyncio.wait_for(pty.process.wait(), timeout=1.0)
                return snap, rc, pty.eof

        snap, returncode, reached_eof = asyncio.run(_exercise())

    scrubbers: list[tuple[str | pathlib.Path, str]] = [
        (r"127\.0\.0\.1:\d+", "127.0.0.1:<PRT>"),
        (clone_root, "<TMP>"),
    ]
    unwrapped_text = snap.unwrapped_text
    assert reached_eof is True
    assert returncode == 0, unwrapped_text
    assert snap.cursor is not None and snap.cursor.visible is True
    assert diagnostic in unwrapped_text
    assert not any(
        line.startswith("Username for ") for line in unwrapped_text.splitlines()
    )
    assert vt_screen(snap, scrubbers=scrubbers) == vt_snapshot


def test_git_clone_and_update_progress_transition_snapshot(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    r"""Snapshot ``\r`` progress overwrite and diff across clone and fetch."""
    from libvt.testing import vt_screen

    from libvcs.cmd.git import Git
    from libvcs.sync.git import GitSync

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    base_env = _isolated_git_pty_env(home_dir)
    git_env_1 = {
        **base_env,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_AUTHOR_DATE": "2025-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2025-01-01T00:00:00+00:00",
    }
    git_env_2 = {
        **git_env_1,
        "GIT_AUTHOR_DATE": "2025-01-01T00:01:00+00:00",
        "GIT_COMMITTER_DATE": "2025-01-01T00:01:00+00:00",
    }
    for key, val in git_env_2.items():
        monkeypatch.setenv(key, val)

    remote = tmp_path / "remote"
    subprocess.run(
        ["git", "init", "--object-format=sha1", "-b", "main", str(remote)],
        env=git_env_1,
        check=True,
        capture_output=True,
    )
    (remote / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(remote), "add", "README.md"], env=git_env_1, check=True
    )
    subprocess.run(
        ["git", "-C", str(remote), "commit", "-m", "initial commit"],
        env=git_env_1,
        check=True,
        capture_output=True,
    )

    dest = tmp_path / "dest"
    live_term = vt_factory(rows=12, cols=100)
    live_term.feed(b"\x1b[20h")

    def _feed_live(output: str, timestamp: datetime.datetime) -> None:
        del timestamp
        live_term.feed(output.encode("utf-8"))

    Git(path=dest, progress_callback=_feed_live).clone(
        url=remote.as_uri(),
        progress=True,
        config={"color.ui": "always"},
        env=git_env_1,
        log_in_real_time=True,
        check_returncode=True,
    )

    (remote / "README.md").write_text("hello\nworld\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(remote), "add", "README.md"], env=git_env_2, check=True
    )
    subprocess.run(
        ["git", "-C", str(remote), "commit", "-m", "second commit"],
        env=git_env_2,
        check=True,
        capture_output=True,
    )

    sync_result = GitSync(
        url=remote.as_uri(),
        path=dest,
        progress_callback=_feed_live,
    ).update_repo()
    assert sync_result.ok is True
    live_frame = live_term.frame
    assert "done." in live_frame.text
    assert "From " in live_frame.text
    assert "\x1b" not in live_frame.text

    status_sgr = Git(path=dest).run(
        ["status", "--short", "--branch"],
        config={"color.status": "always"},
        env=git_env_2,
    )
    log_sgr = Git(path=dest).run(
        ["log", "-1", "--oneline", "--decorate=short"],
        config={"color.ui": "always"},
        env=git_env_2,
    )

    term = vt_factory(rows=9, cols=80)
    term.feed(b"\x1b[20h")
    term.feed(b"Cloning into 'repo'...\n")
    term.feed(b"remote: \x1b[1;32mEnumerating objects: 4, done.\x1b[m\n")
    term.feed(b"Receiving objects:  25% (1/4)\r")
    term.feed(b"Receiving objects:  50% (2/4)\r")
    mid_progress = term.frame

    term.feed(b"Receiving objects: 100% (4/4), done.\r\n")
    term.feed(b"fetch --progress:\n")
    term.feed(b"Receiving objects:  50% (1/2)\r")
    term.feed(b"Receiving objects: 100% (2/2), done.\r\n")
    term.feed(f"{status_sgr.rstrip()}\n{log_sgr.rstrip()}\n".encode())
    done_progress = term.frame

    assert {
        "mid_progress": vt_screen(mid_progress),
        "done_progress": vt_screen(done_progress),
        "diff": vt_screen(done_progress, diff=mid_progress),
    } == vt_snapshot


def test_run_utf8_cjk_progress_and_backslashreplace_snapshot(
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    r"""Snapshot 128-byte split UTF-8 CJK ``\r`` progress and ``backslashreplace``."""
    from libvt.testing import vt_screen

    from libvcs._internal.run import run

    frame_1 = b"step 1: " + b"a" * 52 + b"\r"
    frame_2_prefix = b"\x1b[1;36msync: " + b"b" * 53
    assert len(frame_1) + len(frame_2_prefix) == 127
    frame_2 = frame_2_prefix + "…日本\x1b[0m 50%\r".encode()
    frame_3 = (
        "\x1b[1;32m✓\x1b[0m …日本 \x1b[36msynced 100%\x1b[0m" + " " * 53 + "\r\n"
    ).encode()
    diag = (
        b"\x1b[1;31merror:\x1b[0m "
        + "…日本 ".encode()
        + b"bad=\x1b[33m\xff\xfe\x1b[0m eof=\x1b[35m\xe2\x80"
    )
    payload = frame_1 + frame_2 + frame_3 + diag

    chunks: list[str] = []
    run(
        [
            sys.executable,
            "-c",
            f"import os, time; os.write(2, {payload!r}); time.sleep(0.05)",
        ],
        callback=lambda output, timestamp: chunks.append(output),
    )

    joined = "".join(chunks)
    assert "\ufffd" not in joined
    assert "\\xe2\\x80\\xa6" not in joined
    assert "bad=\x1b[33m\\xff\\xfe\x1b[0m" in joined
    assert "eof=\x1b[35m\\xe2\\x80" in joined

    term = vt_factory(rows=4, cols=80)
    term.feed(b"\x1b[20h")
    for chunk in chunks:
        term.feed(chunk.encode("utf-8"))

    assert vt_screen(term) == vt_snapshot
