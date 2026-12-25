# -*- coding: utf-8 -*-
"""Transport conventions: auth, retries, idempotency, error mapping."""
from __future__ import annotations

import httpx
import pytest

from apasara_agentruntime import (
    APIError,
    AuthenticationError,
    ConfigurationError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    RequestTimeoutError,
    ValidationError,
)
from apasara_agentruntime.config import RuntimeConfig
from apasara_agentruntime.transport import Transport, inject_trace_context
from conftest import BASE_URL, API_KEY, json_response


def make_transport(handler, **kwargs):
    delays = []
    config = RuntimeConfig.resolve(BASE_URL, API_KEY, env={}, **kwargs)
    transport = Transport(
        config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleeper=delays.append,
    )
    return transport, delays, config


def test_requests_carry_auth_request_id_and_workspace_headers():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return json_response({"ok": True})

    transport, _, _ = make_transport(handler, workspace_id="ws-9")
    assert transport.request("GET", "/v1/ping") == {"ok": True}
    assert seen["authorization"] == f"Bearer {API_KEY}"
    assert seen["x-workspace-id"] == "ws-9"
    assert seen["x-request-id"]
    assert seen["accept"] == "application/json"


def test_client_token_is_forwarded_as_idempotency_header():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return json_response({"ok": True})

    transport, _, _ = make_transport(handler)
    transport.request("POST", "/v1/things", json_body={}, client_token="tok-1")
    assert seen["x-client-token"] == "tok-1"


def test_retryable_status_is_retried_for_get():
    attempts = {"count": 0}

    def handler(request):
        attempts["count"] += 1
        if attempts["count"] < 3:
            return json_response({"message": "unavailable"}, 503)
        return json_response({"ok": True})

    transport, delays, _ = make_transport(handler)
    assert transport.request("GET", "/v1/ping") == {"ok": True}
    assert attempts["count"] == 3
    assert len(delays) == 2
    assert all(delay > 0 for delay in delays)


def test_retry_after_is_honoured():
    attempts = {"count": 0}

    def handler(request):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return json_response({"message": "slow down"}, 429, {"Retry-After": "2"})
        return json_response({"ok": True})

    transport, delays, _ = make_transport(handler)
    assert transport.request("GET", "/v1/ping") == {"ok": True}
    assert delays == [2.0]


def test_post_without_client_token_is_not_retried():
    attempts = {"count": 0}

    def handler(request):
        attempts["count"] += 1
        return json_response({"message": "unavailable"}, 503)

    transport, delays, _ = make_transport(handler)
    with pytest.raises(InternalServerError) as excinfo:
        transport.request("POST", "/v1/things", json_body={})
    assert attempts["count"] == 1
    assert delays == []
    assert excinfo.value.status_code == 503


def test_post_with_client_token_is_retried():
    attempts = {"count": 0}

    def handler(request):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return json_response({"message": "unavailable"}, 503)
        return json_response({"created": True})

    transport, _, _ = make_transport(handler)
    result = transport.request("POST", "/v1/things", json_body={}, client_token="tok-2")
    assert result == {"created": True}
    assert attempts["count"] == 2


def test_client_errors_are_not_retried_and_are_mapped():
    cases = [
        (400, ValidationError),
        (401, AuthenticationError),
        (403, PermissionDeniedError),
        (404, NotFoundError),
    ]
    for status, expected in cases:
        def handler(request, status=status):
            return json_response({"message": "boom", "code": "Boom"}, status)

        transport, delays, _ = make_transport(handler)
        with pytest.raises(expected) as excinfo:
            transport.request("GET", "/v1/ping")
        assert excinfo.value.status_code == status
        assert excinfo.value.code == "Boom"
        assert excinfo.value.message == "boom"
        assert excinfo.value.request_id
        assert delays == []


def test_rate_limit_exposes_retry_after():
    def handler(request):
        return json_response({"message": "slow"}, 429, {"Retry-After": "5"})

    transport, _, _ = make_transport(handler, max_retries=0)
    with pytest.raises(RateLimitError) as excinfo:
        transport.request("GET", "/v1/ping")
    assert excinfo.value.retry_after == 5.0


def test_timeout_maps_to_request_timeout_error():
    def handler(request):
        raise httpx.ReadTimeout("too slow", request=request)

    transport, _, _ = make_transport(handler)
    with pytest.raises(RequestTimeoutError, match="timed out"):
        transport.request("GET", "/v1/ping")


