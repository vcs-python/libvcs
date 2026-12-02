"""Tests for libvcs._internal.run."""

from __future__ import annotations

import logging
import os
import pathlib
import subprocess
import sys
import time
import typing as t
import unittest.mock

import pytest

from libvcs import exc
from libvcs._internal import run as run_module
from libvcs._internal.run import _normalize_command_args, run


def test_normalize_command_args_keeps_scalar_string() -> None:
    """Scalar strings should remain a single subprocess argument."""
    assert _normalize_command_args("status") == ["status"]


def test_normalize_command_args_keeps_scalar_bytes() -> None:
    """Scalar bytes should remain a single subprocess argument."""
    assert _normalize_command_args(b"status") == [b"status"]


def test_normalize_command_args_expands_sequence() -> None:
    """Sequences should be expanded element by element."""
    assert _normalize_command_args(["status", "--short"]) == ["status", "--short"]


def test_normalize_command_args_coerces_pathlike() -> None:
    """Path-like values should be converted with os.fspath semantics."""
    path = pathlib.Path("example")

    assert _normalize_command_args(path) == ["example"]
    assert _normalize_command_args([path, "status"]) == ["example", "status"]


def test_run_without_timeout_matches_legacy_behavior() -> None:
    """Leaving ``timeout=None`` preserves the pre-timeout call semantics."""
    output = run([sys.executable, "-c", "print('hello'); print('world')"])

    assert "hello" in output
    assert "world" in output


def test_run_raises_command_timeout_when_deadline_exceeded(
    fast_timeout_constants: None,
) -> None:
    """A command sleeping past ``timeout`` raises ``CommandTimeoutError`` fast."""
    started = time.monotonic()

    with pytest.raises(exc.CommandTimeoutError) as excinfo:
        run(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            timeout=0.3,
        )

    elapsed = time.monotonic() - started

    # Upper bound keeps the test honest: the deadline must actually fire, not
    # fall through to the legacy unbounded wait. With the fast-constants
    # fixture, the worst-case spread is 0.3 (deadline) + 0.05 (SIGTERM grace)
    # + 0.05 (poll) + Python startup (~0.5 s on cold CI) -> ~1 s; the budget
    # below leaves comfortable headroom for slow runners.
    assert elapsed < 2.0, f"timeout took too long: {elapsed:.2f}s"
    assert isinstance(excinfo.value, exc.CommandError)


def test_run_timeout_captures_partial_stderr_output(
    fast_timeout_constants: None,
) -> None:
    """Output produced before the timeout is preserved on ``CommandTimeoutError``."""
    script = (
        "import sys, time;"
        "sys.stderr.write('first\\n');"
        "sys.stderr.flush();"
        "time.sleep(10)"
    )

    with pytest.raises(exc.CommandTimeoutError) as excinfo:
        run(
            [sys.executable, "-c", script],
            timeout=0.5,
            log_in_real_time=True,
        )

    # The pre-timeout stderr chunk is forwarded to the callback and stashed in
    # the exception's ``output`` so callers can diagnose what the process was
    # doing before it was killed.
    assert "first" in excinfo.value.output


def test_run_timeout_reaps_child_process(
    monkeypatch: pytest.MonkeyPatch,
    fast_timeout_constants: None,
) -> None:
    """Timed-out processes are terminated; no zombies remain in the group."""
    script = "import time; time.sleep(10)"

    captured: dict[str, t.Any] = {}
    original_popen = subprocess.Popen

    def _capturing_popen(*args: t.Any, **kwargs: t.Any) -> t.Any:
        proc = original_popen(*args, **kwargs)
        captured["proc"] = proc
        return proc

    # ``monkeypatch.setattr`` auto-restores even if the test body raises and
    # is safe under ``pytest-xdist`` parallel runs, unlike a hand-rolled
    # try/finally around a global assignment.
    monkeypatch.setattr(subprocess, "Popen", _capturing_popen)

    with pytest.raises(exc.CommandTimeoutError):
        run([sys.executable, "-c", script], timeout=0.3)

    proc = captured["proc"]
    # ``returncode`` is only populated once ``wait`` succeeds, so a populated
    # value proves the timeout branch both killed and reaped the child.
    assert proc.returncode is not None


