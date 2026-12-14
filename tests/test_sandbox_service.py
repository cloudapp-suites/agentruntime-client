# -*- coding: utf-8 -*-
"""Sandbox service: a pass-through to the official E2B client."""
from __future__ import annotations

import asyncio

import pytest

from apasara_agentruntime import ConfigurationError
from conftest import (
    BOOTSTRAP_PAYLOAD,
    FakeE2BAsyncSandbox,
    FakeE2BClient,
    FakeE2BSandbox,
    Platform,
)


def test_native_client_is_bound_to_bootstrap_endpoints(make_runtime, fake_e2b):
    runtime = make_runtime(timeout=12.0, max_retries=5)
    client = runtime.sandbox.native_client

    assert isinstance(client, FakeE2BClient)
    params = client.params
    assert params["api_key"] == "sk-test-key"
    assert params["domain"] == BOOTSTRAP_PAYLOAD["sandbox"]["domain"]
    assert params["api_url"] == BOOTSTRAP_PAYLOAD["sandbox"]["api_url"]
    assert params["sandbox_url"] == BOOTSTRAP_PAYLOAD["sandbox"]["sandbox_url"]
    assert params["request_timeout"] == 12.0
    assert params["retries"] == 5


def test_workspace_and_default_headers_reach_the_e2b_client(make_runtime, fake_e2b):
    runtime = make_runtime(
        workspace_id="ws-7",
        default_headers={"X-Trace": "abc"},
    )
    headers = runtime.sandbox.native_client.params["api_headers"]
    assert headers == {"X-Workspace-Id": "ws-7", "X-Trace": "abc"}


def test_bootstrap_api_key_wins_over_client_api_key(make_runtime, fake_e2b):
    payload = {
        **BOOTSTRAP_PAYLOAD,
        "sandbox": {**BOOTSTRAP_PAYLOAD["sandbox"], "api_key": "e2b-scoped-key"},
    }
    runtime = make_runtime(Platform(bootstrap=payload))
    assert runtime.sandbox.native_client.params["api_key"] == "e2b-scoped-key"


def test_proxy_is_forwarded(make_runtime, fake_e2b):
    runtime = make_runtime(proxy="http://proxy.internal:3128")
    assert runtime.sandbox.native_client.params["proxy"] == "http://proxy.internal:3128"


def test_missing_endpoint_is_an_error_not_a_guess(make_runtime, fake_e2b):
    payload = {**BOOTSTRAP_PAYLOAD, "sandbox": {"mode": "e2b"}}
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="never guesses"):
        runtime.sandbox.native_client


def test_client_is_cached_until_the_bootstrap_changes(make_runtime, fake_e2b):
    platform = Platform()
    runtime = make_runtime(platform)

    first = runtime.sandbox.native_client
    assert runtime.sandbox.native_client is first
    assert len(FakeE2BClient.instances) == 1

    platform.bootstrap_payload = {
        **BOOTSTRAP_PAYLOAD,
        "sandbox": {**BOOTSTRAP_PAYLOAD["sandbox"], "domain": "rerouted.test"},
    }
    runtime.refresh_config()

    second = runtime.sandbox.native_client
    assert second is not first
    assert second.params["domain"] == "rerouted.test"


def test_create_returns_a_native_sandbox_and_forwards_kwargs(make_runtime, fake_e2b):
    runtime = make_runtime()
    sandbox = runtime.sandbox.create(template="base", timeout=300, envs={"A": "1"})

    assert isinstance(sandbox, FakeE2BSandbox)
    assert FakeE2BSandbox.created == [
        {"template": "base", "timeout": 300, "envs": {"A": "1"}}
    ]


def test_create_without_template_passes_none(make_runtime, fake_e2b):
    runtime = make_runtime()
    runtime.sandbox.create()
    assert FakeE2BSandbox.created == [{"template": None}]


def test_lifecycle_calls_are_delegated(make_runtime, fake_e2b):
    runtime = make_runtime()

    attached = runtime.sandbox.connect("sbx-1")
    assert attached.sandbox_id == "sbx-1"
    assert FakeE2BSandbox.connected == [{"sandbox_id": "sbx-1"}]

    assert runtime.sandbox.get_info("sbx-1") == {
        "sandbox_id": "sbx-1",
        "state": "running",
    }
    assert FakeE2BSandbox.infos == ["sbx-1"]

    runtime.sandbox.set_timeout("sbx-1", 120)
    assert FakeE2BSandbox.timeouts == [{"sandbox_id": "sbx-1", "timeout": 120}]

    assert runtime.sandbox.list(limit=10) == {"items": [], "limit": 10}

    runtime.sandbox.kill("sbx-1")
    assert FakeE2BSandbox.killed == ["sbx-1"]


def test_sandbox_and_async_classes_come_from_the_bound_client(make_runtime, fake_e2b):
    runtime = make_runtime()
    assert runtime.sandbox.sandbox_class is FakeE2BSandbox
    assert runtime.sandbox.async_sandbox_class is FakeE2BAsyncSandbox


def test_async_variants_await_the_native_coroutines(make_runtime, fake_e2b):
    runtime = make_runtime()

    created = asyncio.run(runtime.sandbox.acreate(template="base", timeout=60))
    assert isinstance(created, FakeE2BAsyncSandbox)
    assert FakeE2BAsyncSandbox.created_async == [{"template": "base", "timeout": 60}]

    attached = asyncio.run(runtime.sandbox.aconnect("sbx-2"))
    assert attached.sandbox_id == "sbx-2"
    assert FakeE2BAsyncSandbox.connected_async == [{"sandbox_id": "sbx-2"}]

    asyncio.run(runtime.sandbox.akill("sbx-2"))
    assert FakeE2BAsyncSandbox.killed_async == ["sbx-2"]


def test_repr_states_the_mode(make_runtime, fake_e2b):
    runtime = make_runtime()
    assert repr(runtime.sandbox) == "SandboxService(mode='e2b', native=True)"
