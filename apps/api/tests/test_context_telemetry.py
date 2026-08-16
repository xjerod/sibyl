from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from mcp import Client
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from starlette.types import Message, Receive, Scope, Send

from sibyl.context_telemetry import (
    ContextTelemetryMiddleware,
    bind_context_telemetry,
    current_context_telemetry,
    telemetry_from_scope,
)
from sibyl.main import create_combined_app
from sibyl.mcp_tools.context import McpContext
from sibyl.mcp_tools.retrieval import compile_context_pack
from sibyl.server import TelemetryMCPServer
from sibyl_core.models.context import ContextIntent, ContextLayer, ContextPack
from sibyl_core.observability import telemetry_registry


@pytest.fixture(autouse=True)
def reset_telemetry() -> Iterator[None]:
    telemetry_registry().reset()
    yield
    telemetry_registry().reset()


async def _receive() -> Message:
    return {"type": "http.disconnect"}


def _scope(path: str) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "state": {},
    }


async def _run(
    app: Callable[[Scope, Receive, Send], AsyncIterator[None] | None],
    *,
    surface: str,
    path: str,
) -> list[Message]:
    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    middleware = ContextTelemetryMiddleware(app, surface=surface)  # type: ignore[arg-type]
    await middleware(_scope(path), _receive, send)
    return messages


@pytest.mark.asyncio
async def test_rest_context_records_five_stages_payload_and_final_body_total() -> None:
    observed_before_final_body: list[str] = []

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        telemetry = telemetry_from_scope(scope)
        assert telemetry is not None
        telemetry.transition("compile")
        telemetry.transition("render")
        telemetry.transition("audit")
        telemetry.set_payload({"total_items": 2}, layer="wake", result_items=2)
        telemetry.transition("response")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"partial", "more_body": True})
        observed_before_final_body.append(telemetry_registry().prometheus_text())
        await send({"type": "http.response.body", "body": b"done"})

    await _run(app, surface="rest", path="/context/pack")

    assert "sibyl_memory_operations_total" not in observed_before_final_body[0]
    prometheus = telemetry_registry().prometheus_text()
    for stage in ("authorization", "compile", "render", "audit", "response"):
        assert f'stage="{stage}",status="ok",surface="rest"' in prometheus
    assert 'sibyl_context_payload_bytes_sum{layer="wake",surface="rest"} 17' in prometheus
    assert 'sibyl_context_result_items_sum{layer="wake",surface="rest"} 2' in prometheus
    assert 'operation="context_pack",status="ok"' in prometheus
    assert prometheus.count('sibyl_memory_operations_total{operation="context_pack"') == 1


@pytest.mark.asyncio
async def test_combined_app_tracks_mounted_rest_context_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def rest_app(scope: Scope, _receive: Receive, send: Send) -> None:
        telemetry = telemetry_from_scope(scope)
        if scope["path"].endswith("/context/pack"):
            assert telemetry is not None
            telemetry.transition("compile")
            telemetry.transition("render")
            telemetry.transition("audit")
            telemetry.set_payload({"total_items": 1}, layer="recall", result_items=1)
            telemetry.transition("response")
        else:
            assert telemetry is None
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def mcp_app(_scope: Scope, _receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 404, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mcp = SimpleNamespace(streamable_http_app=lambda **_kwargs: mcp_app)
    monkeypatch.setattr("sibyl.api.app.create_api_app", lambda: rest_app)
    monkeypatch.setattr("sibyl.server.create_mcp_server", lambda **_kwargs: mcp)
    app = create_combined_app()
    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    await app(_scope("/api/context/pack"), _receive, send)

    prometheus = telemetry_registry().prometheus_text()
    assert 'stage="compile",status="ok",surface="rest"' in prometheus
    assert 'sibyl_context_result_items_sum{layer="recall",surface="rest"} 1' in prometheus
    assert 'operation="context_pack",status="ok"' in prometheus

    telemetry_registry().reset()
    await app(_scope("/api/health"), _receive, send)
    assert "sibyl_memory_operations_total" not in telemetry_registry().prometheus_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (RuntimeError("failed"), "error"),
        (TimeoutError("slow"), "timeout"),
        (asyncio.CancelledError(), "cancelled"),
    ],
)
async def test_mcp_tool_failures_are_distinguished_and_clear_in_flight(
    exc: BaseException,
    status: str,
) -> None:
    async def app(scope: Scope, _receive: Receive, _send: Send) -> None:
        telemetry = telemetry_from_scope(scope)
        assert telemetry is not None
        telemetry.activate_mcp_tool("context", {"layer": "deep_search"})
        raise exc

    with pytest.raises(type(exc)):
        await _run(app, surface="mcp", path="/mcp")

    prometheus = telemetry_registry().prometheus_text()
    assert f'sibyl_mcp_tool_calls_total{{status="{status}",tool="context"}} 1' in prometheus
    assert 'sibyl_mcp_tool_in_flight{tool="context"} 0' in prometheus
    assert f'stage="authorization",status="{status}",surface="mcp"' in prometheus
    assert f'stage="response",status="{status}",surface="mcp"' in prometheus


