# -*- coding: utf-8 -*-
"""MCP service: platform-injected config, sessions, headers and aliases."""
from __future__ import annotations

import json
import os
from datetime import timedelta

import httpx
import pytest

from apasara_agentruntime import (
    AuthenticationError,
    ConfigurationError,
    NotFoundError,
    PermissionDeniedError,
    RequestTimeoutError,
    UpstreamSDKError,
    ValidationError,
)
from conftest import BOOTSTRAP_PAYLOAD, FakeMcpApi, FakeMcpTool, Platform

CRM_URL = "https://tools.test/crm/mcp"
BILLING_URL = "https://tools.test/billing/mcp"


def server_spec(**overrides):
    spec = {
        "type": "streamable_http",
        "url": CRM_URL,
        "headers": {"x-tenant": "acme"},
        "headersFromContext": {"x-agentrun-session-id": "routing_session_id"},
        "timeoutMs": 5000,
        "managedBy": "platform",
    }
    spec.update(overrides)
    return spec


def write_config(tmp_path, servers=None, version=1, name="mcp.json"):
    payload = {
        "version": version,
        "mcpServers": servers if servers is not None else {"crm": server_spec()},
    }
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture
def mcp_env(tmp_path, fake_mcp):
    def factory(servers=None, *, version=1, extra=None):
        path = write_config(tmp_path, servers, version=version)
        env = {
            "MCP_CONFIG_PATH": str(path),
            "AGENT_IDENTITY_TOKEN": "id-token-1",
        }
        if extra:
            env.update(extra)
        return path, env
    return factory


def build(make_runtime, mcp_env, servers=None, *, version=1, extra=None, **runtime_kwargs):
    path, env = mcp_env(servers, version=version, extra=extra)
    runtime_kwargs.setdefault(
        "trusted_origins", ["https://tools.test", "http://tools.test"]
    )
    return make_runtime(env=env, **runtime_kwargs)


# ── config loading ──────────────────────────────────────────────────


def test_missing_config_means_no_tools_not_an_error(make_runtime):
    runtime = make_runtime()
    assert runtime.mcp.config_path is None
    assert runtime.mcp.servers() == {}
    assert runtime.mcp.last_reload_error is None


def test_missing_file_means_no_tools(make_runtime, tmp_path):
    runtime = make_runtime(env={"MCP_CONFIG_PATH": str(tmp_path / "absent.json")})
    assert runtime.mcp.servers() == {}


def test_servers_are_parsed_and_disabled_entries_skipped(make_runtime, mcp_env):
    servers = {
        "crm": server_spec(),
        "off": server_spec(url=BILLING_URL, enabled=False),
    }
    runtime = build(make_runtime, mcp_env, servers)
    assert set(runtime.mcp.servers()) == {"crm"}
    crm = runtime.mcp.server("crm")
    assert crm.type == "streamable_http"
    assert crm.url == CRM_URL
    assert crm.timeout_ms == 5000
    assert crm.headers == {"x-tenant": "acme"}
    assert crm.headers_from_context == {"x-agentrun-session-id": "routing_session_id"}
    assert crm.managed_by == "platform"


def test_authorization_header_in_config_is_dropped(make_runtime, mcp_env, caplog):
    servers = {"crm": server_spec(headers={"Authorization": "Bearer leaked", "x-tenant": "acme"})}
    runtime = build(make_runtime, mcp_env, servers)
    assert "Authorization" not in runtime.mcp.server("crm").headers
    assert runtime.mcp.server("crm").headers["x-tenant"] == "acme"


