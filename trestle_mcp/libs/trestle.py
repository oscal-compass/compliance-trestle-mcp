"""Trestle CLI wrapper utilities.

This module provides common functions for interacting with the trestle CLI.
"""

import asyncio
import contextlib
import math
import os
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Mapping, Optional, Union

import anyio


class _TimeoutSlot(int):
    """Marker int subclass so default/long slots resolve dynamically at call time."""


#: Timeout (seconds) applied to a trestle command when the caller does not ask
#: for anything else. Enough for every command that only touches local models.
DEFAULT_TIMEOUT = _TimeoutSlot(60)

#: Timeout (seconds) for commands that are routinely slow: `import` of a remote
#: catalog, profile resolution, SSP generation and task runs. Importing the NIST
#: SP 800-53 rev5 catalog alone is ~10 MB over the network and resolving a large
#: profile walks every control, so both exceed DEFAULT_TIMEOUT in practice.
LONG_TIMEOUT = _TimeoutSlot(600)

ENV_TIMEOUT_DEFAULT = "TRESTLE_MCP_TIMEOUT_DEFAULT"
ENV_TIMEOUT_LONG = "TRESTLE_MCP_TIMEOUT_LONG"
FLAG_TIMEOUT_DEFAULT = "--timeout-default"
FLAG_TIMEOUT_LONG = "--timeout-long"

#: (default, long) seconds of the server handling the current tool call.
server_timeouts: ContextVar[Optional[tuple[float, float]]] = ContextVar(
    "trestle_mcp_timeouts", default=None
)


class TimeoutConfigError(ValueError):
    """Raised when a configured timeout value is outside the accepted range."""


def parse_timeout_seconds(raw: Union[str, int, float], source: str) -> float:
    """Parse and validate a positive finite timeout in seconds."""
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value > 0:
        return value
    raise TimeoutConfigError(
        f"{source}: invalid timeout {raw!r}; expected a finite number greater than 0"
    )


