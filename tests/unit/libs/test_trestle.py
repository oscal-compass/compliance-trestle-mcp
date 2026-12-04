#!/usr/bin/env python3
"""Unit tests for libs/trestle.py."""

import asyncio
import os
import sys
import time
from unittest.mock import patch

import mcp.types as types
import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session

from trestle_mcp.libs.trestle import (
    DEFAULT_TIMEOUT,
    LONG_TIMEOUT,
    command_output,
    find_trestle_bin,
)
from trestle_mcp.libs.trestle import run_trestle_command as _run_trestle_command
from trestle_mcp.main import build_server


def run_trestle_command(*args, **kwargs) -> dict:
    """Drive the coroutine from these synchronous tests.

    The runner is awaitable so that the wait happens on a worker thread rather
    than on the event loop. What it builds -- argv, working directory, timeout
    -- is what these tests are about, so they call it through here rather than
    each becoming an async test.
    """
    return asyncio.run(_run_trestle_command(*args, **kwargs))


class TestFindTrestleBin:
    """Test suite for find_trestle_bin function."""

    def test_find_trestle_in_cwd_venv(self, tmp_path):
        """Test finding trestle in current working directory .venv."""
        venv_bin = tmp_path / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        trestle_bin = venv_bin / "trestle"
        trestle_bin.touch()

        with patch("trestle_mcp.libs.trestle.Path.cwd", return_value=tmp_path):
            result = find_trestle_bin()
            assert result == str(trestle_bin)

    def test_find_trestle_fallback_to_system(self):
        """Test fallback to system trestle when not found in venv."""
        with patch("trestle_mcp.libs.trestle.Path.exists", return_value=False):
            result = find_trestle_bin()
            assert result == "trestle"


def _stream(text: str):
    import io

    buf = io.BytesIO(text.encode("utf-8"))
    return type("_S", (), {"read": lambda _s, n=-1: asyncio.sleep(0, buf.read(n))})()


class _FakeProc:
    def __init__(
        self,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        hang: bool = False,
    ):
        self._final_rc = returncode
        self._hang = hang
        self.returncode = None
        self.stdout = _stream(stdout)
        self.stderr = _stream(stderr)

    async def wait(self) -> int:
        if self._hang and self.returncode is None:
            await asyncio.sleep(10)
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