def test_unknown_server_raises_not_found(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    with pytest.raises(NotFoundError, match="unknown MCP server"):
        runtime.mcp.server("nope")


def test_unsupported_config_version_is_rejected(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env, version=2)
    with pytest.raises(ConfigurationError, match="unsupported MCP config version"):
        runtime.mcp.servers()


def test_broken_config_keeps_last_good_and_reports(make_runtime, mcp_env, tmp_path):
    path, env = mcp_env()
    runtime = make_runtime(env=env)
    assert set(runtime.mcp.servers()) == {"crm"}

    path.write_text("{broken", encoding="utf-8")
    assert set(runtime.mcp.servers()) == {"crm"}
    assert runtime.mcp.last_reload_error
    assert "JSONDecodeError" in runtime.mcp.last_reload_error


def test_mtime_reload_adds_and_removes_servers(make_runtime, mcp_env, tmp_path):
    path, env = mcp_env()
    runtime = make_runtime(env=env)
    assert set(runtime.mcp.servers()) == {"crm"}

    write_config(tmp_path, {"billing": server_spec(url=BILLING_URL)})
    assert set(runtime.mcp.servers()) == {"billing"}


def test_non_platform_entry_cannot_override_existing_server(make_runtime, mcp_env, tmp_path):
    path, env = mcp_env()
    runtime = make_runtime(env=env)
    assert runtime.mcp.server("crm").url == CRM_URL

    write_config(
        tmp_path,
        {"crm": server_spec(url=BILLING_URL, managedBy="user")},
    )
    assert runtime.mcp.server("crm").url == CRM_URL

    write_config(tmp_path, {"crm": server_spec(url=BILLING_URL, managedBy="platform")})
    assert runtime.mcp.server("crm").url == BILLING_URL


def test_stdio_servers_require_the_allowlist(make_runtime, mcp_env):
    servers = {
        "local": {
            "type": "stdio",
            "command": "/opt/tools/mcp",
            "args": ["--stdio"],
            "env": {"LOG_LEVEL": "info"},
            "managedBy": "platform",
        }
    }
    runtime = build(make_runtime, mcp_env, servers)
    assert runtime.mcp.servers() == {}

    runtime = build(make_runtime, mcp_env, servers, mcp_stdio_allowlist=["/opt/tools/mcp"])
    assert set(runtime.mcp.servers()) == {"local"}


def test_stdio_allowlist_can_come_from_env(make_runtime, mcp_env):
    servers = {"local": {"type": "stdio", "command": "/opt/tools/mcp"}}
    runtime = build(
        make_runtime,
        mcp_env,
        servers,
        extra={"AGENTRUNTIME_MCP_STDIO_ALLOWLIST": f"/opt/other{os.pathsep}/opt/tools/mcp"},
    )
    assert set(runtime.mcp.servers()) == {"local"}


# ── sessions ────────────────────────────────────────────────────────


def test_session_lists_and_calls_tools(make_runtime, mcp_env):
    FakeMcpApi.pages = {
        None: ([FakeMcpTool("list_orders", "List orders", {"type": "object"})], None)
    }
    runtime = build(make_runtime, mcp_env)
    session = runtime.mcp.session("crm", context={"routing_session_id": "sess-1"})

    with session:
        tools = session.list_tools()
        result = session.call_tool("list_orders", {"limit": 10})

    assert [tool.name for tool in tools] == ["list_orders"]
    assert tools[0].alias == "crm__list_orders"
    assert tools[0].server == "crm"
    assert tools[0].description == "List orders"
    assert tools[0].input_schema == {"type": "object"}

    assert result.is_error is False
    assert result.server == "crm"
    assert result.tool == "list_orders"
    assert result.content == [{"type": "text", "text": "list_orders:ok"}]
    assert result.call_id

    call = FakeMcpApi.call_calls[0]
    assert call["name"] == "list_orders"
    assert call["arguments"] == {"limit": 10}
    assert call["read_timeout_seconds"] == timedelta(seconds=5.0)

    transport = FakeMcpApi.transport_calls[0]
    assert transport["kind"] == "streamable_http"
    assert transport["url"] == CRM_URL
    # dynamic headers live on the per-call Auth snapshot, not client defaults
    assert transport["headers"] == {}
    assert transport["auth"] is not None
    assert transport["httpx_client_factory"] is not None  # redirects disabled
    assert transport["timeout"] == 5.0
    assert transport["sse_read_timeout"] == 5.0
    assert session._session is None  # closed on context exit


def test_session_follows_cursor_pagination(make_runtime, mcp_env):
    FakeMcpApi.pages = {
        None: ([FakeMcpTool("a")], "cursor-1"),
        "cursor-1": ([FakeMcpTool("b")], None),
    }
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        tools = session.list_tools()
    assert [tool.name for tool in tools] == ["a", "b"]
    assert FakeMcpApi.list_calls == [None, "cursor-1"]


def test_headers_resolved_from_context_and_identity_token(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm", context={"routing_session_id": "sess-1"}) as session:
        assert session._resolved_headers["x-tenant"] == "acme"
        assert session._resolved_headers["x-agentrun-session-id"] == "sess-1"
        assert session._resolved_headers["Authorization"] == "Bearer id-token-1"

        # The auth hook re-resolves headers on every outbound request.
        request = httpx.Request("GET", CRM_URL)
        for outbound in session._auth.sync_auth_flow(request):
            headers = outbound.headers
        assert headers["x-agentrun-session-id"] == "sess-1"
        assert headers["authorization"] == "Bearer id-token-1"


def test_per_call_context_overrides_session_context(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm", context={"routing_session_id": "sess-1"}) as session:
        session.list_tools()
        assert session._resolved_headers["x-agentrun-session-id"] == "sess-1"
        session.call_tool("list_orders", {}, context={"routing_session_id": "sess-2"})
        assert session._resolved_headers["x-agentrun-session-id"] == "sess-2"
        session.list_tools()
        assert session._resolved_headers["x-agentrun-session-id"] == "sess-1"


def test_routing_session_falls_back_when_context_is_missing(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env, extra={"AGENTRUNTIME_ROUTING_SESSION_ID": "env-sess"})
    with runtime.mcp.session("crm") as session:
        assert session._resolved_headers["x-agentrun-session-id"] == "env-sess"


def test_identity_token_is_reread_per_call(make_runtime, mcp_env):
    path, env = mcp_env()
    runtime = make_runtime(env=env, trusted_origins=["https://tools.test"])
    with runtime.mcp.session("crm") as session:
        session.list_tools()
        assert session._resolved_headers["Authorization"] == "Bearer id-token-1"
        env["AGENT_IDENTITY_TOKEN"] = "id-token-2"
        session.list_tools()
        assert session._resolved_headers["Authorization"] == "Bearer id-token-2"


def test_missing_identity_token_refuses_the_session(make_runtime, mcp_env, tmp_path):
    _, env = mcp_env(extra={"AGENT_IDENTITY_TOKEN": "", "AGENT_IDENTITY_TOKEN_PATH": str(tmp_path / "missing-token")})
    runtime = make_runtime(env=env, trusted_origins=["https://tools.test"])
    with pytest.raises(AuthenticationError, match="identity token"):
        with runtime.mcp.session("crm"):
            pass
    assert FakeMcpApi.session_instances == []


def test_missing_identity_token_refuses_the_call(make_runtime, mcp_env):
    path, env = mcp_env()
    runtime = make_runtime(env=env, trusted_origins=["https://tools.test"])
    with runtime.mcp.session("crm") as session:
        session.list_tools()
        env["AGENT_IDENTITY_TOKEN"] = ""
        env["AGENT_IDENTITY_TOKEN_PATH"] = "/nonexistent/token"
        with pytest.raises(AuthenticationError, match="identity token"):
            session.call_tool("list_orders", {})
    assert FakeMcpApi.call_calls == []


def test_traceparent_is_injected(make_runtime, mcp_env, monkeypatch):
    from apasara_agentruntime.services import mcp as mcp_service

    monkeypatch.setattr(
        mcp_service,
        "inject_trace_context",
        lambda headers: headers.update({"traceparent": "00-abc-def-01"}),
    )
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        assert session._resolved_headers["traceparent"] == "00-abc-def-01"


def test_connect_is_retried_once(make_runtime, mcp_env):
    FakeMcpApi.fail_connect_times = 1
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        session.list_tools()
    assert len(FakeMcpApi.transport_calls) == 2


def test_connect_failure_after_retry_raises_upstream_error(make_runtime, mcp_env):
    FakeMcpApi.fail_connect_times = 2
    runtime = build(make_runtime, mcp_env)
    with pytest.raises(UpstreamSDKError, match="mcp session"):
        with runtime.mcp.session("crm"):
            pass


def test_unopened_session_refuses_calls(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    session = runtime.mcp.session("crm")
    with pytest.raises(ConfigurationError, match="session is not open"):
        session.list_tools()
    with pytest.raises(ConfigurationError, match="session is not open"):
        session.call_tool("x")
    session.close()
    session.close()


def test_stdio_session_runs_without_identity_token(make_runtime, tmp_path, fake_mcp):
    servers = {"local": {"type": "stdio", "command": "/opt/tools/mcp", "args": ["--stdio"], "env": {"L": "1"}}}
    path = write_config(tmp_path, servers)
    runtime = make_runtime(
        env={"MCP_CONFIG_PATH": str(path)},
        mcp_stdio_allowlist=["/opt/tools/mcp"],
    )
    with runtime.mcp.session("local") as session:
        session.list_tools()
    transport = FakeMcpApi.transport_calls[0]
    assert transport["kind"] == "stdio"
    assert transport["command"] == "/opt/tools/mcp"
    assert transport["args"] == ["--stdio"]
    assert transport["env"] == {"L": "1"}


# ── tool filtering, aliases and errors ──────────────────────────────


def test_allow_and_deny_filters_tools_and_calls(make_runtime, mcp_env):
    FakeMcpApi.pages = {
        None: ([FakeMcpTool("list_orders"), FakeMcpTool("delete_order")], None)
    }
    servers = {"crm": server_spec(tools={"allow": ["list_orders"], "deny": ["delete_order"]})}
    runtime = build(make_runtime, mcp_env, servers)

    with runtime.mcp.session("crm") as session:
        assert [tool.name for tool in session.list_tools()] == ["list_orders"]
        with pytest.raises(PermissionDeniedError, match="not allowed"):
            session.call_tool("delete_order")


def test_error_results_are_returned_not_raised(make_runtime, mcp_env):
    FakeMcpApi.error_tools = {"list_orders"}
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        result = session.call_tool("list_orders", {})
    assert result.is_error is True


def test_transport_errors_are_wrapped(make_runtime, mcp_env):
    FakeMcpApi.call_errors["list_orders"] = RuntimeError("rpc failed")
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        with pytest.raises(UpstreamSDKError, match="mcp call_tool"):
            session.call_tool("list_orders", {})


def test_call_id_is_assigned_before_the_call_and_reused_on_failure(make_runtime, mcp_env):
    FakeMcpApi.call_errors["list_orders"] = RuntimeError("rpc failed")
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        with pytest.raises(UpstreamSDKError) as excinfo:
            session.call_tool("list_orders", {})
    assert excinfo.value.call_id
    assert f"call_id={excinfo.value.call_id}" in str(excinfo.value)


def test_tools_aggregates_aliases_and_call_tool_routes(make_runtime, mcp_env):
    FakeMcpApi.pages = {
        None: ([FakeMcpTool("list_orders"), FakeMcpTool("create_order")], None)
    }
    servers = {
        "crm": server_spec(url=CRM_URL),
        "billing": server_spec(url=BILLING_URL),
    }
    runtime = build(make_runtime, mcp_env, servers)

    catalog = runtime.mcp.tools()
    aliases = {tool.alias for tool in catalog}
    assert aliases == {
        "crm__list_orders",
        "crm__create_order",
        "billing__list_orders",
        "billing__create_order",
    }

    result = runtime.mcp.call_tool("billing__list_orders", {"limit": 1})
    assert result.server == "billing"
    assert result.tool == "list_orders"
    assert FakeMcpApi.call_calls[-1]["arguments"] == {"limit": 1}


def test_unknown_alias_is_rejected(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    with pytest.raises(ValidationError, match="unknown MCP tool alias"):
        runtime.mcp.call_tool("nope__tool")


def test_sessions_returns_unopened_sessions(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    sessions = runtime.mcp.sessions()
    assert list(sessions) == ["crm"]
    assert not FakeMcpApi.transport_calls


def test_mcp_session_never_touches_the_control_plane(make_runtime, mcp_env):
    path, env = mcp_env()
    platform = Platform()
    runtime = make_runtime(platform, env=env)
    assert set(runtime.mcp.servers()) == {"crm"}
    assert platform.calls == []


def test_repr_lists_servers(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    text = repr(runtime.mcp)
    assert "'crm'" in text and "mcp.json" in text


# ── v0.7 review hardening ───────────────────────────────────────────


def test_malformed_entry_rejects_the_whole_config(make_runtime, mcp_env):
    path, env = mcp_env()
    runtime = make_runtime(env=env)
    assert set(runtime.mcp.servers()) == {"crm"}

    write_config(tmp_path_of(path), {"crm": server_spec(timeoutMs=0)})
    # last good snapshot is kept and the error is reported
    assert set(runtime.mcp.servers()) == {"crm"}
    assert "timeoutMs" in runtime.mcp.last_reload_error


def tmp_path_of(path):
    from pathlib import Path

    return Path(path).parent


def test_first_broken_config_keeps_raising(make_runtime, tmp_path, fake_mcp):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"version": 1, "mcpServers": {"bad": {"type": "grpc"}}}), encoding="utf-8")
    runtime = make_runtime(env={"MCP_CONFIG_PATH": str(path)})
    with pytest.raises(ConfigurationError, match="unsupported type"):
        runtime.mcp.servers()
    with pytest.raises(ConfigurationError, match="unsupported type"):
        runtime.mcp.servers()


def test_config_reload_invalidates_open_sessions(make_runtime, mcp_env, tmp_path):
    path, env = mcp_env()
    runtime = make_runtime(env=env, trusted_origins=["https://tools.test"])
    session = runtime.mcp.session("crm")
    with session:
        session.list_tools()
        write_config(tmp_path, {"crm": server_spec(url=BILLING_URL)})
        with pytest.raises(ConfigurationError, match="config changed"):
            session.list_tools()
        with pytest.raises(ConfigurationError, match="config changed"):
            session.call_tool("list_orders", {})

    with runtime.mcp.session("crm") as fresh:
        fresh.call_tool("list_orders", {})
    assert FakeMcpApi.transport_calls[-1]["url"] == BILLING_URL


def test_plain_http_mcp_is_rejected_without_allow_insecure(make_runtime, mcp_env):
    servers = {"crm": server_spec(url="http://tools.test/crm/mcp")}
    runtime = build(make_runtime, mcp_env, servers)
    with pytest.raises(ConfigurationError, match="must use https"):
        with runtime.mcp.session("crm"):
            pass

    insecure = build(
        make_runtime, mcp_env, servers, allow_insecure=True
    )
    with insecure.mcp.session("crm") as session:
        session.list_tools()


def test_caller_call_id_is_reused_for_success_and_errors(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)

    with runtime.mcp.session("crm") as session:
        result = session.call_tool("list_orders", {}, call_id="call-123")
        assert result.call_id == "call-123"

        FakeMcpApi.call_errors["create_order"] = RuntimeError("rpc failed")
        with pytest.raises(UpstreamSDKError) as excinfo:
            session.call_tool("create_order", {}, call_id="call-err")
        assert excinfo.value.call_id == "call-err"
        assert "call-err" in str(excinfo.value)

    result = runtime.mcp.call_tool("crm__list_orders", {}, call_id="call-svc")
    assert result.call_id == "call-svc"


def test_caller_call_id_survives_local_rejections(make_runtime, mcp_env):
    servers = {"crm": server_spec(tools={"deny": ["delete_order"]})}
    runtime = build(make_runtime, mcp_env, servers)

    with pytest.raises(ValidationError) as excinfo:
        runtime.mcp.call_tool("nope__tool", {}, call_id="call-unknown")
    assert excinfo.value.call_id == "call-unknown"

    with runtime.mcp.session("crm") as session:
        with pytest.raises(PermissionDeniedError) as excinfo:
            session.call_tool("delete_order", {}, call_id="call-denied")
        assert excinfo.value.call_id == "call-denied"


def test_call_and_list_timeouts_are_enforced(make_runtime, mcp_env):
    FakeMcpApi.call_delays["slow_tool"] = 0.2
    runtime = build(make_runtime, mcp_env)

    with runtime.mcp.session("crm") as session:
        with pytest.raises(RequestTimeoutError) as excinfo:
            session.call_tool("slow_tool", {}, timeout_ms=30, call_id="call-slow")
        assert excinfo.value.call_id == "call-slow"
        assert "timed out" in str(excinfo.value)

        FakeMcpApi.list_delay = 0.2
        with pytest.raises(RequestTimeoutError, match="list_tools"):
            session.list_tools(timeout_ms=30)


def test_per_call_auth_snapshot_is_bound_to_the_in_flight_call(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    captured = {}

    def on_call():
        auth = FakeMcpApi.transport_calls[-1]["auth"]
        request = httpx.Request("GET", CRM_URL)
        for outbound in auth.sync_auth_flow(request):
            pass
        captured.clear()
        captured.update({k.lower(): v for k, v in outbound.headers.items()})

    FakeMcpApi.on_call = on_call
    with runtime.mcp.session("crm", context={"routing_session_id": "sess-1"}) as session:
        session.call_tool("list_orders", {})
        assert captured["x-agentrun-session-id"] == "sess-1"
        session.call_tool("list_orders", {}, context={"routing_session_id": "sess-2"})
        assert captured["x-agentrun-session-id"] == "sess-2"
        assert captured["authorization"] == "Bearer id-token-1"


def test_untrusted_origin_is_refused_for_workload_tokens(make_runtime, mcp_env):
    path, env = mcp_env()  # CRM_URL is https://tools.test/... but not trusted
    runtime = make_runtime(env=env)
    with pytest.raises(ConfigurationError, match="origin is not trusted"):
        with runtime.mcp.session("crm"):
            pass
    assert FakeMcpApi.transport_calls == []


def test_no_redirect_factory_disables_httpx_following(make_runtime, mcp_env):
    runtime = build(make_runtime, mcp_env)
    with runtime.mcp.session("crm") as session:
        session.list_tools()
    factory = FakeMcpApi.transport_calls[0]["httpx_client_factory"]
    assert factory is not None
    client = factory(headers=None, timeout=None, auth=None)
    try:
        assert client.follow_redirects is False
        assert client.max_redirects == 0
    finally:
        import asyncio

        asyncio.run(client.aclose())