def test_run_without_timeout_completes_successfully() -> None:
    """Regression guard: quick commands return output, no TimeoutError, no hang."""
    output = run([sys.executable, "-c", "print('ok')"])
    assert "ok" in output


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_run_callback_failure_reaps_child(
    monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    """An exception from streamed output stops the child before propagating."""
    processes: list[subprocess.Popen[bytes]] = []
    original_popen = subprocess.Popen[bytes]

    def capture(*args: t.Any, **kwargs: t.Any) -> subprocess.Popen[bytes]:
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    # Capture the owned child so the assertion distinguishes cleanup from leakage.
    monkeypatch.setattr(subprocess, "Popen", capture)
    expected = error_type("callback stopped")

    def fail(output: str, timestamp: t.Any) -> None:
        raise expected

    try:
        with pytest.raises(error_type) as caught:
            run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys; print('ready', file=sys.stderr, flush=True); "
                        "sys.stdin.buffer.read()"
                    ),
                ],
                stdin=subprocess.PIPE,
                callback=fail,
                timeout=1,
            )
        assert caught.value is expected
        assert processes[0].returncode is not None
        assert all(
            stream is None or stream.closed
            for stream in (processes[0].stdin, processes[0].stdout, processes[0].stderr)
        )
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=1)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def test_run_timeout_none_is_the_default() -> None:
    """Omitting ``timeout`` is equivalent to ``timeout=None``."""
    output = run([sys.executable, "-c", "print('default')"], timeout=None)
    assert "default" in output


def test_command_timeout_error_renders_duration() -> None:
    """Direct ``CommandTimeoutError`` construction surfaces the duration."""
    err = exc.CommandTimeoutError(
        output="",
        returncode=None,
        cmd="git fetch origin",
        timeout=2.5,
    )

    rendered = str(err)
    assert "timed out after 2.5s" in rendered
    assert "git fetch origin" in rendered
    # Regression guard: the bare ``CommandError`` template would have produced
    # ``"Command failed with code None: ..."`` when ``returncode`` is ``None``.
    assert "code None" not in rendered


def test_command_timeout_error_without_timeout_falls_back() -> None:
    """Omitting ``timeout=`` still produces a readable timeout message."""
    err = exc.CommandTimeoutError(output="partial", cmd="git fetch")

    rendered = str(err)
    assert "timed out" in rendered
    assert "git fetch" in rendered
    assert "partial" in rendered


def test_run_timeout_message_includes_duration(
    fast_timeout_constants: None,
) -> None:
    """``run(..., timeout=X)`` raises an exception whose ``str()`` shows X."""
    with pytest.raises(exc.CommandTimeoutError) as excinfo:
        run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.3)

    assert excinfo.value.timeout == 0.3
    rendered = str(excinfo.value)
    assert "timed out after" in rendered
    assert "0.3" in rendered


@pytest.mark.skipif(os.name != "posix", reason="uses a child alarm to bound deadlocks")
@pytest.mark.parametrize("timeout", [None, 15.0])
@pytest.mark.parametrize("streaming", [False, True])
def test_run_drains_both_pipes(timeout: float | None, streaming: bool) -> None:
    """Both pipes drain with or without a deadline and progress callback."""
    script = (
        "import os, signal; signal.setitimer(signal.ITIMER_REAL, 0.5); "
        "os.write(1, b'x' * 200000); os.write(2, b'y' * 200000)"
    )
    progress = []

    def callback(output: str, timestamp: t.Any) -> None:
        progress.append(output)

    output = run(
        [sys.executable, "-c", script],
        timeout=timeout,
        callback=callback if streaming else None,
    )
    assert output == "x" * 200000
    if streaming:
        assert "".join(progress).rstrip("\r") == "y" * 200000


def test_run_timeout_preserves_stdout_after_exit() -> None:
    """Captured stdout from the deadline loop survives back to the caller."""
    script = "print('preserved'); print('lines')"
    output = run([sys.executable, "-c", script], timeout=10.0)

    assert "preserved" in output
    assert "lines" in output


def test_run_timeout_captures_partial_stdout_on_timeout(
    fast_timeout_constants: None,
) -> None:
    """Stdout flushed before the deadline appears in ``CommandTimeoutError.output``."""
    script = (
        "import sys, time; "
        "sys.stdout.write('partial-stdout\\n'); "
        "sys.stdout.flush(); "
        "time.sleep(10)"
    )

    with pytest.raises(exc.CommandTimeoutError) as excinfo:
        run([sys.executable, "-c", script], timeout=0.5)

    assert "partial-stdout" in excinfo.value.output