def test_connection_failure_maps_to_connection_error():
    from apasara_agentruntime import ConnectionError as SdkConnectionError

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    transport, _, _ = make_transport(handler, max_retries=1)
    with pytest.raises(SdkConnectionError, match="failed"):
        transport.request("GET", "/v1/ping")


def test_query_params_and_absolute_urls():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return json_response({"ok": True})

    transport, _, _ = make_transport(handler)
    transport.request("GET", "/v1/ping", params={"a": "1", "b": "2"})
    assert seen["url"] == "https://agentruntime.test/v1/ping?a=1&b=2"
    transport.request("GET", "https://other.test/v1/x")
    assert seen["url"] == "https://other.test/v1/x"


def test_relative_paths_resolve_against_module_base_url():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return json_response({"ok": True})

    transport, _, _ = make_transport(handler)
    transport.request(
        "GET", "/clusters/c1", base_url="https://agentruntime.test/v1/otel"
    )
    assert seen["url"] == "https://agentruntime.test/v1/otel/clusters/c1"


def test_debug_headers_redact_secrets():
    transport, _, _ = make_transport(lambda request: json_response({}))
    debug = transport.debug_headers()
    assert debug["Authorization"] == "***"
    assert API_KEY not in " ".join(debug.values())


def test_trace_context_injection_is_optional(monkeypatch):
    headers = {}
    inject_trace_context(headers)
    assert isinstance(headers, dict)


def test_redirect_is_not_treated_as_success():
    def handler(request):
        return httpx.Response(
            307, headers={"Location": "https://agentruntime.test/v2/other"}
        )

    transport, _, _ = make_transport(handler)
    with pytest.raises(APIError) as excinfo:
        transport.request("DELETE", "/v1/gateways/gw-1")
    assert excinfo.value.status_code == 307


def test_cross_origin_absolute_url_does_not_receive_the_platform_key():
    seen = {}

    def handler(request):
        seen["headers"] = dict(request.headers)
        return json_response({"ok": True})

    transport, _, _ = make_transport(handler)
    transport.request("GET", "https://other.test/v1/x")
    assert "authorization" not in seen["headers"]

    transport.request(
        "GET", "https://other.test/v1/x", headers={"Authorization": "Bearer own"}
    )
    assert seen["headers"]["authorization"] == "Bearer own"


def test_trusted_origin_receives_the_platform_key():
    seen = {}

    def handler(request):
        seen["headers"] = dict(request.headers)
        return json_response({"ok": True})

    config = RuntimeConfig.resolve(
        BASE_URL, API_KEY, env={}, trusted_origins=["https://other.test"]
    )
    transport = Transport(
        config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleeper=lambda seconds: None,
    )
    transport.request("GET", "https://other.test/v1/x")
    assert seen["headers"]["authorization"] == f"Bearer {API_KEY}"


def test_plain_http_module_endpoint_is_rejected_unless_insecure():
    transport, _, _ = make_transport(lambda request: json_response({"ok": True}))
    with pytest.raises(ConfigurationError, match="plain http"):
        transport.request("GET", "http://other.test/v1/x")

    config = RuntimeConfig.resolve(
        BASE_URL,
        API_KEY,
        env={},
        allow_insecure=True,
        trusted_origins=["http://other.test"],
    )
    transport = Transport(
        config,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: json_response({"ok": True}))
        ),
        sleeper=lambda seconds: None,
    )
    assert transport.request("GET", "http://other.test/v1/x") == {"ok": True}


def test_urls_with_embedded_credentials_are_rejected():
    transport, _, _ = make_transport(lambda request: json_response({"ok": True}))
    with pytest.raises(ConfigurationError, match="embed credentials"):
        transport.request("GET", "https://user:pass@agentruntime.test/v1/x")


def test_trusted_origins_are_validated_and_can_come_from_env():
    with pytest.raises(ConfigurationError, match="trusted origin"):
        RuntimeConfig.resolve(
            BASE_URL, API_KEY, env={}, trusted_origins=["https://other.test/path"]
        )
    with pytest.raises(ConfigurationError, match="trusted origin"):
        RuntimeConfig.resolve(BASE_URL, API_KEY, env={}, trusted_origins=["nope"])

    config = RuntimeConfig.resolve(
        BASE_URL,
        API_KEY,
        env={"AGENTRUNTIME_TRUSTED_ORIGINS": "https://tools.example.com, https://gw.example.com/"},
    )
    assert config.trusted_origins == (
        "https://tools.example.com:443",
        "https://gw.example.com:443",
    )
    assert config.is_trusted_url("https://tools.example.com/mcp")
    assert not config.is_trusted_url("https://evil.example.com/mcp")
