# -*- coding: utf-8 -*-
"""Gateway service: gateways, targets, auth helpers and MCP sessions."""
from __future__ import annotations

import pytest

from apasara_agentruntime import AgentRuntime, ConfigurationError, ValidationError
from apasara_agentruntime.services.gateway import GatewaySession, TargetCollection
from conftest import Platform

BASE = "/v1/gateways"

GATEWAY_PAYLOAD = {
    "id": "gw-1",
    "name": "tools",
    "url": "https://gw.test/mcp",
    "status": "ready",
    "protocol": "mcp",
}

TARGET_PAYLOAD = {
    "id": "tg-1",
    "name": "orders",
    "kind": "openapi",
    "spec": {"openapi": "3.0.0"},
    "status": "ready",
}


def platform_with(**routes):
    return Platform(routes={tuple(key.split(" ", 1)): value for key, value in routes.items()})


# ── auth helpers ────────────────────────────────────────────────────


def test_gateway_auth_helpers():
    service = make_service()
    assert service.auth.none() == {"type": "none"}
    assert service.auth.custom_jwt(
        "https://idp.test/.well-known/openid-configuration",
        allowed_audiences=["agents"],
    ) == {
        "type": "custom_jwt",
        "custom_jwt": {
            "discovery_url": "https://idp.test/.well-known/openid-configuration",
            "allowed_audiences": ["agents"],
        },
    }
    assert service.auth.api_key("serp") == {"type": "api_key", "provider_name": "serp"}

    with pytest.raises(ValidationError, match="discovery_url is required"):
        service.auth.custom_jwt("")
    with pytest.raises(ValidationError, match="provider_name is required"):
        service.auth.api_key("")


def test_target_auth_helpers():
    service = make_service()
    assert service.target_auth.none() == {"type": "none"}
    assert service.target_auth.api_key("serp") == {
        "type": "api_key",
        "provider_name": "serp",
    }
    assert service.target_auth.oauth2("gh", ["repo"]) == {
        "type": "oauth2",
        "provider_name": "gh",
        "scopes": ["repo"],
    }
    with pytest.raises(ValidationError, match="provider_name is required"):
        service.target_auth.oauth2("")


def make_service():
    return AgentRuntime(url="https://agentruntime.test", api_key="sk-test-key", env={}).gateway


# ── gateways ────────────────────────────────────────────────────────


def test_auth_is_mandatory(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="auth is required"):
        runtime.gateway.create("tools")
    with pytest.raises(ValidationError, match="auth is required"):
        runtime.gateway.create("tools", auth=None)
    with pytest.raises(ValidationError, match="auth must be built with"):
        runtime.gateway.create("tools", auth={"discovery_url": "https://idp.test"})


def test_create_sends_auth_and_parses_the_gateway(make_runtime):
    platform = platform_with(**{f"POST {BASE}": dict(GATEWAY_PAYLOAD)})
    runtime = make_runtime(platform)

    gateway = runtime.gateway.create(
        "tools",
        auth=runtime.gateway.auth.custom_jwt("https://idp.test/jwks"),
        description="order tools",
        tags={"team": "search"},
        client_token="tok-1",
    )

    assert gateway.id == "gw-1"
    assert gateway.url == "https://gw.test/mcp"
    assert gateway.status == "ready"
    assert platform.body_for(BASE) == {
        "name": "tools",
        "protocol": "mcp",
        "auth": {
            "type": "custom_jwt",
            "custom_jwt": {"discovery_url": "https://idp.test/jwks"},
        },
        "description": "order tools",
        "tags": {"team": "search"},
    }
    assert platform.calls[-1].headers["x-client-token"] == "tok-1"


def test_protocol_and_name_are_validated(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="protocol must be one of"):
        runtime.gateway.create("tools", protocol="grpc", auth={"type": "none"})
    with pytest.raises(ValidationError, match="name is required"):
        runtime.gateway.create("  ", auth={"type": "none"})


def test_get_list_update_delete(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/gw-1": dict(GATEWAY_PAYLOAD),
            f"GET {BASE}": {"gateways": [dict(GATEWAY_PAYLOAD)], "next_token": "p2"},
            f"PATCH {BASE}/gw-1": {**GATEWAY_PAYLOAD, "description": "updated"},
            f"DELETE {BASE}/gw-1": {},
        }
    )
    runtime = make_runtime(platform)
    service = runtime.gateway

    assert service.get("gw-1").id == "gw-1"

    page = service.list(limit=10)
    assert [item.id for item in page] == ["gw-1"]
    assert page.next_token == "p2"

    with pytest.raises(ValidationError, match="at least one field"):
        service.update("gw-1")
    assert service.update("gw-1", description="updated").description == "updated"

    service.delete("gw-1")
    assert platform.calls[-1].method == "DELETE"


