#!/usr/bin/env python3
"""Test which tools get the long timeout, and that the list is deliberate.

`ssp-generate` had `LONG_TIMEOUT` while `component-generate`,
`component-assemble`, `ssp-assemble`, `ssp-filter` and `profile-inherit` --
which resolve the same profiles over the same catalogs -- were left on the 60s
default, so the same input succeeded through one tool and timed out through
another. Nothing caught that, because the choice was made per service with
nothing comparing them.

This test is that comparison. It is a ratchet, not a derivation: there is no way
to read "this command resolves a profile" out of the CLI, so the list is written
down and a change to it has to be a change here too.
"""

import contextvars
import inspect

import pytest

from trestle_mcp import tools
from trestle_mcp.libs.trestle import (
    DEFAULT_TIMEOUT,
    ENV_TIMEOUT_DEFAULT,
    ENV_TIMEOUT_LONG,
    LONG_TIMEOUT,
    TimeoutConfigError,
    effective_timeout,
    resolve_timeouts,
    server_timeouts,
)
from trestle_mcp.main import _build_arg_parser, _build_or_exit

#: Tools whose command resolves a profile, walks a whole catalog, or fetches
#: remote content, with the reason. Anything here must pass LONG_TIMEOUT.
#:
#: Judge it by what trestle ends up doing. trestle's prof.py calls
#: `ProfileResolver` from four classes, all unconditionally -- Generate,
#: Assemble, Resolve and Inherit -- so all four cost what profile resolution
#: costs, however their commands are named.
SLOW_TOOLS = {
    "trestle_import": "fetches the model, which may be a remote catalog",
    "trestle_author_profile_resolve": "walks every control in the imported catalog",
    "trestle_author_profile_generate": "resolves the profile before writing markdown",
    "trestle_author_profile_assemble": "resolves the profile when reading markdown back",
    "trestle_author_catalog_generate": "writes a markdown file per control",
    "trestle_author_catalog_assemble": "reads a markdown file per control",
    "trestle_author_profile_inherit": "resolves the parent profile and the leveraged SSP's",
    "trestle_author_component_generate": "resolves each rule's Profile_Source",
    "trestle_author_component_assemble": "re-resolves each rule's Profile_Source",
    "trestle_author_ssp_generate": "resolves the profile it generates from",
    "trestle_author_ssp_assemble": "loads markdown for every control in the baseline",
    "trestle_author_ssp_filter": "resolves the profile it filters by",
    "trestle_task_csv_to_oscal_cd": "reads a spreadsheet and may resolve a profile",
    "trestle_task_csv_to_oscal_mc": "resolves the profile on either side of a mapping",
    "trestle_task_xlsx_to_oscal_poam": "reads a spreadsheet",
    "trestle_task_run": "runs an arbitrary task, so assume the slowest",
}


def handler_source(name: str) -> str:
    """Return the source of a tool's handler function."""
    return inspect.getsource(tools.TOOL_SPECS_BY_NAME[name].handler)


def passes_long_timeout(name: str) -> bool:
    """Report whether a tool's handler binds the LONG_TIMEOUT slot."""
    module = inspect.getmodule(tools.TOOL_SPECS_BY_NAME[name].handler)
    return (
        "timeout=LONG_TIMEOUT" in handler_source(name)
        and getattr(module, "LONG_TIMEOUT", None) is LONG_TIMEOUT
    )


class TestTheLongTimeoutIsAppliedConsistently:
    """Test suite for the timeout each tool asks for."""

    def test_the_long_timeout_is_actually_longer(self):
        """Test the two constants are not accidentally equal."""
        assert LONG_TIMEOUT > DEFAULT_TIMEOUT

    def test_every_slow_tool_is_a_real_tool(self):
        """Test the list below does not name a tool that no longer exists."""
        unknown = sorted(set(SLOW_TOOLS) - set(tools.TOOL_SPECS_BY_NAME))
        assert not unknown, f"SLOW_TOOLS names tools that do not exist: {unknown}"

    @pytest.mark.parametrize("name", sorted(SLOW_TOOLS))
    def test_a_slow_tool_asks_for_the_long_timeout(self, name):
        """Test each tool that resolves or fetches passes LONG_TIMEOUT."""
        assert passes_long_timeout(name), (
            f"{name} {SLOW_TOOLS[name]}, so it needs timeout=LONG_TIMEOUT; "
            f"the 60s default fails on a real baseline"
        )

    def test_no_other_tool_asks_for_the_long_timeout(self):
        """Test a tool outside the list is not quietly given ten minutes.

        The long timeout is how long a stuck command holds its worker thread, so
        it is not a free default -- a tool that takes it should be listed above
        with the reason.
        """
        unexpected = sorted(
            name
            for name in tools.TOOL_SPECS_BY_NAME
            if name not in SLOW_TOOLS and passes_long_timeout(name)
        )
        assert not unexpected, (
            f"these tools pass LONG_TIMEOUT but are not listed in SLOW_TOOLS "
            f"with a reason: {unexpected}"
        )


class TestTimeoutConfiguration:
    """Test CLI flag and environment variable timeout precedence and validation."""

    def test_precedence_flag_over_env_over_default(self):
        assert resolve_timeouts(env={}) == (60.0, 600.0)
        assert resolve_timeouts(
            env={ENV_TIMEOUT_DEFAULT: "15", ENV_TIMEOUT_LONG: "90"}
        ) == (15.0, 90.0)
        assert resolve_timeouts(
            "3", "7", env={ENV_TIMEOUT_DEFAULT: "15", ENV_TIMEOUT_LONG: "90"}
        ) == (3.0, 7.0)

        parsed = _build_arg_parser().parse_args(
            ["--timeout-default", "3", "--timeout-long", "7"]
        )
        server = _build_or_exit(
            "core",
            timeout_default=parsed.timeout_default,
            timeout_long=parsed.timeout_long,
        )
        assert server.trestle_mcp_timeouts == (3.0, 7.0)
        ctx = contextvars.copy_context()
        ctx.run(server_timeouts.set, server.trestle_mcp_timeouts)
        assert ctx.run(effective_timeout, DEFAULT_TIMEOUT) == 3.0
        assert ctx.run(effective_timeout, LONG_TIMEOUT) == 7.0

    def test_ratchet_holds_when_env_overrides_defaults(self, monkeypatch):
        monkeypatch.setenv(ENV_TIMEOUT_DEFAULT, "120")
        monkeypatch.setenv(ENV_TIMEOUT_LONG, "5")
        assert effective_timeout(DEFAULT_TIMEOUT) == 120.0
        assert effective_timeout(LONG_TIMEOUT) == 5.0
        assert passes_long_timeout("trestle_import")
        assert not passes_long_timeout("trestle_init")

    def test_abbreviated_timeout_flag_is_rejected(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _build_arg_parser().parse_args(["--timeout-lon", "5"])
        assert exc.value.code == 2
        assert "unrecognized arguments" in capsys.readouterr().err

    @pytest.mark.parametrize("bad", ["0", "-5", "abc", "nan", "inf", None])
    def test_invalid_values_rejected_at_startup_with_accepted_range(
        self, bad, monkeypatch, capsys
    ):
        with pytest.raises(TimeoutConfigError, match="greater than 0"):
            resolve_timeouts(timeout_default="" if bad is None else bad)

        if isinstance(bad, str):
            monkeypatch.setenv(ENV_TIMEOUT_LONG, bad)
            with pytest.raises(SystemExit) as exc:
                _build_or_exit("core")
            assert exc.value.code == 2
            assert "greater than 0" in capsys.readouterr().err