def test_run_timeout_logs_deadline_exceeded(
    caplog: pytest.LogCaptureFixture,
    fast_timeout_constants: None,
) -> None:
    """Deadline-fired path emits a WARNING with the canonical ``vcs_cmd`` extra."""
    with (
        caplog.at_level(logging.WARNING, logger="libvcs._internal.run"),
        pytest.raises(exc.CommandTimeoutError),
    ):
        run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.3)

    deadline_records = [
        record
        for record in caplog.records
        if "deadline exceeded" in record.getMessage()
    ]
    assert len(deadline_records) == 1
    record = deadline_records[0]
    assert record.levelname == "WARNING"
    assert hasattr(record, "vcs_cmd")
    cmd_extra = t.cast("str", record.vcs_cmd)
    assert "time.sleep" in cmd_extra


def test_terminate_process_warns_when_sigkill_does_not_reap(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A child that resists ``SIGKILL`` surfaces a WARNING with ``vcs_cmd``.

    Reproducing a true uninterruptible (``D`` state on POSIX) child requires
    kernel fixtures that aren't available in a pytest run, so we substitute
    a ``MagicMock`` whose ``poll()`` always reports the child alive and
    whose ``wait()`` always raises ``TimeoutExpired``. That drives both
    branches inside ``_terminate_process`` -- SIGTERM grace expires
    (DEBUG escalation log), SIGKILL is sent, the second wait also times
    out, and the final ``poll() is None`` triggers the WARNING this test
    asserts on.
    """
    fake_proc = unittest.mock.MagicMock(spec=subprocess.Popen)
    fake_proc.args = ["sleep", "60"]
    fake_proc.returncode = None
    fake_proc.poll.return_value = None
    fake_proc.wait.side_effect = subprocess.TimeoutExpired(
        cmd=fake_proc.args,
        timeout=0.05,
    )

    with caplog.at_level(logging.DEBUG, logger="libvcs._internal.run"):
        run_module._terminate_process(
            t.cast("subprocess.Popen[bytes]", fake_proc),
            "test-cmd",
        )

    fake_proc.terminate.assert_called_once()
    fake_proc.kill.assert_called_once()

    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "did not reap" in record.getMessage()
    ]
    assert len(warnings) == 1
    record = warnings[0]
    assert hasattr(record, "vcs_cmd")
    cmd_extra = t.cast("str", record.vcs_cmd)
    assert cmd_extra == "test-cmd"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="os.close(sys.stderr.fileno()) has POSIX-specific semantics",
)
def test_run_timeout_handles_early_stderr_close_without_hanging() -> None:
    """A child that closes stderr long before exiting must not stall the loop.

    Before the EOF-unregister fix, ``selectors.select`` kept waking on the
    closed-but-readable stderr fd, the read returned ``b""``, and the loop
    spun until the deadline. With the unregister, the stream is removed
    after the first empty read and the loop returns to waiting on the
    remaining fd or the poll interval.
    """
    script = (
        "import os, sys, time; "
        "os.close(sys.stderr.fileno()); "
        "time.sleep(0.2); "
        "print('done')"
    )
    started = time.monotonic()

    output = run([sys.executable, "-c", script], timeout=10.0)

    elapsed = time.monotonic() - started
    assert "done" in output
    # An upper bound that's loose enough not to flake but tight enough to
    # catch a regression where the EOF unregister is undone.
    assert elapsed < 5.0, f"early-stderr-close path took too long: {elapsed:.2f}s"


def test_run_callback_reassembles_utf8_across_read_boundary() -> None:
    """Multi-byte UTF-8 characters split across 128-byte stderr reads stay intact."""
    payload = (
        b"a" * 127
        + "…日本 progress 50%\r".encode()
        + b"b" * 127
        + "…日本 progress 100%\r\n".encode()
    )
    chunks: list[str] = []

    run(
        [sys.executable, "-c", f"import os; os.write(2, {payload!r})"],
        callback=lambda output, timestamp: chunks.append(output),
    )

    joined = "".join(chunks)
    assert "…日本 progress 50%\r" in joined
    assert "…日本 progress 100%\r\n" in joined
    assert "\\xe2" not in joined
    assert "\ufffd" not in joined


@pytest.mark.parametrize("close_early", [False, True])
def test_run_callback_replaces_invalid_and_truncated_stderr_bytes(
    close_early: bool,
) -> None:
    """Invalid and EOF-truncated stderr bytes flush via ``backslashreplace``."""
    payload = b"bad:\xff\xfe\ntrunc:\xe2\x80"
    script = f"import os, time; os.write(2, {payload!r})"
    if close_early:
        script += "; os.close(2); time.sleep(0.15)"
    chunks: list[str] = []

    run(
        [sys.executable, "-c", script],
        callback=lambda output, timestamp: chunks.append(output),
    )

    joined = "".join(chunks)
    assert "bad:\\xff\\xfe\n" in joined
    assert "trunc:\\xe2\\x80" in joined