class TestRunTrestleCommand:
    """Test suite for run_trestle_command function."""

    def test_successful_command(self):
        """Test successful command execution."""
        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_FakeProc(returncode=0, stdout="Success output"),
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            assert run_trestle_command(["init", "--local"]) == {
                "success": True,
                "stdout": "Success output",
                "stderr": "",
                "returncode": 0,
            }

    def test_failed_command(self):
        """Test failed command execution."""
        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_FakeProc(returncode=1, stderr="Error message"),
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            assert run_trestle_command(["init", "--local"]) == {
                "success": False,
                "stdout": "",
                "stderr": "Error message",
                "returncode": 1,
            }

    def test_command_timeout(self):
        """Test command timeout handling."""
        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_FakeProc(stdout="wrote control ac-1\n", hang=True),
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            result = run_trestle_command(["init", "--local"], timeout=0.05)
            assert result["success"] is False
            assert "timed out" in result["stderr"]
            assert "half-written" in result["stderr"]
            assert "wrote control ac-1" in result["stderr"]
            assert result["returncode"] == -1

    def test_command_exception(self):
        """Test command exception handling."""
        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                side_effect=OSError("Test error"),
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            result = run_trestle_command(["init", "--local"])
            assert result["success"] is False
            assert "Test error" in result["stderr"]
            assert result["returncode"] == -1

    def test_command_with_custom_cwd(self, tmp_path):
        """Test command execution with custom working directory."""
        custom = tmp_path / "custom" / "path"
        custom.mkdir(parents=True)
        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_FakeProc(stdout="Success"),
            ) as mock_exec,
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            assert run_trestle_command(["init", "--local"], cwd=str(custom))["success"]
            assert mock_exec.call_args.kwargs["cwd"] == str(custom)

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({}, float(DEFAULT_TIMEOUT)),
            ({"timeout": LONG_TIMEOUT}, float(LONG_TIMEOUT)),
        ],
    )
    def test_timeout_preset_is_applied(self, kwargs, expected):
        """Test default and explicit preset timeouts reach asyncio.wait_for."""
        captured = {}
        real_wait_for = asyncio.wait_for

        async def spy_wait_for(aw, timeout):
            captured["timeout"] = timeout
            return await real_wait_for(aw, timeout)

        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_FakeProc(),
            ),
            patch(
                "trestle_mcp.libs.trestle.asyncio.wait_for", side_effect=spy_wait_for
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            run_trestle_command(["import"], **kwargs)
            assert captured["timeout"] == expected
            assert LONG_TIMEOUT > DEFAULT_TIMEOUT

    def test_timeout_message_reports_the_actual_timeout(self):
        """Test the timeout error names the timeout that was used, not a constant."""

        class _StuckProc(_FakeProc):
            async def wait(self) -> int:
                if self.returncode is None:
                    raise asyncio.TimeoutError
                return self.returncode

        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_StuckProc(),
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            result = run_trestle_command(["import"], timeout=LONG_TIMEOUT)
            assert result["success"] is False
            assert f"timed out after {LONG_TIMEOUT} seconds" in result["stderr"]


class TestTrestleRootIsTheWorkingDirectory:
    """Test the working directory is derived from --trestle-root.

    Without this, a relative path argument is resolved against the directory the
    MCP client started the server in, which is not the workspace, so the command
    fails on a path the caller had every reason to think was right.
    """

    @staticmethod
    def _run(args, **kwargs):
        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_FakeProc(),
            ) as mock_exec,
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            run_trestle_command(args, **kwargs)
        return mock_exec.call_args

    def test_absolute_root_becomes_the_cwd(self, tmp_path):
        """Test the command runs inside the workspace it was given."""
        root = tmp_path / "ws"
        root.mkdir()
        call = self._run(
            [
                "split",
                "--file",
                "catalogs/c/catalog.json",
                "--trestle-root",
                str(root),
            ]
        )
        assert call.kwargs["cwd"] == str(root)

    def test_relative_root_is_made_absolute_in_both_places(self, tmp_path):
        """Test a relative root is resolved once, for the cwd and the flag.

        The flag has to carry the absolute path too: the command runs *in* that
        directory, so a relative `--trestle-root ws` would resolve to `ws/ws`.
        """
        (tmp_path / "ws").mkdir()
        with patch("trestle_mcp.libs.trestle.os.getcwd", return_value=str(tmp_path)):
            call = self._run(["describe", "--file", "f.json", "--trestle-root", "ws"])
        args = list(call.args[1:])
        assert args[args.index("--trestle-root") + 1] == str(tmp_path / "ws")
        assert call.kwargs["cwd"] == str(tmp_path / "ws")

    def test_joined_flag_form_is_handled_too(self, tmp_path):
        """Test `--trestle-root=/ws` is resolved like the two-token form."""
        root = tmp_path / "ws"
        root.mkdir()
        call = self._run(["describe", "--file", "f.json", f"--trestle-root={root}"])
        assert call.kwargs["cwd"] == str(root)
        assert f"--trestle-root={root}" in call.args

    def test_an_explicit_cwd_still_wins(self, tmp_path):
        """Test merge can override the root with the model directory."""
        root = tmp_path / "ws"
        model_dir = root / "catalogs" / "c"
        model_dir.mkdir(parents=True)
        call = self._run(
            ["merge", "--element", "catalog.metadata", "--trestle-root", str(root)],
            cwd=str(model_dir),
        )
        assert call.kwargs["cwd"] == str(model_dir)

    def test_no_root_falls_back_to_the_process_directory(self):
        """Test behaviour is unchanged when no root is given."""
        with patch("trestle_mcp.libs.trestle.os.getcwd", return_value="/start"):
            call = self._run(["version"])
        assert call.kwargs["cwd"] == "/start"

    def test_a_missing_root_is_not_used_as_the_cwd(self, tmp_path):
        """Test a root that does not exist is left for trestle to report.

        Used as the cwd, it makes subprocess.run raise FileNotFoundError before
        trestle starts, and the generic handler turns that into "Error
        executing trestle: [Errno 2] No such file or directory" -- which reads
        as a missing trestle binary, not as a mistyped workspace path. Skipped,
        trestle gets the path as an argument and says "Given directory ... is
        not in a valid trestle root directory".
        """
        missing = str(tmp_path / "not-there")
        with patch("trestle_mcp.libs.trestle.os.getcwd", return_value="/start"):
            call = self._run(
                ["describe", "--file", "f.json", "--trestle-root", missing]
            )
        assert call.kwargs["cwd"] == "/start"
        args = list(call.args[1:])
        assert args[args.index("--trestle-root") + 1] == missing

    def test_a_missing_explicit_cwd_is_not_used_either(self, tmp_path):
        """Test the same for merge's model directory.

        merge passes its own cwd, and a model_dir that is not there gave the
        same misleading error.
        """
        root = tmp_path / "ws"
        root.mkdir()
        missing = str(root / "catalogs" / "nope")
        call = self._run(
            ["merge", "--element", "catalog.metadata", "--trestle-root", str(root)],
            cwd=missing,
        )
        assert call.kwargs["cwd"] == str(root)

    def test_an_existing_root_is_still_used(self, tmp_path):
        """Test the guard does not break the normal case."""
        root = tmp_path / "ws"
        root.mkdir()
        call = self._run(["describe", "--file", "f.json", "--trestle-root", str(root)])
        assert call.kwargs["cwd"] == str(root)