def resolve_timeouts(
    timeout_default: Optional[Union[str, int, float]] = None,
    timeout_long: Optional[Union[str, int, float]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[float, float]:
    """Resolve (default, long) timeouts with precedence flag > env > default."""
    environment = os.environ if env is None else env

    def _one(flag_val: object, flag_name: str, env_name: str, fallback: int) -> float:
        if flag_val is not None:
            return parse_timeout_seconds(flag_val, flag_name)
        if env_val := environment.get(env_name, "").strip():
            return parse_timeout_seconds(env_val, env_name)
        return float(fallback)

    return (
        _one(
            timeout_default, FLAG_TIMEOUT_DEFAULT, ENV_TIMEOUT_DEFAULT, DEFAULT_TIMEOUT
        ),
        _one(timeout_long, FLAG_TIMEOUT_LONG, ENV_TIMEOUT_LONG, LONG_TIMEOUT),
    )


def effective_timeout(timeout: Union[int, float]) -> float:
    """Resolve a preset slot or explicit numeric timeout in seconds."""
    if isinstance(timeout, _TimeoutSlot):
        default_sec, long_sec = server_timeouts.get() or resolve_timeouts()
        return long_sec if timeout is LONG_TIMEOUT else default_sec
    return float(timeout)


def find_trestle_bin() -> str:
    """Find the trestle binary in the virtual environment.

    Returns:
        str: Path to trestle binary or "trestle" to use system PATH
    """
    # Try to find trestle in the current venv
    venv_paths = [
        Path.cwd() / ".venv" / "bin" / "trestle",
        Path(__file__).parent.parent.parent / ".venv" / "bin" / "trestle",
    ]

    for path in venv_paths:
        if path.exists():
            return str(path)

    # Fall back to system trestle
    return "trestle"


#: The flag every service passes to point trestle at the workspace. Named here
#: because the working directory is derived from it, not just handed to trestle.
FLAG_TRESTLE_ROOT = "--trestle-root"


def absolute_trestle_root(args: list[str]) -> tuple[list[str], Optional[str]]:
    """Make a `--trestle-root` argument absolute and report the path.

    trestle resolves `--trestle-root` itself, but every *other* path argument --
    `--file`, `--output-dir`, a task's `input-file` -- is resolved by the OS
    against the process's working directory. For an MCP server that directory is
    wherever the client happened to launch it, which is almost never the
    workspace, so a relative path from the caller pointed at nothing. Returning
    the root lets the command run inside the workspace, which is what makes a
    relative argument mean what the caller meant.

    The path has to be made absolute because the command then runs *in* it: a
    relative `--trestle-root ws` left alone would resolve to `ws/ws`.

    Args:
        args: Command arguments, without the 'trestle' prefix.

    Returns:
        The arguments with any `--trestle-root` value made absolute, and that
        absolute path, or None when the arguments do not set a root.
    """
    joined = f"{FLAG_TRESTLE_ROOT}="
    for index, arg in enumerate(args):
        if arg == FLAG_TRESTLE_ROOT and index + 1 < len(args):
            root = os.path.abspath(args[index + 1])
            return args[: index + 1] + [root] + args[index + 2 :], root
        if arg.startswith(joined):
            root = os.path.abspath(arg[len(joined) :])
            return args[:index] + [joined + root] + args[index + 1 :], root
    return list(args), None


def command_output(result: Mapping[str, Any]) -> str:
    """Return a successful command's output, keeping any warning it wrote.

    trestle reports problems it recovered from on stderr and still exits 0: a
    percentage outside 0-100 that it drops, a control id in a list that it
    cannot resolve and discards. Returning stdout alone told the caller the run
    succeeded and threw away the news that part of the input did not make it
    into the output -- the caller has no other way to find out, short of reading
    the generated file and noticing something missing.

    Costs nothing when there is nothing to say: a successful trestle command
    writes to stderr only when it has a warning.

    Args:
        result: A result dict from `run_trestle_command`.

    Returns:
        stdout, with any stderr appended under a warning heading.
    """
    stdout = result["stdout"].strip()
    stderr = result["stderr"].strip()
    if not stderr:
        return stdout
    warning = f"⚠️ trestle also reported:\n{stderr}"
    return f"{stdout}\n\n{warning}" if stdout else warning


async def run_trestle_command(
    args: list[str],
    cwd: Optional[str] = None,
    timeout: Union[int, float] = DEFAULT_TIMEOUT,
) -> dict:
    """Run a trestle CLI command and return the result.

    Awaitable over an asyncio subprocess so both timeouts and client
    cancellations terminate and reap the trestle child cleanly.

    The command runs in `cwd` if the caller names one and it exists, otherwise
    in the `--trestle-root` the arguments carry if that exists, otherwise in
    this process's working directory -- see `_working_directory` for why a
    directory that is not there is skipped rather than passed on. Deriving it
    from the root is what keeps a relative path argument relative to the
    workspace rather than to wherever the client started the server -- see
    `absolute_trestle_root`. Only `trestle merge` needs an explicit `cwd`,
    because it resolves its destination model from the working directory.

    Args:
        args: List of command arguments (without 'trestle' prefix)
        cwd: Working directory for the command. Overrides the trestle root.
        timeout: Seconds to wait before giving up. Defaults to DEFAULT_TIMEOUT;
            pass LONG_TIMEOUT for commands that fetch remote content or walk a
            whole catalog.

    Returns:
        dict with 'success', 'stdout', 'stderr', 'returncode'
    """
    args, trestle_root = absolute_trestle_root(args)
    cmd = [find_trestle_bin()] + args
    workdir = _working_directory(cwd, trestle_root)
    deadline = effective_timeout(timeout)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workdir,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as error:
        return _error_result(error)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_task = asyncio.create_task(_drain(proc.stdout, out_chunks))
    err_task = asyncio.create_task(_drain(proc.stderr, err_chunks))

    try:
        await asyncio.wait_for(proc.wait(), timeout=deadline)
        await asyncio.gather(out_task, err_task)
    except asyncio.TimeoutError:
        await _kill_child(proc, out_task, err_task)
        partial_out = b"".join(out_chunks).decode("utf-8", errors="replace")
        partial_err = b"".join(err_chunks).decode("utf-8", errors="replace")
        stderr = (
            f"Command timed out after {deadline:g} seconds. "
            "The command was interrupted and the workspace may have been left half-written."
        )
        partial = "\n".join(
            part for part in (partial_out.strip(), partial_err.strip()) if part
        )
        if partial:
            stderr = f"{stderr}\n\nPartial output before timeout:\n{partial}"
        return {
            "success": False,
            "stdout": partial_out,
            "stderr": stderr,
            "returncode": -1,
        }
    except asyncio.CancelledError:
        # MCP cancels through an anyio scope, which re-cancels on every await.
        with anyio.CancelScope(shield=True):
            await _kill_child(proc, out_task, err_task)
        raise

    return {
        "success": proc.returncode == 0,
        "stdout": b"".join(out_chunks).decode("utf-8", errors="replace"),
        "stderr": b"".join(err_chunks).decode("utf-8", errors="replace"),
        "returncode": proc.returncode,
    }


def _working_directory(cwd: Optional[str], trestle_root: Optional[str]) -> str:
    """Choose the directory to run in, never one that does not exist.

    A directory that is not there would make `create_subprocess_exec` raise
    `FileNotFoundError` before trestle starts, and the generic handler reports
    that as "Error executing trestle: [Errno 2] No such file or directory",
    which reads like the trestle binary is missing rather than like the
    workspace path was wrong. A typo in `trestle_root` is the most ordinary
    mistake there is, so the message matters.

    Skipping a missing directory hands the problem to trestle, which says what
    is actually wrong: "Given directory /x/ws is not in a valid trestle root
    directory", or for init, "Given directory /x/ws does not exist or is not a
    directory". The path still reaches it, because `--trestle-root` is passed
    as an argument either way.

    Args:
        cwd: Directory the caller asked for, if any. Only `merge` sets this.
        trestle_root: The absolute `--trestle-root` from the arguments, if any.

    Returns:
        The first of those that is an existing directory, else this process's
        working directory.
    """
    for candidate in (cwd, trestle_root):
        if candidate and os.path.isdir(candidate):
            return candidate
    return os.getcwd()


def _error_result(error: Exception) -> dict:
    return {
        "success": False,
        "stdout": "",
        "stderr": f"Error executing trestle: {error}",
        "returncode": -1,
    }


async def _drain(stream: asyncio.StreamReader, chunks: list[bytes]) -> None:
    while chunk := await stream.read(4096):
        chunks.append(chunk)


async def _kill_child(
    proc: asyncio.subprocess.Process,
    *drain_tasks: "asyncio.Task[None]",
) -> None:
    """Kill and reap the child, then finish reading what it wrote.

    No SIGTERM grace period: trestle installs no SIGTERM handler, and on
    Windows terminate() is kill() anyway.
    """
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()
    # shortcut: a descendant holding the pipes would block this; trestle spawns none.
    await asyncio.gather(*drain_tasks)
