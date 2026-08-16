"""Console-script entry point for the Sibyl CLI."""

from __future__ import annotations

import sys
import time

_QUICK_CONTEXT_FLAGS = {"--quick", "--validate"}
_QUICK_CONTEXT_ALLOWED_ARGS = {
    "context",
    "--quick",
    "--validate",
    "--json",
    "-j",
    "--diagnostics",
}


def _is_quick_context_invocation(argv: list[str]) -> bool:
    args = argv[1:]
    if "--help" in args or "-h" in args:
        return False
    return bool(args and args[0] == "context" and _QUICK_CONTEXT_FLAGS.intersection(args)) and all(
        arg in _QUICK_CONTEXT_ALLOWED_ARGS for arg in args
    )


def main() -> None:
    started_at = time.perf_counter()
    from sibyl_cli.common import notify_pending_writes
    from sibyl_cli.diagnostics import (
        diagnostic_stage,
        diagnostics_session,
        set_entrypoint_started_at,
    )

    set_entrypoint_started_at(started_at)
    try:
        if _is_quick_context_invocation(sys.argv):
            from sibyl_cli.context_quick import quick_context_payload, render_quick_context

            json_out = "--json" in sys.argv or "-j" in sys.argv
            with diagnostics_session("context.quick", enabled="--diagnostics" in sys.argv):
                with diagnostic_stage("local_resolution", "quick_context"):
                    payload = quick_context_payload()
                with diagnostic_stage("render", "json" if json_out else "table"):
                    render_quick_context(payload, json_out=json_out)
            return

        from sibyl_cli.main import main as cli_main

        cli_main()
    finally:
        notify_pending_writes()