def test_identifier_is_url_encoded(make_runtime):
    platform = platform_with(**{f"GET {BASE}/gw 1": dict(GATEWAY_PAYLOAD)})
    runtime = make_runtime(platform)

    runtime.gateway.get("gw 1")
    assert platform.calls[-1].url.raw_path == f"{BASE}/gw%201".encode()

    with pytest.raises(ValidationError, match="identifier is required"):
        runtime.gateway.get("")


def test_wrapped_and_fallback_payloads(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/gw-2": {"gateway": {**GATEWAY_PAYLOAD, "id": "gw-2"}},
            f"GET {BASE}/gw-3": {"name": "no-id"},
        }
    )
    runtime = make_runtime(platform)

    assert runtime.gateway.get("gw-2").id == "gw-2"
    assert runtime.gateway.get("gw-3").id == "gw-3"


def test_missing_gateway_id_is_rejected(make_runtime):
    platform = platform_with(**{f"GET {BASE}": {"gateways": [{"name": "no-id"}]}})
    runtime = make_runtime(platform)
    with pytest.raises(ValidationError, match="did not return a gateway id"):
        runtime.gateway.list()


def test_gateway_handle_refresh_and_delete(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/gw-1": dict(GATEWAY_PAYLOAD),
            f"DELETE {BASE}/gw-1": {},
        }
    )
    runtime = make_runtime(platform)

    gateway = runtime.gateway.get("gw-1")
    assert gateway.raw["id"] == "gw-1"
    assert gateway.model.protocol == "mcp"
    assert gateway.targets.gateway_id == "gw-1"

    refreshed = gateway.refresh()
    assert refreshed.id == "gw-1"

    gateway.delete()
    assert platform.calls[-1].method == "DELETE"


# ── targets ─────────────────────────────────────────────────────────


def test_target_create_validates_and_posts(make_runtime):
    platform = platform_with(
        **{f"POST {BASE}/gw-1/targets": {"target": dict(TARGET_PAYLOAD)}}
    )
    runtime = make_runtime(platform)

    created = TargetCollection(runtime.gateway, "gw-1").create(
        "orders",
        "openapi",
        {"openapi": "3.0.0"},
        auth=runtime.gateway.target_auth.api_key("serp"),
        description="order api",
    )

    assert created.id == "tg-1"
    assert created.kind == "openapi"
    assert created.spec == {"openapi": "3.0.0"}
    assert platform.body_for(f"{BASE}/gw-1/targets") == {
        "name": "orders",
        "kind": "openapi",
        "spec": {"openapi": "3.0.0"},
        "auth": {"type": "api_key", "provider_name": "serp"},
        "description": "order api",
    }


def test_target_validation(make_runtime):
    runtime = make_runtime()
    collection = TargetCollection(runtime.gateway, "gw-1")

    with pytest.raises(ValidationError, match="target kind must be one of"):
        collection.create("orders", "graphql", {"a": 1})
    with pytest.raises(ValidationError, match="target name is required"):
        collection.create(" ", "openapi", {"a": 1})
    with pytest.raises(ValidationError, match="target spec is required"):
        collection.create("orders", "openapi", {})
    with pytest.raises(ValidationError, match="target auth must be built with"):
        collection.create("orders", "openapi", {"a": 1}, auth={"provider_name": "serp"})


def test_target_crud_and_synchronize(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/gw-1/targets/tg-1": dict(TARGET_PAYLOAD),
            f"GET {BASE}/gw-1/targets": {"targets": [dict(TARGET_PAYLOAD)]},
            f"PATCH {BASE}/gw-1/targets/tg-1": {**TARGET_PAYLOAD, "status": "synchronizing"},
            f"DELETE {BASE}/gw-1/targets/tg-1": {},
            f"POST {BASE}/gw-1/targets:synchronize": {"synchronized": 3},
        }
    )
    runtime = make_runtime(platform)
    targets = TargetCollection(runtime.gateway, "gw-1")

    assert targets.get("tg-1").id == "tg-1"
    assert [item.id for item in targets.list()] == ["tg-1"]
    assert [item.id for item in targets.iter_all()] == ["tg-1"]

    with pytest.raises(ValidationError, match="at least one field"):
        targets.update("tg-1")
    assert targets.update("tg-1", status="synchronizing").status == "synchronizing"

    assert targets.synchronize() == {"synchronized": 3}
    assert platform.calls[-1].url.path == f"{BASE}/gw-1/targets:synchronize"

    targets.delete("tg-1")
    assert platform.calls[-1].method == "DELETE"