class TestTheEventLoopStaysFree:
    """Test the subprocess wait does not block the event loop.

    The wait used to happen on the loop, so a slow command -- an import of a
    remote catalog, a profile resolve, anything carrying LONG_TIMEOUT -- stopped
    the whole server for as long as it ran: no other tool call, no ping, no
    cancellation.
    """

    @pytest.mark.asyncio
    async def test_other_coroutines_run_while_a_command_is_waiting(self):
        """Test a concurrent coroutine runs *during* the wait, not after it.

        The subprocess only finishes once another coroutine releases it, so the
        two have to overlap for this to complete at all. The assertion is on
        `released`: if the wait held the loop, the releasing coroutine never got
        a turn, `release.wait` timed out on its own, and the ticks that follow
        are no evidence of concurrency.
        """
        started = asyncio.Event()
        release = asyncio.Event()
        released = False
        ticks = 0

        class _GateProc(_FakeProc):
            async def wait(self) -> int:
                nonlocal released
                started.set()
                await asyncio.wait_for(release.wait(), timeout=2)
                released = True
                self.returncode = 0
                return 0

        async def tick():
            nonlocal ticks
            await started.wait()
            for _ in range(3):
                ticks += 1
                await asyncio.sleep(0.01)
            release.set()

        with (
            patch(
                "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
                return_value=_GateProc(stdout="done"),
            ),
            patch("trestle_mcp.libs.trestle.find_trestle_bin", return_value="trestle"),
        ):
            result, _ = await asyncio.gather(
                _run_trestle_command(["import"], timeout=LONG_TIMEOUT), tick()
            )

        assert released is True, "the event loop was blocked for the whole wait"
        assert ticks == 3
        assert result["success"] is True


