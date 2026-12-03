"""Opt-in local diagnostics for context-oriented CLI commands."""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Literal, ParamSpec, TypeVar

import httpx

DiagnosticOutcome = Literal["ok", "error", "cancelled", "timeout"]
_entrypoint_started_at: float | None = None
_current: ContextVar[DiagnosticsRecorder | None] = ContextVar(
    "sibyl_cli_diagnostics",
    default=None,
)
P = ParamSpec("P")
R = TypeVar("R")


def set_entrypoint_started_at(started_at: float) -> None:
    global _entrypoint_started_at
    _entrypoint_started_at = started_at


def classify_exception(exc: BaseException) -> DiagnosticOutcome:
    if isinstance(exc, BaseExceptionGroup):
        statuses = [classify_exception(item) for item in exc.exceptions]
        if "cancelled" in statuses:
            return "cancelled"
        if "timeout" in statuses:
            return "timeout"
        return "error"
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    return "error"


@dataclass(slots=True)
class DiagnosticCall:
    stage: str
    operation: str
    attempt: int
    finished: bool = False
    started_at: float = field(default_factory=time.perf_counter)


@dataclass(slots=True)
class DiagnosticsRecorder:
    command: str
    started_at: float
    stages: list[dict[str, Any]] = field(default_factory=list)
    request_ids: list[str] = field(default_factory=list)
    attempts: dict[tuple[str, str], int] = field(default_factory=dict)
    outcome: DiagnosticOutcome = "ok"

    def begin(self, stage: str, operation: str) -> DiagnosticCall:
        key = (stage, operation)
        attempt = self.attempts.get(key, 0) + 1
        self.attempts[key] = attempt
        return DiagnosticCall(stage=stage, operation=operation, attempt=attempt)

    def finish(
        self,
        call: DiagnosticCall,
        *,
        outcome: DiagnosticOutcome,
        request_id: str | None = None,
        error: BaseException | None = None,
        error_category: str | None = None,
        api_error_code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        normalized_request_id = str(request_id).strip() if request_id else None
        stage: dict[str, Any] = {
            "stage": call.stage,
            "operation": call.operation,
            "attempt": call.attempt,
            "outcome": outcome,
            "duration_ms": _duration_ms(call.started_at),
        }
        if normalized_request_id:
            stage["request_id"] = normalized_request_id
            if normalized_request_id not in self.request_ids:
                self.request_ids.append(normalized_request_id)
        if outcome != "ok":
            stage["error"] = {
                key: value
                for key, value in {
                    "category": error_category or _error_category(outcome),
                    "type": type(error).__name__ if error is not None else "RemoteError",
                    "message": str(error) if error is not None else None,
                    "api_error_code": api_error_code,
                    "http_status": http_status,
                }.items()
                if value is not None
            }
        self.stages.append(stage)

    def emit(self) -> None:
        payload = {
            "schema_version": 1,
            "command": self.command,
            "outcome": self.outcome,
            "total_ms": _duration_ms(self.started_at),
            "request_ids": self.request_ids,
            "stages": self.stages,
        }
        sys.stderr.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")


def current_diagnostics() -> DiagnosticsRecorder | None:
    return _current.get()


@contextmanager
def diagnostics_session(command: str, *, enabled: bool) -> Generator[DiagnosticsRecorder | None]:
    if not enabled:
        yield None
        return

    recorder = DiagnosticsRecorder(
        command=command,
        started_at=_entrypoint_started_at or time.perf_counter(),
    )
    token = _current.set(recorder)
    try:
        yield recorder
    except BaseException as exc:
        exit_code = getattr(exc, "exit_code", None)
        if exit_code != 0:
            recorder.outcome = _failed_outcome(recorder, exc)
        raise
    finally:
        recorder.emit()
        _current.reset(token)


def diagnostics_command(
    command: str | Callable[[Mapping[str, Any]], str],
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Wrap a Typer runtime handler without changing its inspected signature."""

    def decorate(func: Callable[P, R]) -> Callable[P, R]:
        signature = inspect.signature(func)

        @wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            arguments = signature.bind_partial(*args, **kwargs).arguments
            ctx = arguments.get("ctx")
            enabled = bool(arguments.get("diagnostics", False))
            if ctx is not None and getattr(ctx, "invoked_subcommand", None) is not None:
                enabled = False
            command_name = command if isinstance(command, str) else command(arguments)
            with diagnostics_session(command_name, enabled=enabled):
                return func(*args, **kwargs)

        return wrapped

    return decorate


@contextmanager
def diagnostic_stage(stage: str, operation: str) -> Generator[None]:
    recorder = current_diagnostics()
    if recorder is None:
        yield
        return

    call = recorder.begin(stage, operation)
    try:
        yield
    except BaseException as exc:
        recorder.finish(call, outcome=classify_exception(exc), error=exc)
        raise
    else:
        recorder.finish(call, outcome="ok")


def begin_diagnostic_stage(stage: str, operation: str) -> DiagnosticCall | None:
    recorder = current_diagnostics()
    return recorder.begin(stage, operation) if recorder is not None else None


def finish_diagnostic_stage(
    call: DiagnosticCall | None,
    *,
    outcome: DiagnosticOutcome = "ok",
    error: BaseException | None = None,
) -> None:
    recorder = current_diagnostics()
    if recorder is None or call is None:
        return
    recorder.finish(call, outcome=outcome, error=error)


def begin_remote_call(operation: str) -> DiagnosticCall | None:
    recorder = current_diagnostics()
    return recorder.begin("remote_call", operation) if recorder is not None else None


def finish_remote_call(
    call: DiagnosticCall | None,
    *,
    outcome: DiagnosticOutcome,
    request_id: str | None = None,
    error: BaseException | None = None,
    error_category: str | None = None,
    api_error_code: str | None = None,
    http_status: int | None = None,
) -> None:
    recorder = current_diagnostics()
    if recorder is None or call is None or call.finished:
        return
    call.finished = True
    recorder.finish(
        call,
        outcome=outcome,
        request_id=request_id,
        error=error,
        error_category=error_category,
        api_error_code=api_error_code,
        http_status=http_status,
    )


def remote_operation(method: str, path: str) -> str:
    if path == "/context/pack":
        return "context_pack"
    if path == "/memory/raw/recall":
        return "raw_recall"
    if path == "/explore":
        return "accessible_projects"
    if path.startswith("/entities/"):
        return "project_detail"
    if path == "/auth/refresh":
        return "auth_refresh"
    return f"api_{method.lower()}"


def _failed_outcome(recorder: DiagnosticsRecorder, exc: BaseException) -> DiagnosticOutcome:
    exception_outcome = classify_exception(exc)
    if exception_outcome != "error":
        return exception_outcome
    for stage in reversed(recorder.stages):
        outcome = stage.get("outcome")
        if outcome in {"timeout", "cancelled"}:
            return outcome
    return "error"


def _error_category(outcome: DiagnosticOutcome) -> str:
    return {
        "cancelled": "cancelled",
        "timeout": "timeout",
        "error": "runtime",
        "ok": "none",
    }[outcome]


def _duration_ms(started_at: float) -> float:
    return round((time.perf_counter() - started_at) * 1000, 4)
