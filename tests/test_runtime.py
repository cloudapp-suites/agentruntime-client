# -*- coding: utf-8 -*-
"""The unified client: lazy namespaces, configuration and lifecycle."""
from __future__ import annotations

import sys

import pytest

from apasara_agentruntime import AgentRuntime, ConfigurationError
from conftest import API_KEY, Platform


def test_services_are_lazy_and_cached(make_runtime):
    runtime = make_runtime()

    assert runtime.sandbox is runtime.sandbox
    assert runtime.browser is runtime.browser
    assert runtime.codeinter is runtime.codeinter
    assert runtime.code_interpreter is runtime.codeinter
    assert runtime.otel is runtime.otel
    assert runtime.identity is runtime.identity
    assert runtime.gateway is runtime.gateway

    assert type(runtime.sandbox).__name__ == "SandboxService"
    assert type(runtime.browser).__name__ == "BrowserService"
    assert type(runtime.codeinter).__name__ == "CodeInterpreterService"
    assert type(runtime.otel).__name__ == "OtelService"
    assert type(runtime.identity).__name__ == "IdentityService"
    assert type(runtime.gateway).__name__ == "GatewayService"


def test_building_the_client_does_not_import_upstream_sdks(make_runtime):
    roots = {"e2b", "agentscope_runtime"}
    before = {name for name in sys.modules if name.split(".")[0] in roots}

    runtime = make_runtime()
    for service in (
        runtime.sandbox,
        runtime.browser,
        runtime.codeinter,
        runtime.otel,
        runtime.identity,
        runtime.gateway,
    ):
        assert service is not None

    after = {name for name in sys.modules if name.split(".")[0] in roots}
    assert after == before


def test_repr_hides_the_api_key(make_runtime):
    runtime = make_runtime()
    assert API_KEY not in repr(runtime)
    assert "***" in repr(runtime)


def test_from_env_reads_the_environment():
    runtime = AgentRuntime.from_env(
        env={
            "AGENTRUNTIME_URL": "https://env.test",
            "AGENTRUNTIME_API_KEY": "sk-env",
            "AGENTRUNTIME_WORKSPACE_ID": "ws-env",
        }
    )
    try:
        assert runtime.config.url == "https://env.test"
        assert runtime.config.workspace_id == "ws-env"
    finally:
        runtime.close()


def test_missing_url_is_a_configuration_error():
    with pytest.raises(ConfigurationError, match="url is required"):
        AgentRuntime(env={})


def test_bootstrap_is_cached_and_refreshable(make_runtime):
    platform = Platform()
    runtime = make_runtime(platform)

    first = runtime.bootstrap_config
    assert runtime.bootstrap_config is first
    assert len(platform.bootstrap_calls) == 1

    runtime.refresh_config()
    assert len(platform.bootstrap_calls) == 2


def test_workspace_scope_is_sent_on_platform_requests(make_runtime):
    platform = Platform()
    runtime = make_runtime(platform, workspace_id="ws-3")

    runtime.bootstrap_config
    assert platform.bootstrap_calls[-1].headers["x-workspace-id"] == "ws-3"


def test_transport_debug_headers_are_redacted(make_runtime):
    runtime = make_runtime()
    assert runtime.transport.debug_headers()["Authorization"] == "***"


def test_close_is_idempotent(make_runtime):
    runtime = make_runtime()
    calls = []
    runtime.transport.close = lambda: calls.append(True)

    runtime.close()
    runtime.close()
    assert calls == [True]


def test_context_manager_closes_the_transport(make_runtime):
    runtime = make_runtime()
    calls = []
    runtime.transport.close = lambda: calls.append(True)

    with runtime as client:
        assert client.config.api_key == API_KEY
    assert calls == [True]