class TestSubprocessLifecycleAndCancellation:
    """Real subprocess tests: timeout cut-off, MCP cancellation and decoding."""

    @pytest.mark.asyncio
    async def test_timeout_returns_partial_output_warns_dirty_and_reaps_child(
        self, tmp_path
    ):
        pid_file = tmp_path / "child.pid"
        script = tmp_path / "stalling_trestle.py"
        script.write_text(
            "import os, pathlib, sys, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "print('Fetching catalog chunk 1/10')\n"
            "sys.stderr.write('WARNING: writing markdown control ac-1\\n')\n"
            "time.sleep(10)\n"
        )
        real_exec = asyncio.create_subprocess_exec

        async def spawn_python(_bin, *_args, **kwargs):
            return await real_exec(sys.executable, str(script), *_args, **kwargs)

        started = time.monotonic()
        with patch(
            "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
            side_effect=spawn_python,
        ):
            server = build_server("core", timeout_long=1)
            async with create_connected_server_and_client_session(server) as session:
                res = await session.call_tool(
                    "trestle_import",
                    {"params": {"file": "https://example.test/c.json", "output": "c"}},
                )
        elapsed = time.monotonic() - started
        text = res.content[0].text
        pid = int(pid_file.read_text())

        assert "Command timed out after 1 seconds" in text
        assert "Read timed out" not in text
        assert "Fetching catalog chunk 1/10" in text
        assert "WARNING: writing markdown control ac-1" in text
        assert "workspace may have been left half-written" in text
        assert elapsed < 2.5
        with pytest.raises(OSError):
            os.kill(pid, 0)

    @pytest.mark.asyncio
    async def test_mcp_cancelled_notification_kills_the_child(self, tmp_path):
        pid_file = tmp_path / "cancel_child.pid"
        script = tmp_path / "cancel_trestle.py"
        script.write_text(
            "import os, pathlib, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(20)\n"
        )
        real_exec = asyncio.create_subprocess_exec

        async def spawn_python(_bin, *_args, **kwargs):
            return await real_exec(sys.executable, str(script), *_args, **kwargs)

        with patch(
            "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
            side_effect=spawn_python,
        ):
            server = build_server("core")
            async with create_connected_server_and_client_session(server) as session:
                req_id = session._request_id
                call_task = asyncio.create_task(
                    session.call_tool(
                        "trestle_import",
                        {
                            "params": {
                                "file": "https://example.test/c.json",
                                "output": "c",
                            }
                        },
                    )
                )
                while not pid_file.exists():
                    await asyncio.sleep(0.02)
                pid = int(pid_file.read_text())

                await session.send_notification(
                    types.ClientNotification(
                        types.CancelledNotification(
                            params=types.CancelledNotificationParams(
                                requestId=req_id, reason="client cancelled"
                            )
                        )
                    )
                )
                with pytest.raises(McpError, match="cancelled"):
                    await call_task

        with pytest.raises(OSError):
            os.kill(pid, 0)

    @pytest.mark.asyncio
    async def test_non_ascii_output_survives_the_pipe(self):
        real_exec = asyncio.create_subprocess_exec

        async def spawn_python(_bin, *_args, **kwargs):
            return await real_exec(sys.executable, "-c", "print('控制 ac-1')", **kwargs)

        with patch(
            "trestle_mcp.libs.trestle.asyncio.create_subprocess_exec",
            side_effect=spawn_python,
        ):
            result = await _run_trestle_command(["describe"])
        assert result["stdout"].strip() == "控制 ac-1"


class TestCommandOutput:
    """Test suite for command_output.

    trestle warns on stderr and still exits 0, so a result built from stdout
    alone reported success and dropped the warning -- the caller had no way to
    learn that part of its input was discarded.
    """

    def test_stdout_alone_is_returned_unchanged(self):
        """Test the common case adds nothing: a clean run writes no stderr."""
        result = {"stdout": "  done\n", "stderr": "  \n", "returncode": 0}
        assert command_output(result) == "done"

    def test_a_warning_is_appended_under_a_heading(self):
        """Test stderr is kept, and marked as coming from trestle."""
        result = {
            "stdout": "output: out/mapping-collection.json\n",
            "stderr": "WARNING: Percentage value out of range (0-1): 80.0\n",
            "returncode": 0,
        }
        out = command_output(result)
        assert "output: out/mapping-collection.json" in out
        assert "Percentage value out of range" in out
        assert "trestle also reported" in out

    def test_a_warning_with_no_stdout_is_still_returned(self):
        """Test a command that only writes to stderr is not reported as silent.

        `trestle task -l` is one: its listing goes to stderr.
        """
        result = {"stdout": "", "stderr": "available tasks:\n  csv-to-oscal-cd\n"}
        out = command_output(result)
        assert "csv-to-oscal-cd" in out
        assert not out.startswith("\n")
