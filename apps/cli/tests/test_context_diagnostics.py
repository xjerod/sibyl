from __future__ import annotations

import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from sibyl_cli.client import SibylClient, SibylClientError
from sibyl_cli.diagnostics import (
    begin_remote_call,
    diagnostics_session,
    finish_remote_call,
)
from sibyl_cli.main import app


class _FakeClientContext:
    def __init__(self, client: MagicMock) -> None:
        self.client = client

    async def __aenter__(self) -> MagicMock:
        return self.client

    async def __aexit__(self, *_args: object) -> None:
        return None


def _pack() -> dict[str, object]:
    return {
        "goal": "ship",
        "intent": "build",
        "layer": "recall",
        "sections": [],
        "total_items": 0,
        "markdown": "# Ship\n",
    }


def _diagnostic_payload(stderr: str) -> dict[str, object]:
    lines = [line for line in stderr.splitlines() if line.startswith("{")]
    assert len(lines) == 1
    return json.loads(lines[0])


def _diagnostic_context_client() -> MagicMock:
    client = MagicMock()

    async def context_pack(**_kwargs: object) -> dict[str, object]:
        call = begin_remote_call("context_pack")
        finish_remote_call(call, outcome="ok", request_id="req_context")
        return _pack()

    client.context_pack = context_pack
    return client


@patch("sibyl_cli.context.resolve_project_from_cwd", return_value="project_123")
@patch("sibyl_cli.context.get_client")
def test_context_pack_diagnostics_are_stderr_only_and_schema_versioned(
    mock_get_client: MagicMock,
    _mock_resolve_project: MagicMock,
) -> None:
    mock_get_client.return_value = _FakeClientContext(_diagnostic_context_client())
    runner = CliRunner()

    plain = runner.invoke(app, ["config", "context", "pack", "ship", "--json"])
    diagnosed = runner.invoke(
        app,
        ["config", "context", "pack", "ship", "--json", "--diagnostics"],
    )

    assert plain.exit_code == diagnosed.exit_code == 0
    assert diagnosed.stdout == plain.stdout
    payload = _diagnostic_payload(diagnosed.stderr)
    assert payload["schema_version"] == 1
    assert payload["command"] == "context.pack"
    assert payload["outcome"] == "ok"
    assert payload["request_ids"] == ["req_context"]
    assert [stage["stage"] for stage in payload["stages"]] == [
        "local_resolution",
        "remote_call",
        "render",
    ]