def test_target_handle_helpers(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/gw-1/targets/tg-1": dict(TARGET_PAYLOAD),
            f"PATCH {BASE}/gw-1/targets/tg-1": {**TARGET_PAYLOAD, "description": "new"},
            f"DELETE {BASE}/gw-1/targets/tg-1": {},
        }
    )
    runtime = make_runtime(platform)
    target = TargetCollection(runtime.gateway, "gw-1").get("tg-1")
    assert target.name == "orders"
    assert target.raw["kind"] == "openapi"
    assert target.model.status == "ready"
    assert "tg-1" in repr(target)

    assert target.refresh().id == "tg-1"
    assert target.update(description="new").description == "new"
    target.delete()
    assert platform.calls[-1].method == "DELETE"


def test_missing_target_id_is_rejected(make_runtime):
    platform = platform_with(**{f"GET {BASE}/gw-1/targets": {"targets": [{"name": "no-id"}]}})
    runtime = make_runtime(platform)
    with pytest.raises(ValidationError, match="did not return a target id"):
        TargetCollection(runtime.gateway, "gw-1").list()


# ── sessions ────────────────────────────────────────────────────────


def test_session_resolves_the_gateway_url(make_runtime):
    platform = platform_with(**{f"GET {BASE}/gw-1": dict(GATEWAY_PAYLOAD)})
    runtime = make_runtime(platform, trusted_origins=["https://gw.test"])

    session = runtime.gateway.session("gw-1")
    assert session.url == "https://gw.test/mcp"
    assert session._headers["Authorization"] == "Bearer sk-test-key"
    assert session._headers["Accept"] == "application/json, text/event-stream"


def test_resolved_gateway_on_an_untrusted_origin_gets_no_platform_key(make_runtime):
    platform = platform_with(**{f"GET {BASE}/gw-1": dict(GATEWAY_PAYLOAD)})
    runtime = make_runtime(platform)

    session = runtime.gateway.session("gw-1")
    assert session.url == "https://gw.test/mcp"
    assert "Authorization" not in session._headers


def test_session_headers_can_be_overridden(make_runtime):
    runtime = make_runtime()
    session = runtime.gateway.session(
        "gw-1",
        url="https://gw.test/mcp",
        bearer_token="inbound-jwt",
        headers={"X-Trace": "abc"},
    )
    assert session._headers["Authorization"] == "Bearer inbound-jwt"
    assert session._headers["X-Trace"] == "abc"
    assert runtime.platform.calls == []


def test_session_requires_a_url(make_runtime):
    platform = platform_with(**{f"GET {BASE}/gw-2": {"id": "gw-2", "name": "no-url"}})
    runtime = make_runtime(platform)
    with pytest.raises(ConfigurationError, match="has no url"):
        runtime.gateway.session("gw-2")


def test_unopened_session_refuses_calls_and_closes_cleanly():
    session = GatewaySession("https://gw.test/mcp")
    with pytest.raises(ConfigurationError, match="session is not open"):
        session.list_tools()
    with pytest.raises(ConfigurationError, match="session is not open"):
        session.call_tool("search")

    session.close()
    session.close()

    with pytest.raises(ValidationError, match="gateway url is required"):
        GatewaySession("")


def test_explicit_session_url_does_not_inherit_the_control_plane_key(make_runtime):
    runtime = make_runtime()
    session = runtime.gateway.session("gw-1", url="https://gw.test/mcp")
    assert "Authorization" not in session._headers
    assert session._headers["Accept"] == "application/json, text/event-stream"


def test_session_url_must_be_https_unless_insecure_is_allowed(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ConfigurationError, match="must use https"):
        runtime.gateway.session("gw-1", url="http://gw.test/mcp")

    insecure = make_runtime(allow_insecure=True)
    session = insecure.gateway.session("gw-1", url="http://gw.test/mcp")
    assert session.url == "http://gw.test/mcp"
