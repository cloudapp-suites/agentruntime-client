# -*- coding: utf-8 -*-
"""Identity service: workload identities, credential providers, token exchange."""
from __future__ import annotations

import pytest

from apasara_agentruntime import AuthenticationError, NotFoundError, ValidationError
from apasara_agentruntime.models import WorkloadAccessToken
from conftest import Platform, json_response

BASE = "/v1/identity"


def platform_with(**routes):
    return Platform(routes={tuple(key.split(" ", 1)): value for key, value in routes.items()})


# ── workload identities ─────────────────────────────────────────────


def test_create_workload_identity_sends_the_documented_body(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/workload-identities": {
                "name": "agent-a",
                "allowedReturnUrls": ["https://app.test/cb"],
                "createdAt": "2026-12-13T10:00:00Z",
            }
        }
    )
    runtime = make_runtime(platform)

    identity = runtime.identity.create_workload_identity(
        "agent-a",
        description="search agent",
        allowed_return_urls=["https://app.test/cb"],
        tags={"team": "search"},
        client_token="tok-1",
    )

    assert identity.name == "agent-a"
    assert identity.allowed_return_urls == ["https://app.test/cb"]
    assert identity.created_at is not None
    assert platform.body_for(f"{BASE}/workload-identities") == {
        "name": "agent-a",
        "description": "search agent",
        "allowed_return_urls": ["https://app.test/cb"],
        "tags": {"team": "search"},
    }
    assert platform.calls[-1].headers["x-client-token"] == "tok-1"


def test_name_is_required(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="name is required"):
        runtime.identity.create_workload_identity("   ")


def test_wrapped_payload_and_fallback_name_are_parsed(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/workload-identities/agent-b": {
                "workload_identity": {"name": "agent-b", "description": "wrapped"}
            },
            f"GET {BASE}/workload-identities/agent-c": {},
        }
    )
    runtime = make_runtime(platform)

    assert runtime.identity.get_workload_identity("agent-b").description == "wrapped"
    assert runtime.identity.get_workload_identity("agent-c").name == "agent-c"


def test_listing_follows_the_cursor(make_runtime):
    def route(request):
        if request.url.params.get("next_token"):
            return json_response({"workload_identities": [{"name": "b"}]})
        return json_response(
            {"workload_identities": [{"name": "a"}], "next_token": "page-2"}
        )

    platform = platform_with(**{f"GET {BASE}/workload-identities": route})
    runtime = make_runtime(platform)

    page = runtime.identity.list_workload_identities(limit=1)
    assert [item.name for item in page] == ["a"]
    assert page.next_token == "page-2"
    assert platform.calls[-1].url.params["limit"] == "1"

    names = [item.name for item in runtime.identity.iter_workload_identities()]
    assert names == ["a", "b"]


def test_update_requires_a_field_and_uses_patch(make_runtime):
    platform = platform_with(
        **{f"PATCH {BASE}/workload-identities/agent-a": {"name": "agent-a", "description": "new"}}
    )
    runtime = make_runtime(platform)

    with pytest.raises(ValidationError, match="at least one field"):
        runtime.identity.update_workload_identity("agent-a")

    updated = runtime.identity.update_workload_identity("agent-a", description="new")
    assert updated.description == "new"
    assert platform.body_for(f"{BASE}/workload-identities/agent-a") == {
        "description": "new"
    }


def test_delete_workload_identity(make_runtime):
    platform = platform_with(**{f"DELETE {BASE}/workload-identities/agent-a": {}})
    runtime = make_runtime(platform)

    runtime.identity.delete_workload_identity("agent-a")
    assert platform.calls[-1].method == "DELETE"


def test_platform_errors_are_mapped(make_runtime):
    platform = platform_with(
        **{f"GET {BASE}/workload-identities/missing": json_response({"message": "nope"}, 404)}
    )
    runtime = make_runtime(platform)
    with pytest.raises(NotFoundError) as excinfo:
        runtime.identity.get_workload_identity("missing")
    assert excinfo.value.status_code == 404


# ── credential providers ────────────────────────────────────────────


def test_api_key_provider_is_created_with_its_secret(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/credential-providers": {
                "name": "serp",
                "type": "api_key",
                "status": "ready",
            }
        }
    )
    runtime = make_runtime(platform)

    provider = runtime.identity.create_api_key_credential_provider(
        "serp", "sk-outbound", description="search api"
    )
    assert provider.name == "serp"
    assert provider.type == "api_key"
    assert platform.body_for(f"{BASE}/credential-providers") == {
        "name": "serp",
        "type": "api_key",
        "api_key": "sk-outbound",
        "description": "search api",
    }


def test_api_key_provider_requires_a_key(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="api_key is required"):
        runtime.identity.create_api_key_credential_provider("serp", "")


def test_custom_oauth2_vendor_needs_endpoints(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="vendor='custom'"):
        runtime.identity.create_oauth2_credential_provider("gh", "custom")


