#!/usr/bin/env python3
"""
MCP Server for compliance-trestle OSCAL framework.

This server provides tools to manage OSCAL models using the trestle CLI.

Which tools are registered is decided at startup from the ``--tools`` flag or
the ``TRESTLE_MCP_TOOLS`` environment variable; see :mod:`trestle_mcp.tools`.
Only the selected tools are registered, because a registered tool's description
is loaded into the client's context on every session.
"""

import argparse
import functools
import sys
from typing import Optional, Union

from mcp.server.fastmcp import FastMCP

from trestle_mcp.libs.trestle import (
    DEFAULT_TIMEOUT,
    ENV_TIMEOUT_DEFAULT,
    ENV_TIMEOUT_LONG,
    FLAG_TIMEOUT_DEFAULT,
    FLAG_TIMEOUT_LONG,
    LONG_TIMEOUT,
    TimeoutConfigError,
    resolve_timeouts,
    server_timeouts,
)
from trestle_mcp.tools import (
    DEFAULT_SELECTOR,
    ENV_TOOLS,
    FLAG_TOOLS,
    GROUP_DESCRIPTIONS,
    GROUP_NAMES,
    ToolSelectionError,
    ToolSpec,
    resolve_tool_specs,
    selector_from_environment,
)

SERVER_NAME = "trestle_mcp"


def register_tool(
    server: FastMCP,
    spec: ToolSpec,
    timeouts: Optional[tuple[float, float]] = None,
) -> None:
    """Register one tool on a FastMCP server.

    The service function is registered directly: FastMCP derives the input
    schema from its ``params`` annotation, and the tool description is its
    docstring.

    Args:
        server: The server to register on.
        spec: The tool to register.

    Raises:
        TypeError: If the spec's input_model disagrees with the handler's
            annotation. That can only be a mistake in the tool table, and it is
            better caught at startup than as a wrong schema at call time.
    """
    annotated = spec.handler.__annotations__.get("params")
    if annotated is not spec.input_model:
        raise TypeError(
            f"tool {spec.name}: input_model {spec.input_model!r} does not match "
            f"the handler's params annotation {annotated!r}"
        )

    @functools.wraps(spec.handler)
    async def handler(*args, **kwargs):
        # Each MCP request runs in its own task, so this binding stays per call.
        server_timeouts.set(timeouts)
        return await spec.handler(*args, **kwargs)

    server.tool(
        name=spec.name,
        title=spec.title,
        description=spec.handler.__doc__,
        annotations=dict(spec.annotations),
    )(handler)


def build_server(
    selector: Optional[str] = None,
    *,
    timeout_default: Optional[Union[str, int, float]] = None,
    timeout_long: Optional[Union[str, int, float]] = None,
) -> FastMCP:
    """Build a server with the selected tools registered.

    Args:
        selector: Comma-separated group and/or tool names. None reads the
            ``--tools`` flag and then ``TRESTLE_MCP_TOOLS``, and falls back to
            DEFAULT_SELECTOR.

    Returns:
        The configured server. Its ``trestle_mcp_selector`` and
        ``trestle_mcp_tool_names`` attributes record what was applied.

    Raises:
        ToolSelectionError: If the selector names something that does not exist.
    """
    applied = selector if selector is not None else selector_from_environment()
    specs = resolve_tool_specs(applied)
    timeouts = resolve_timeouts(timeout_default, timeout_long)

    server = FastMCP(SERVER_NAME)
    for spec in specs:
        register_tool(server, spec, timeouts)

    server.trestle_mcp_selector = applied or DEFAULT_SELECTOR
    server.trestle_mcp_tool_names = tuple(spec.name for spec in specs)
    server.trestle_mcp_timeouts = timeouts
    return server


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser, mainly so that --help documents the selector."""
    group_help = "\n".join(
        f"  {name:<12} {GROUP_DESCRIPTIONS[name]}" for name in GROUP_NAMES
    )
    parser = argparse.ArgumentParser(
        prog="trestle-mcp",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"tool groups:\n{group_help}\n",
        # No prefix abbreviations. `--tool core` reads as `--tools core` by
        # default, which is a nice courtesy for a human at a prompt and a trap
        # for a config file: the selection is the whole point of this flag, and
        # a near miss should be rejected rather than guessed at.
        allow_abbrev=False,
    )
    parser.add_argument(
        FLAG_TOOLS,
        metavar="SELECTION",
        default=None,
        help=(
            "Comma-separated list of tool groups and/or individual tool names to "
            f"register (default: {DEFAULT_SELECTOR}). Overrides ${ENV_TOOLS}."
        ),
    )
    parser.add_argument(
        FLAG_TIMEOUT_DEFAULT,
        metavar="SECONDS",
        default=None,
        help=(
            "Timeout in seconds (> 0) for fast local trestle commands "
            f"(default: {DEFAULT_TIMEOUT}). Overrides ${ENV_TIMEOUT_DEFAULT}."
        ),
    )
    parser.add_argument(
        FLAG_TIMEOUT_LONG,
        metavar="SECONDS",
        default=None,
        help=(
            "Timeout in seconds (> 0) for slow catalog/profile/task commands "
            f"(default: {LONG_TIMEOUT}). Overrides ${ENV_TIMEOUT_LONG}."
        ),
    )
    return parser


def _build_or_exit(
    selector: Optional[str],
    *,
    timeout_default: Optional[Union[str, int, float]] = None,
    timeout_long: Optional[Union[str, int, float]] = None,
) -> FastMCP:
    """Build a server, reporting a bad selection and exiting.

    A selector naming a tool that does not exist is a configuration mistake, and
    an MCP server that silently drops a requested tool is miserable to debug
    from the client, where all you see is the tool missing. So this exits with
    the list of valid names rather than starting up short-handed.
    """
    try:
        return build_server(
            selector,
            timeout_default=timeout_default,
            timeout_long=timeout_long,
        )
    except (ToolSelectionError, TimeoutConfigError) as error:
        print(f"trestle-mcp: {error}", file=sys.stderr)
        raise SystemExit(2) from error


#: Cache behind the lazy `mcp` attribute below.
_ambient_server: Optional[FastMCP] = None


def __getattr__(name: str) -> FastMCP:
    """Build the ambient `mcp` server on first access, not on import.

    `mcp` exists for callers that want a server from the ambient configuration
    without going through `main`: MCP inspectors, `fastmcp run`, a test. It used
    to be a module-level assignment, which meant *importing anything in this
    package* read the environment and could raise `SystemExit(2)` -- so
    `TRESTLE_MCP_TOOLS` left exported for a client turned
    `from trestle_mcp.services import ...`, or running
    `scripts/tool_context_cost.py`, into an exit. Building it on demand keeps
    that cost on the callers that actually want a server.
    """
    if name != "mcp":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    global _ambient_server
    if _ambient_server is None:
        _ambient_server = _build_or_exit(None)
    return _ambient_server


def main() -> None:
    """Main entry point for the trestle MCP server."""
    # One parser. The selection comes from what argparse parsed, so the flag
    # cannot mean one thing to the validation and another to the registration.
    args = _build_arg_parser().parse_args()
    selector = args.tools if args.tools is not None else selector_from_environment()

    server = _build_or_exit(
        selector,
        timeout_default=args.timeout_default,
        timeout_long=args.timeout_long,
    )

    # stderr, never stdout: the stdio transport owns stdout.
    print(
        f"trestle-mcp: tools={server.trestle_mcp_selector} "
        f"({len(server.trestle_mcp_tool_names)} registered)",
        file=sys.stderr,
    )
    server.run()


if __name__ == "__main__":
    main()
