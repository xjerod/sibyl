"""Transport-aware telemetry for REST and MCP context requests."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sibyl_core.observability import MCP_TOOL_NAMES, elapsed_ms, telemetry_registry

ContextOutcome = Literal["ok", "error", "cancelled", "timeout"]
_SCOPE_KEY = "sibyl_context_telemetry"
_OUTCOME_PRIORITY: dict[ContextOutcome, int] = {
    "ok": 0,
    "error": 1,
    "timeout": 2,
    "cancelled": 3,
}
_current_telemetry: ContextVar[ContextRequestTelemetry | None] = ContextVar(
    "sibyl_context_request_telemetry",
    default=None,
)


def classify_context_exception(exc: BaseException) -> ContextOutcome:
    """Map runtime exceptions to the public bounded outcome vocabulary."""
    if isinstance(exc, BaseExceptionGroup):
        statuses = [classify_context_exception(item) for item in exc.exceptions]
        return max(statuses, key=_OUTCOME_PRIORITY.__getitem__, default="error")
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if exc.__cause__ is not None:
        return classify_context_exception(exc.__cause__)
    return "error"


def _http_outcome(status_code: int | None) -> ContextOutcome:
    if status_code in {408, 504}:
        return "timeout"
    if status_code == 499:
        return "cancelled"
    if status_code is not None and status_code >= 400:
        return "error"
    return "ok"


@dataclass(slots=True)
class ContextRequestTelemetry:
    """Mutable request state shared by the handler and outer ASGI boundary."""

    surface: Literal["rest", "mcp"]
    started_at: float = field(default_factory=time.perf_counter)
    stage_started_at: float = field(init=False)
    current_stage: str = "authorization"
    outcome: ContextOutcome = "ok"
    tool: str | None = None
    layer: str = "recall"
    payload_bytes: int | None = None
    result_items: int | None = None
    status_code: int | None = None
    in_flight: bool = False
    finished: bool = False

    def __post_init__(self) -> None:
        self.stage_started_at = self.started_at

    @property
    def tracks_context(self) -> bool:
        return self.surface == "rest" or self.tool == "context"

    def activate_mcp_tool(self, name: str, arguments: Mapping[str, Any]) -> None:
        if self.tool is not None:
            return
        self.tool = name if name in MCP_TOOL_NAMES else "unknown"
        requested_layer = arguments.get("layer")
        if isinstance(requested_layer, str):
            self.layer = requested_layer
        telemetry_registry().adjust_mcp_tool_in_flight(tool=self.tool, delta=1)
        self.in_flight = True

    def transition(self, next_stage: str, *, status: ContextOutcome = "ok") -> None:
        if not self.tracks_context or self.current_stage == next_stage:
            return
        self._finish_current_stage(status)
        self.current_stage = next_stage
        self.stage_started_at = time.perf_counter()

    def begin_response(self, *, status: ContextOutcome = "ok") -> None:
        self.record_outcome(status)
        self.transition("response", status=status)

    def record_outcome(self, status: ContextOutcome) -> None:
        if _OUTCOME_PRIORITY[status] > _OUTCOME_PRIORITY[self.outcome]:
            self.outcome = status

    def set_payload(self, payload: Mapping[str, Any], *, layer: str, result_items: int) -> None:
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        self.layer = layer
        self.payload_bytes = len(serialized)
        self.result_items = result_items

    def finish(self, *, status: ContextOutcome, delivered: bool) -> None:
        if self.finished:
            return
        self.finished = True
        self.record_outcome(status)
        if self.tracks_context:
            if self.current_stage != "response":
                self.transition("response", status=self.outcome)
            self._finish_current_stage(self.outcome)
            if (
                delivered
                and self.outcome == "ok"
                and self.payload_bytes is not None
                and self.result_items is not None
            ):
                telemetry_registry().record_context_payload(
                    surface=self.surface,
                    layer=self.layer,
                    payload_bytes=self.payload_bytes,
                    result_items=self.result_items,
                )
        duration_ms = elapsed_ms(self.started_at)
        if self.surface == "rest":
            telemetry_registry().record_memory_operation(
                operation="context_pack",
                status=self.outcome,
                duration_ms=duration_ms,
                result_count=self.result_items if delivered and self.outcome == "ok" else None,
            )
        if self.tool is not None:
            telemetry_registry().record_mcp_tool_call(
                tool=self.tool,
                status=self.outcome,
                duration_ms=duration_ms,
            )
        if self.in_flight and self.tool is not None:
            telemetry_registry().adjust_mcp_tool_in_flight(tool=self.tool, delta=-1)
            self.in_flight = False

    def _finish_current_stage(self, status: ContextOutcome) -> None:
        telemetry_registry().record_context_stage(
            surface=self.surface,
            stage=self.current_stage,
            status=status,
            duration_ms=elapsed_ms(self.stage_started_at),
        )


class ContextTelemetryMiddleware:
    """Finish context and MCP metrics after the final ASGI response body."""

    def __init__(self, app: ASGIApp, *, surface: Literal["rest", "mcp"]) -> None:
        self.app = app
        self.surface = surface

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._should_track(scope):
            await self.app(scope, receive, send)
            return

        state = ContextRequestTelemetry(surface=self.surface)
        scope.setdefault("state", {})[_SCOPE_KEY] = state
        delivered = False

        async def send_with_telemetry(message: Message) -> None:
            nonlocal delivered
            final_body = False
            if message["type"] == "http.response.start":
                state.status_code = int(message["status"])
                if state.tracks_context:
                    state.begin_response(status=_http_outcome(state.status_code))
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                final_body = True
            await send(message)
            if final_body:
                delivered = True
                state.finish(status=_http_outcome(state.status_code), delivered=True)

        try:
            await self.app(scope, receive, send_with_telemetry)
        except BaseException as exc:
            state.finish(status=classify_context_exception(exc), delivered=delivered)
            raise
        finally:
            if not state.finished:
                state.finish(status=_http_outcome(state.status_code), delivered=delivered)

    def _should_track(self, scope: Scope) -> bool:
        if self.surface == "mcp":
            return scope.get("method") == "POST"
        return get_route_path(scope).rstrip("/") == "/context/pack"


def telemetry_from_scope(scope: Mapping[str, Any]) -> ContextRequestTelemetry | None:
    state = scope.get("state")
    if not isinstance(state, Mapping):
        return None
    telemetry = state.get(_SCOPE_KEY)
    return telemetry if isinstance(telemetry, ContextRequestTelemetry) else None


def current_context_telemetry() -> ContextRequestTelemetry | None:
    return _current_telemetry.get()


@contextmanager
def bind_context_telemetry(
    telemetry: ContextRequestTelemetry | None,
) -> Generator[ContextRequestTelemetry | None]:
    token = _current_telemetry.set(telemetry)
    try:
        yield telemetry
    finally:
        _current_telemetry.reset(token)