def test_preset_oauth2_vendor_needs_client_or_discovery(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="client_id or discovery_url"):
        runtime.identity.create_oauth2_credential_provider("gh", "github")


def test_oauth2_provider_body(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/credential-providers": {
                "name": "gh",
                "type": "oauth2",
                "vendor": "custom",
                "scopes": ["repo"],
            }
        }
    )
    runtime = make_runtime(platform)

    provider = runtime.identity.create_oauth2_credential_provider(
        "gh",
        "custom",
        client_id="cid",
        client_secret="csecret",
        scopes=["repo"],
        discovery_url="https://idp.test/.well-known/openid-configuration",
    )
    assert provider.vendor == "custom"
    assert platform.body_for(f"{BASE}/credential-providers") == {
        "name": "gh",
        "type": "oauth2",
        "vendor": "custom",
        "client_id": "cid",
        "client_secret": "csecret",
        "discovery_url": "https://idp.test/.well-known/openid-configuration",
        "scopes": ["repo"],
    }


def test_provider_crud(make_runtime):
    platform = platform_with(
        **{
            f"GET {BASE}/credential-providers/serp": {"name": "serp", "type": "api_key"},
            f"GET {BASE}/credential-providers": {"credential_providers": [{"name": "serp", "type": "api_key"}]},
            f"PATCH {BASE}/credential-providers/serp": {"name": "serp", "type": "api_key", "status": "rotated"},
            f"DELETE {BASE}/credential-providers/serp": {},
        }
    )
    runtime = make_runtime(platform)
    service = runtime.identity

    assert service.get_credential_provider("serp").type == "api_key"
    assert [item.name for item in service.list_credential_providers(type="api_key")] == ["serp"]
    assert platform.calls[-1].url.params["type"] == "api_key"

    with pytest.raises(ValidationError, match="at least one field"):
        service.update_credential_provider("serp")
    assert service.update_credential_provider("serp", status="rotated").status == "rotated"

    service.delete_credential_provider("serp")
    assert platform.calls[-1].method == "DELETE"


# ── data plane ──────────────────────────────────────────────────────


def test_workload_token_requires_exactly_one_caller_identity(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="exactly one"):
        runtime.identity.get_workload_access_token("agent-a")
    with pytest.raises(ValidationError, match="exactly one"):
        runtime.identity.get_workload_access_token(
            "agent-a", user_token="jwt", user_id="u-1"
        )


def test_workload_token_is_parsed_and_redacted(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/workload-access-tokens": {
                "token": "wat_secret",
                "expires_at": "2026-12-13T10:10:00Z",
            }
        }
    )
    runtime = make_runtime(platform)

    token = runtime.identity.get_workload_access_token("agent-a", user_token="jwt")
    assert isinstance(token, WorkloadAccessToken)
    assert isinstance(token, str)
    assert token.token == "wat_secret"
    assert token.expires_at is not None
    assert "wat_secret" not in repr(token)
    assert platform.body_for(f"{BASE}/workload-access-tokens") == {
        "workload_name": "agent-a",
        "user_token": "jwt",
    }


def test_workload_token_accepts_user_id(make_runtime):
    platform = platform_with(
        **{f"POST {BASE}/workload-access-tokens": {"workloadAccessToken": "wat_2"}}
    )
    runtime = make_runtime(platform)

    token = runtime.identity.get_workload_access_token("agent-a", user_id="u-1")
    assert token == "wat_2"
    assert platform.body_for(f"{BASE}/workload-access-tokens") == {
        "workload_name": "agent-a",
        "user_id": "u-1",
    }


def test_missing_workload_token_payload_is_rejected(make_runtime):
    platform = platform_with(**{f"POST {BASE}/workload-access-tokens": {"expires_at": None}})
    runtime = make_runtime(platform)
    with pytest.raises(ValidationError, match="did not return a workload access token"):
        runtime.identity.get_workload_access_token("agent-a", user_id="u-1")


def test_resource_api_key_accepts_token_objects(make_runtime):
    platform = platform_with(**{f"POST {BASE}/resource-api-keys": {"apiKey": "sk-resource"}})
    runtime = make_runtime(platform)

    token = WorkloadAccessToken("wat_1")
    assert runtime.identity.get_resource_api_key(token, "serp") == "sk-resource"
    assert platform.body_for(f"{BASE}/resource-api-keys") == {
        "workload_access_token": "wat_1",
        "provider_name": "serp",
    }

    assert runtime.identity.get_resource_api_key("wat_plain", "serp") == "sk-resource"


def test_resource_api_key_without_a_key_is_rejected(make_runtime):
    platform = platform_with(**{f"POST {BASE}/resource-api-keys": {"nothing": True}})
    runtime = make_runtime(platform)
    with pytest.raises(ValidationError, match="did not return an api_key"):
        runtime.identity.get_resource_api_key("wat_1", "serp")


def test_resource_api_key_requires_a_token(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="workload_access_token is required"):
        runtime.identity.get_resource_api_key(None, "serp")