@patch("sibyl_cli.context_quick.read_server_credentials", return_value={})
@patch("sibyl_cli.context_quick.resolve_project_from_cwd", return_value=None)
@patch("sibyl_cli.context_quick.get_effective_server_url", return_value="http://localhost:3334")
@patch("sibyl_cli.context_quick.resolve_effective_context", return_value=None)
def test_context_quick_diagnostics_remain_local(
    _mock_active: MagicMock,
    _mock_server: MagicMock,
    _mock_project: MagicMock,
    _mock_credentials: MagicMock,
) -> None:
    result = CliRunner().invoke(
        app,
        ["config", "context", "--quick", "--json", "--diagnostics"],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["project"] is None
    payload = _diagnostic_payload(result.stderr)
    assert payload["command"] == "context.quick"
    assert [stage["stage"] for stage in payload["stages"]] == [
        "local_resolution",
        "render",
    ]


@pytest.mark.parametrize(
    ("args", "command", "render_operation"),
    [
        (["brief", "ship", "--diagnostics"], "brief", "markdown"),
        (["context", "ship", "--diagnostics"], "context", "markdown"),
        (["recall", "ship", "--diagnostics"], "context", "markdown"),
        (["search", "ship", "--diagnostics"], "context", "markdown"),
    ],
)
@patch("sibyl_cli.recall.resolve_project_from_cwd", return_value="project_123")
@patch("sibyl_cli.recall.get_client")
def test_brief_context_and_aliases_emit_expected_diagnostics(
    mock_get_client: MagicMock,
    _mock_resolve_project: MagicMock,
    args: list[str],
    command: str,
    render_operation: str,
) -> None:
    mock_get_client.return_value = _FakeClientContext(_diagnostic_context_client())

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0
    payload = _diagnostic_payload(result.stderr)
    assert payload["command"] == command
    assert payload["request_ids"] == ["req_context"]
    assert payload["stages"][-1]["operation"] == render_operation


@patch("sibyl_cli.recall.resolve_project_from_cwd", return_value="project_123")
@patch("sibyl_cli.recall.get_client")
def test_raw_recall_diagnostics_use_distinct_operation(
    mock_get_client: MagicMock,
    _mock_resolve_project: MagicMock,
) -> None:
    client = MagicMock()

    async def recall_raw_memory(**_kwargs: object) -> dict[str, object]:
        call = begin_remote_call("raw_recall")
        finish_remote_call(call, outcome="ok", request_id="req_raw")
        return {"memories": []}

    client.recall_raw_memory = recall_raw_memory
    mock_get_client.return_value = _FakeClientContext(client)

    result = CliRunner().invoke(app, ["recall", "ship", "--raw", "--diagnostics"])

    assert result.exit_code == 0
    payload = _diagnostic_payload(result.stderr)
    assert payload["command"] == "context"
    remote_stage = next(stage for stage in payload["stages"] if stage["stage"] == "remote_call")
    assert remote_stage["operation"] == "raw_recall"
    assert payload["request_ids"] == ["req_raw"]


def test_usage_errors_do_not_emit_runtime_diagnostics() -> None:
    result = CliRunner().invoke(app, ["brief", "--diagnostics"])

    assert result.exit_code == 2
    assert "schema_version" not in result.stderr


@pytest.mark.asyncio
async def test_client_diagnostics_record_each_retry_and_success_request_id(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                401,
                json={"error": "authentication_required", "message": "expired"},
                headers={"X-Request-ID": "req_first"},
            )
        return httpx.Response(
            200,
            json=_pack(),
            headers={"X-Request-ID": "req_second"},
        )

    client = SibylClient(base_url="http://example.test/api", auth_token="token")
    client._client = httpx.AsyncClient(
        base_url="http://example.test/api",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(client, "_refresh_token", AsyncMock(return_value=(True, None)))

    with diagnostics_session("context.pack", enabled=True):
        await client.context_pack("ship")
    await client.close()

    payload = _diagnostic_payload(capsys.readouterr().err)
    stages = payload["stages"]
    assert [stage["attempt"] for stage in stages] == [1, 2]
    assert [stage["outcome"] for stage in stages] == ["error", "ok"]
    assert payload["request_ids"] == ["req_first", "req_second"]


@pytest.mark.asyncio
async def test_silent_local_relogin_records_login_and_organization_switch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    login_response = httpx.Response(
        200,
        json={"access_token": "personal"},
        headers={"X-Request-ID": "req_login"},
    )
    org_response = httpx.Response(
        200,
        json={
            "access_token": "renewed",
            "refresh_token": "rotated",
            "organization": {"slug": "synth-labs"},
        },
        headers={"X-Request-ID": "req_switch"},
    )
    http_client = AsyncMock()
    http_client.post.side_effect = [login_response, org_response]
    client_context = MagicMock()
    client_context.__aenter__ = AsyncMock(return_value=http_client)
    client_context.__aexit__ = AsyncMock(return_value=None)
    client = SibylClient(base_url="http://example.test/api", auth_token="token")
    client.credential_scope = "http://example.test/api:org:synth-labs"

    with (
        patch("sibyl_cli.client_auth.httpx.AsyncClient", return_value=client_context),
        patch("sibyl_cli.client_auth.set_tokens") as store_tokens,
        diagnostics_session("context.pack", enabled=True),
    ):
        success, failure = await client._silent_local_relogin(
            {"local_login_email": "agent@example.test", "local_login_password": "secret"}
        )

    assert success is True
    assert failure is None
    assert http_client.post.await_args_list[1].args == ("/orgs/synth-labs/switch",)
    assert http_client.post.await_args_list[1].kwargs["headers"] == {
        "Authorization": "Bearer personal"
    }
    assert store_tokens.call_args.kwargs["credential_scope"] == client.credential_scope
    assert store_tokens.call_args.args[1] == "renewed"
    payload = _diagnostic_payload(capsys.readouterr().err)
    assert payload["request_ids"] == ["req_login", "req_switch"]
    assert [stage["operation"] for stage in payload["stages"]] == [
        "auth_local_login",
        "auth_org_switch",
    ]
    assert [stage["outcome"] for stage in payload["stages"]] == ["ok", "ok"]
    assert "secret" not in json.dumps(payload)
    assert "personal" not in json.dumps(payload)
    assert "renewed" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_client_timeout_diagnostics_preserve_failed_top_level_outcome(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    client = SibylClient(base_url="http://example.test/api", auth_token="token")
    client._client = httpx.AsyncClient(
        base_url="http://example.test/api",
        transport=httpx.MockTransport(timeout),
    )

    with pytest.raises(SibylClientError), diagnostics_session("brief", enabled=True):
        await client.context_pack("ship")
    await client.close()

    payload = _diagnostic_payload(capsys.readouterr().err)
    assert payload["outcome"] == "timeout"
    assert payload["stages"][0]["outcome"] == "timeout"
    assert payload["stages"][0]["error"]["category"] == "timeout"


@pytest.mark.asyncio
async def test_auth_refresh_timeout_diagnostics_preserve_timeout_outcome(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SIBYL_AUTH_TOKEN", raising=False)
    http_client = AsyncMock()
    http_client.post.side_effect = httpx.ReadTimeout("slow refresh")
    client_context = MagicMock()
    client_context.__aenter__ = AsyncMock(return_value=http_client)
    client_context.__aexit__ = AsyncMock(return_value=None)

    with (
        patch("sibyl_cli.client._load_default_auth_token", return_value="old-access"),
        patch("sibyl_cli.client_auth.auth_file_lock", side_effect=lambda: nullcontext()),
        patch(
            "sibyl_cli.client_auth.read_server_credentials",
            return_value={
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "access_token_expires_at": 1,
            },
        ),
        patch("sibyl_cli.client_auth.get_refresh_token", return_value="old-refresh"),
        patch("sibyl_cli.client_transport.is_access_token_expired", return_value=True),
        patch("sibyl_cli.client_auth.httpx.AsyncClient", return_value=client_context),
    ):
        client = SibylClient(base_url="http://example.test/api")
        with pytest.raises(SibylClientError), diagnostics_session("brief", enabled=True):
            await client.context_pack("ship")

    payload = _diagnostic_payload(capsys.readouterr().err)
    assert payload["outcome"] == "timeout"
    assert payload["stages"][0]["operation"] == "auth_refresh"
    assert payload["stages"][0]["outcome"] == "timeout"
    assert payload["stages"][0]["error"]["category"] == "timeout"