@pytest.mark.asyncio
async def test_mcp_unknown_tool_is_bounded_and_non_tool_messages_are_skipped() -> None:
    async def unknown_app(scope: Scope, _receive: Receive, send: Send) -> None:
        telemetry = telemetry_from_scope(scope)
        assert telemetry is not None
        telemetry.activate_mcp_tool("extension_from_user", {})
        telemetry.record_outcome("error")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    await _run(unknown_app, surface="mcp", path="/mcp")
    prometheus = telemetry_registry().prometheus_text()
    assert 'sibyl_mcp_tool_calls_total{status="error",tool="unknown"} 1' in prometheus
    assert "extension_from_user" not in prometheus

    telemetry_registry().reset()

    async def notification_app(_scope: Scope, _receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    await _run(notification_app, surface="mcp", path="/mcp")
    assert "sibyl_mcp_tool_calls_total" not in telemetry_registry().prometheus_text()


@pytest.mark.asyncio
async def test_mcp_sdk_boundary_activates_and_binds_authenticated_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        telemetry = telemetry_from_scope(scope)
        assert telemetry is not None
        request = SimpleNamespace(scope=scope)
        context = SimpleNamespace(request_context=SimpleNamespace(request=request))
        server = object.__new__(TelemetryMCPServer)

        async def call_tool(
            _self: MCPServer,
            name: str,
            arguments: dict[str, object],
            passed_context: object,
        ) -> dict[str, object]:
            assert passed_context is context
            assert name == "search"
            assert arguments == {"query": "telemetry"}
            assert current_context_telemetry() is telemetry
            return {"result": []}

        monkeypatch.setattr(MCPServer, "call_tool", call_tool)
        await server.call_tool("search", {"query": "telemetry"}, context)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    await _run(app, surface="mcp", path="/mcp")

    prometheus = telemetry_registry().prometheus_text()
    assert 'sibyl_mcp_tool_calls_total{status="ok",tool="search"} 1' in prometheus
    assert 'sibyl_mcp_tool_in_flight{tool="search"} 0' in prometheus


@pytest.mark.asyncio
@pytest.mark.parametrize("with_context", [False, True])
async def test_direct_sdk_tool_calls_without_http_request_do_not_emit_metrics(
    with_context: bool,
) -> None:
    server = TelemetryMCPServer("telemetry-test")

    @server.tool()
    async def search(query: str) -> dict[str, str]:
        assert current_context_telemetry() is None
        return {"query": query}

    context = Context(mcp_server=server) if with_context else None
    result = await server.call_tool("search", {"query": "test"}, context)
    assert not result.is_error
    assert "sibyl_mcp_tool_calls_total" not in telemetry_registry().prometheus_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize(
    ("failure", "outcome"),
    [(None, "ok"), (TimeoutError("slow"), "timeout"), (ValueError("denied"), "error")],
)
async def test_sdk_stateful_http_dispatch_records_tool_outcome_after_final_response(
    failure: Exception | None,
    outcome: str,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = TelemetryMCPServer("telemetry-test")

    @server.tool()
    async def context(goal: str) -> dict[str, object]:
        telemetry = current_context_telemetry()
        assert telemetry is not None
        if failure is not None:
            raise failure
        telemetry.transition("compile")
        telemetry.transition("render")
        telemetry.transition("audit")
        payload = {"goal": goal, "total_items": 0}
        telemetry.set_payload(payload, layer="wake", result_items=0)
        return payload

    app = ContextTelemetryMiddleware(
        server.streamable_http_app(host="testserver", stateless_http=False),
        surface="mcp",
    )
    http_client = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    )
    monkeypatch.setattr("mcp.client.streamable_http.create_mcp_http_client", lambda: http_client)
    async with (
        server.session_manager.run(),
        Client("http://testserver/mcp", mode=mode) as client,
    ):
        await client.list_tools()
        assert "sibyl_mcp_tool_calls_total" not in telemetry_registry().prometheus_text()
        result = await client.call_tool("context", {"goal": "ship"})
        assert result.is_error is (failure is not None)

    prometheus = telemetry_registry().prometheus_text()
    assert f'sibyl_mcp_tool_calls_total{{status="{outcome}",tool="context"}} 1' in prometheus
    assert 'sibyl_mcp_tool_in_flight{tool="context"} 0' in prometheus
    assert ("sibyl_context_payload_bytes_sum" in prometheus) is (failure is None)
    assert f'stage="response",status="{outcome}",surface="mcp"' in prometheus


@pytest.mark.asyncio
async def test_mcp_context_compiler_preserves_render_receipt_and_records_stages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = McpContext(org_id="org-test", user_id="user-test", scopes=["mcp"])
    pack = ContextPack(
        goal="ship",
        intent=ContextIntent.BUILD,
        query="ship",
        domain=None,
        project="project-test",
        sections=[],
        total_items=0,
        layer=ContextLayer.WAKE,
    )
    compile_context = AsyncMock(return_value=pack)
    monkeypatch.setattr("sibyl.mcp_tools.context.require_context", AsyncMock(return_value=ctx))
    monkeypatch.setattr(
        "sibyl.mcp_tools.context.resolve_project_scope",
        AsyncMock(return_value={"project-test"}),
    )
    monkeypatch.setattr("sibyl_core.tools.core.compile_context", compile_context)
    audit = AsyncMock()
    monkeypatch.setattr("sibyl.mcp_tools.retrieval.log_context_pack_audit", audit)

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        telemetry = telemetry_from_scope(scope)
        assert telemetry is not None
        telemetry.activate_mcp_tool("context", {"layer": "wake"})
        with bind_context_telemetry(telemetry):
            result = await compile_context_pack(
                goal="ship",
                intent="build",
                layer="wake",
                domain=None,
                project="project-test",
                agent_id=None,
                limit=8,
                include_related=False,
                related_limit=0,
            )
        assert result["render_receipt"]["schema_version"] == "sibyl-context-render-v2"
        assert result["markdown"].startswith("# Sibyl Context Pack")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    await _run(app, surface="mcp", path="/mcp")
    assert compile_context.await_args.kwargs["accessible_projects"] == {"project-test"}
    audit.assert_awaited_once()
    for stage in ("authorization", "compile", "render", "audit", "response"):
        assert (
            f'stage="{stage}",status="ok",surface="mcp"' in telemetry_registry().prometheus_text()
        )