def test_oauth2_token_request_is_validated(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="flow must be one of"):
        runtime.identity.get_resource_oauth2_token("wat_1", "gh", ["repo"], flow="implicit")
    with pytest.raises(ValidationError, match="scopes is required"):
        runtime.identity.get_resource_oauth2_token("wat_1", "gh", [])


def test_oauth2_authorization_url_is_surfaced(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/resource-oauth2-tokens": {
                "authorization_url": "https://idp.test/authorize?x=1",
                "session_uri": "https://agentruntime.test/sessions/s1",
                "session_status": "pending",
            }
        }
    )
    runtime = make_runtime(platform)

    result = runtime.identity.get_resource_oauth2_token(
        "wat_1",
        "gh",
        ["repo"],
        return_url="https://app.test/cb",
        force_authentication=True,
    )
    assert result.needs_user_authorization is True
    assert result.session_uri.endswith("/sessions/s1")
    assert platform.body_for(f"{BASE}/resource-oauth2-tokens") == {
        "workload_access_token": "wat_1",
        "provider_name": "gh",
        "scopes": ["repo"],
        "flow": "user_federation",
        "return_url": "https://app.test/cb",
        "force_authentication": True,
    }


def test_oauth2_token_result_hides_the_secret(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/resource-oauth2-tokens": {
                "access_token": "at_secret",
                "expires_at": "2026-12-13T10:10:00Z",
            }
        }
    )
    runtime = make_runtime(platform)

    result = runtime.identity.get_resource_oauth2_token("wat_1", "gh", ["repo"], flow="m2m")
    assert result.needs_user_authorization is False
    assert "at_secret" not in repr(result)


def test_complete_resource_token_auth(make_runtime):
    platform = platform_with(
        **{
            f"POST {BASE}/resource-token-auths:complete": {
                "access_token": "at_done",
                "session_status": "completed",
            }
        }
    )
    runtime = make_runtime(platform)

    result = runtime.identity.complete_resource_token_auth(
        "https://agentruntime.test/sessions/s1",
        code="auth-code",
        workload_access_token="wat_1",
    )
    assert result.access_token == "at_done"
    assert platform.calls[-1].url.path == f"{BASE}/resource-token-auths:complete"
    assert platform.body_for(f"{BASE}/resource-token-auths:complete") == {
        "session_uri": "https://agentruntime.test/sessions/s1",
        "code": "auth-code",
        "workload_access_token": "wat_1",
    }


# ── workload identity token ─────────────────────────────────────────


def test_identity_token_reads_the_injected_env_value(make_runtime):
    runtime = make_runtime(env={"AGENT_IDENTITY_TOKEN": " jwt-1 "})
    assert runtime.identity.identity_token() == "jwt-1"
    assert runtime.identity.require_identity_token() == "jwt-1"


def test_identity_token_reads_the_mounted_file_and_env_wins(make_runtime, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("file-jwt\n", encoding="utf-8")

    runtime = make_runtime(env={"AGENT_IDENTITY_TOKEN_PATH": str(token_file)})
    assert runtime.identity.identity_token() == "file-jwt"

    both = make_runtime(
        env={
            "AGENT_IDENTITY_TOKEN": "env-jwt",
            "AGENT_IDENTITY_TOKEN_PATH": str(token_file),
        }
    )
    assert both.identity.identity_token() == "env-jwt"


def test_identity_token_rotation_is_visible_on_the_next_read(make_runtime, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("jwt-1", encoding="utf-8")
    runtime = make_runtime(env={"AGENT_IDENTITY_TOKEN_PATH": str(token_file)})
    assert runtime.identity.identity_token() == "jwt-1"
    token_file.write_text("jwt-2\n", encoding="utf-8")
    assert runtime.identity.identity_token() == "jwt-2"

    env = {"AGENT_IDENTITY_TOKEN": "jwt-env"}
    runtime = make_runtime(env=env)
    assert runtime.identity.identity_token() == "jwt-env"
    env["AGENT_IDENTITY_TOKEN"] = "jwt-env-2"
    assert runtime.identity.identity_token() == "jwt-env-2"


def test_missing_identity_token_returns_none_and_require_raises(make_runtime, tmp_path):
    runtime = make_runtime(
        env={
            "AGENT_IDENTITY_TOKEN": "  ",
            "AGENT_IDENTITY_TOKEN_PATH": str(tmp_path / "absent-token"),
        }
    )
    assert runtime.identity.identity_token() is None
    with pytest.raises(AuthenticationError, match="identity token is unavailable"):
        runtime.identity.require_identity_token()


def test_undecodable_identity_token_file_is_treated_as_unavailable(make_runtime, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_bytes(b"\xff\xfe\x00")
    runtime = make_runtime(env={"AGENT_IDENTITY_TOKEN_PATH": str(token_file)})
    assert runtime.identity.identity_token() is None
    with pytest.raises(AuthenticationError):
        runtime.identity.require_identity_token()
