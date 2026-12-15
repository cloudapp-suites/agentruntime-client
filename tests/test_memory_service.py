# -*- coding: utf-8 -*-
"""Memory service: a pass-through to the official mem0 client."""
from __future__ import annotations

import os
import sys
import types

import pytest

from apasara_agentruntime import ConfigurationError, NotSupportedError
from apasara_agentruntime.upstream import mem0 as mem0_adapter
from conftest import BOOTSTRAP_PAYLOAD, FakeMem0Client, Platform


def test_client_is_bound_to_the_bootstrap_host_and_key(make_runtime, fake_mem0):
    runtime = make_runtime(timeout=12.0)
    client = runtime.memory.getClient()

    assert isinstance(client, FakeMem0Client)
    params = FakeMem0Client.instances[-1]
    assert params["api_key"] == "sk-test-key"
    assert params["host"] == BOOTSTRAP_PAYLOAD["memory"]["host"]
    assert params["client"].timeout.read == 12.0


def test_workspace_and_default_headers_reach_the_mem0_client(make_runtime, fake_mem0):
    runtime = make_runtime(workspace_id="ws-7", default_headers={"X-Trace": "abc"})
    client = runtime.memory.getClient()

    assert client.client.headers["X-Workspace-Id"] == "ws-7"
    assert client.client.headers["X-Trace"] == "abc"
    assert client.client.headers["Authorization"] == "Token sk-test-key"


def test_bootstrap_api_key_wins_over_client_api_key(make_runtime, fake_mem0):
    payload = {
        **BOOTSTRAP_PAYLOAD,
        "memory": {**BOOTSTRAP_PAYLOAD["memory"], "api_key": "mem0-scoped-key"},
    }
    runtime = make_runtime(Platform(bootstrap=payload))
    assert runtime.memory.getClient().api_key == "mem0-scoped-key"


def test_client_is_cached_until_the_bootstrap_changes(make_runtime, fake_mem0):
    platform = Platform()
    runtime = make_runtime(platform)

    first = runtime.memory.getClient()
    assert runtime.memory.getClient() is first
    assert len(FakeMem0Client.instances) == 1

    platform.bootstrap_payload = {
        **BOOTSTRAP_PAYLOAD,
        "memory": {**BOOTSTRAP_PAYLOAD["memory"], "host": "https://rerouted.test/_mem0"},
    }
    runtime.refresh_config()

    second = runtime.memory.getClient()
    assert second is not first
    assert second.host == "https://rerouted.test/_mem0"


def test_missing_memory_section_is_an_error(make_runtime, fake_mem0):
    payload = {key: value for key, value in BOOTSTRAP_PAYLOAD.items() if key != "memory"}
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="did not publish a memory endpoint"):
        runtime.memory.getClient()


def test_unsupported_mode_is_an_error_not_a_fallback(make_runtime, fake_mem0):
    payload = {
        **BOOTSTRAP_PAYLOAD,
        "memory": {"mode": "native", "host": "https://agentruntime.test/_mem0"},
    }
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="not supported"):
        runtime.memory.getClient()


def test_missing_host_never_falls_back_to_the_public_api(make_runtime, fake_mem0):
    payload = {**BOOTSTRAP_PAYLOAD, "memory": {"mode": "mem0"}}
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="never falls back"):
        runtime.memory.getClient()


def test_constructor_failure_is_passed_through(make_runtime, fake_mem0):
    fake_mem0.ping_error = ValueError("Error: unauthorized")
    runtime = make_runtime()

    with pytest.raises(ValueError, match="unauthorized"):
        runtime.memory.getClient()
    assert FakeMem0Client.instances[-1]["client"].is_closed


def test_namespace_does_not_import_mem0(make_runtime):
    runtime = make_runtime()
    assert "mem0" not in sys.modules
    runtime.memory  # noqa: B018 - building the service must stay lazy
    assert "mem0" not in sys.modules


def test_telemetry_is_disabled_before_the_first_import(monkeypatch):
    module = types.ModuleType("mem0")
    monkeypatch.setitem(sys.modules, "mem0", module)
    monkeypatch.delenv("MEM0_TELEMETRY", raising=False)

    assert mem0_adapter.load_mem0_module() is module
    assert os.environ["MEM0_TELEMETRY"] == "false"


def test_explicit_telemetry_setting_is_preserved(monkeypatch):
    monkeypatch.setitem(sys.modules, "mem0", types.ModuleType("mem0"))
    monkeypatch.setenv("MEM0_TELEMETRY", "true")

    mem0_adapter.load_mem0_module()
    assert os.environ["MEM0_TELEMETRY"] == "true"


def test_missing_package_reports_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "mem0", None)
    with pytest.raises(NotSupportedError, match="mem0ai"):
        mem0_adapter.load_mem0_module()


def test_repr_states_the_mode(make_runtime):
    assert repr(make_runtime().memory) == "MemoryService(mode='mem0', native=True)"
