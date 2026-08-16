from __future__ import annotations

from sibyl_core.observability import TelemetryRegistry, safe_label


def test_api_request_metrics_include_summary_and_prometheus_output() -> None:
    registry = TelemetryRegistry(started_at=1.0)

    registry.record_api_request(
        method="get",
        route="/api/tasks/{task_id}",
        status_code=200,
        duration_ms=12.5,
    )
    registry.record_api_request(
        method="post",
        route="/api/tasks",
        status_code=503,
        duration_ms=25.0,
    )

    snapshot = registry.snapshot()
    api_summary = snapshot["summaries"]["api"]

    assert api_summary["count"] == 2
    assert api_summary["errors"] == 1
    assert api_summary["p95_ms"] > 0

    prometheus = registry.prometheus_text()
    assert "sibyl_api_requests_total" in prometheus
    assert 'route="/api/tasks/{task_id}"' in prometheus
    assert "sibyl_api_request_duration_ms{" in prometheus
    assert 'quantile="0.5"' in prometheus
    assert prometheus.count("# TYPE sibyl_api_requests_total counter") == 1


def test_surreal_query_metrics_do_not_expose_query_text_or_params() -> None:
    registry = TelemetryRegistry()

    registry.record_surreal_query(
        client="graph",
        database="graph",
        statement="select",
        query_hash="abc123",
        elapsed_ms=900.0,
        status="ok",
        slow=True,
    )

    payload = str(registry.snapshot())

    assert "abc123" in payload
    assert "SELECT" not in payload
    assert "secret" not in payload
    assert registry.snapshot()["summaries"]["surreal"]["slow"] == 1


def test_safe_label_bounds_cardinality_shape() -> None:
    assert (
        safe_label(" /api/memory/raw?token=secret value ") == "/api/memory/raw_token_secret_value"
    )
    assert len(safe_label("x" * 500)) == 120


def test_context_metrics_expose_bounded_labels_summaries_and_atomic_gauge() -> None:
    registry = TelemetryRegistry()

    assert registry.adjust_mcp_tool_in_flight(tool="context", delta=1) == 1
    assert registry.adjust_mcp_tool_in_flight(tool="context", delta=-1) == 0
    assert registry.adjust_mcp_tool_in_flight(tool="not-registered", delta=-1) == 0
    registry.record_mcp_tool_call(tool="context", status="timeout", duration_ms=12.5)
    registry.record_mcp_tool_call(tool="expand_neighbors", status="ok", duration_ms=2)
    registry.record_mcp_tool_call(tool="fetch_slice", status="ok", duration_ms=3)
    registry.record_context_stage(
        surface="rest",
        stage="compile",
        status="ok",
        duration_ms=4.25,
    )
    registry.record_context_payload(
        surface="mcp",
        layer="wake",
        payload_bytes=128,
        result_items=3,
    )

    prometheus = registry.prometheus_text()

    assert "# TYPE sibyl_mcp_tool_calls_total counter" in prometheus
    assert 'sibyl_mcp_tool_calls_total{status="timeout",tool="context"} 1' in prometheus
    assert 'sibyl_mcp_tool_calls_total{status="ok",tool="expand_neighbors"} 1' in prometheus
    assert 'sibyl_mcp_tool_calls_total{status="ok",tool="fetch_slice"} 1' in prometheus
    assert "# TYPE sibyl_mcp_tool_duration_ms summary" in prometheus
    assert 'sibyl_mcp_tool_duration_ms_count{status="timeout",tool="context"} 1' in prometheus
    assert 'sibyl_mcp_tool_duration_ms_sum{status="timeout",tool="context"} 12.5' in prometheus
    assert (
        'sibyl_mcp_tool_duration_ms{status="timeout",tool="context",quantile="0.95"} 12.5'
        in prometheus
    )
    assert 'sibyl_mcp_tool_in_flight{tool="context"} 0' in prometheus
    assert 'sibyl_mcp_tool_in_flight{tool="unknown"} 0' in prometheus
    assert (
        'sibyl_context_stage_duration_ms_count{stage="compile",status="ok",surface="rest"} 1'
        in prometheus
    )
    assert 'sibyl_context_payload_bytes_sum{layer="wake",surface="mcp"} 128' in prometheus
    assert 'sibyl_context_result_items_sum{layer="wake",surface="mcp"} 3' in prometheus

    registry.reset()
    assert "sibyl_mcp_tool_in_flight" not in registry.prometheus_text()


def test_context_metric_labels_fall_back_to_reviewed_values() -> None:
    registry = TelemetryRegistry()

    registry.record_mcp_tool_call(tool="dynamic-user-tool", status="unexpected", duration_ms=1)
    registry.record_context_stage(
        surface="dynamic-surface",
        stage="dynamic-stage",
        status="unexpected",
        duration_ms=1,
    )
    registry.record_context_payload(
        surface="dynamic-surface",
        layer="dynamic-layer",
        payload_bytes=1,
        result_items=1,
    )

    prometheus = registry.prometheus_text()
    assert 'status="error",tool="unknown"' in prometheus
    assert 'stage="response",status="error",surface="mcp"' in prometheus
    assert 'layer="recall",surface="mcp"' in prometheus
    assert "dynamic" not in prometheus
