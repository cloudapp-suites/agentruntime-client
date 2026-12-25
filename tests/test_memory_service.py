# -*- coding: utf-8 -*-
"""Memory service: mem0 pass-through plus config, scoping and fail-open."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import types

import httpx
import pytest

from apasara_agentruntime import (
    ConfigurationError,
    NotSupportedError,
    PermissionDeniedError,
    ValidationError,
)
from apasara_agentruntime.services.memory import MemoryDefaults, parse_config
from apasara_agentruntime.upstream import mem0 as mem0_adapter
from conftest import BOOTSTRAP_PAYLOAD, FakeMem0Client, Platform


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def mem0_config(tmp_path, **overrides):
    key_file = tmp_path / "mem0-key"
    if not key_file.exists():
        key_file.write_text("mm-key\n", encoding="utf-8")
    payload = {
        "version": 1,
        "mode": "platform",
        "endpoint": "https://mem0.test",
        "apiKeyFile": str(key_file),
        "namespace": "acme-prod",
        "defaults": {
            "topK": 7,
            "minScore": 0.4,
            "timeoutMs": 1500,
            "failOpen": True,
            "autoSearch": True,
            "autoAdd": True,
        },
    }
    payload.update(overrides)
    return payload


# ── bootstrap fallback / native client ─────────────────────────────


def test_bootstrap_fallback_binds_host_and_platform_key(make_runtime, fake_mem0):
    platform = Platform()
    runtime = make_runtime(platform, timeout=12.0)
    client = runtime.memory.getClient()

    assert isinstance(client, FakeMem0Client)
    params = FakeMem0Client.instances[-1]
    assert params["api_key"] == "sk-test-key"
    assert params["host"] == BOOTSTRAP_PAYLOAD["memory"]["host"]
    assert params["client"].timeout.read == 3.0
    assert mem0_adapter.MEM0_NAMESPACE_HEADER not in params["client"].headers
    # bootstrap discovery is the only network call in this path
    assert [call.url.path for call in platform.calls] == ["/v1/sdk/config"]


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


def test_config_file_supplies_endpoint_key_namespace_and_defaults(
    make_runtime, fake_mem0, tmp_path
):
    path = write_json(tmp_path / "mem0.json", mem0_config(tmp_path))
    platform = Platform()
    runtime = make_runtime(platform, env={"MEM0_CONFIG_PATH": str(path)})

    client = runtime.memory.getClient()
    params = FakeMem0Client.instances[-1]
    assert params["host"] == "https://mem0.test"
    assert params["api_key"] == "mm-key"
    assert params["client"].headers[mem0_adapter.MEM0_NAMESPACE_HEADER] == "acme-prod"
    assert client.client.timeout.read == 1.5

    defaults = runtime.memory.defaults
    assert defaults.top_k == 7
    assert defaults.min_score == 0.4
    assert defaults.timeout_ms == 1500
    assert defaults.fail_open is True
    assert runtime.memory.config.source == "file"
    assert runtime.memory.config.api_key_file == str(tmp_path / "mem0-key")
    # a complete injected config needs no bootstrap call
    assert platform.calls == []


def test_missing_injected_file_falls_back_to_bootstrap(make_runtime, fake_mem0, tmp_path):
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(tmp_path / "missing.json")})
    assert runtime.memory.config.source == "bootstrap"
    assert runtime.memory.getClient().host == BOOTSTRAP_PAYLOAD["memory"]["host"]


def test_missing_config_everywhere_is_an_error(make_runtime, fake_mem0):
    payload = {key: value for key, value in BOOTSTRAP_PAYLOAD.items() if key != "memory"}
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="did not publish a memory endpoint"):
        runtime.memory.getClient()


def test_constructor_failure_is_passed_through(make_runtime, fake_mem0):
    fake_mem0.ping_error = ValueError("Error: unauthorized")
    runtime = make_runtime()

    with pytest.raises(ValueError, match="unauthorized"):
        runtime.memory.getClient()
    assert FakeMem0Client.instances[-1]["client"].is_closed


# ── namespace ───────────────────────────────────────────────────────


def test_namespace_precedence_call_then_constructor_then_config(
    make_runtime, fake_mem0, tmp_path
):
    path = write_json(
        tmp_path / "mem0.json", mem0_config(tmp_path, namespace="config-ns")
    )
    env = {"MEM0_CONFIG_PATH": str(path)}

    config_only = make_runtime(env=env)
    assert (
        config_only.memory.getClient().client.headers[
            mem0_adapter.MEM0_NAMESPACE_HEADER
        ]
        == "config-ns"
    )

    runtime = make_runtime(env=env, memory_namespace="ctor-ns")
    ctor_client = runtime.memory.getClient()
    assert (
        ctor_client.client.headers[mem0_adapter.MEM0_NAMESPACE_HEADER] == "ctor-ns"
    )

    call_client = runtime.memory.getClient(namespace="call-ns")
    assert call_client is not ctor_client
    assert (
        call_client.client.headers[mem0_adapter.MEM0_NAMESPACE_HEADER] == "call-ns"
    )


def test_scoped_call_namespace_reaches_the_header(make_runtime, fake_mem0):
    runtime = make_runtime(memory_namespace="ctor-ns")
    client = runtime.memory.getClient(namespace="call-ns")
    client.search_result = {"results": []}
    runtime.memory.search("q", user_id="u_1", agent_id="a1", namespace="call-ns")
    assert (
        client.client.headers[mem0_adapter.MEM0_NAMESPACE_HEADER] == "call-ns"
    )
    assert client.calls[-1]["op"] == "search"


# ── scoped operations ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "call",
    [
        lambda m: m.search("q", user_id="", agent_id="a1"),
        lambda m: m.search("q", user_id="u1", agent_id=" "),
        lambda m: m.add("fact", user_id="u1", agent_id=""),
        lambda m: m.get("m1", user_id="", agent_id="a1"),
        lambda m: m.list(user_id="u1", agent_id=None),
        lambda m: m.delete("m1", user_id="u1", agent_id=""),
        lambda m: m.recall("q", user_id="", agent_id="a1"),
        lambda m: m.remember(["f"], user_id="u1", agent_id=""),
    ],
)
def test_scope_is_required_everywhere(make_runtime, fake_mem0, call):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="user_id|agent_id is required"):
        call(runtime.memory)


def test_search_applies_scope_and_defaults(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.search_result = {"results": [{"id": "m1", "memory": "dark"}]}

    hits = runtime.memory.search("pref", user_id="u_1", agent_id="a1")
    assert hits == [{"id": "m1", "memory": "dark"}]
    call = client.calls[-1]
    assert call["op"] == "search"
    assert call["query"] == "pref"
    assert call["filters"] == {"user_id": "u_1", "agent_id": "a1"}
    assert call["top_k"] == 5
    assert "threshold" not in call

    runtime.memory.search(
        "pref", user_id="u_1", agent_id="a1", limit=3, min_score=0.25
    )
    call = client.calls[-1]
    assert call["top_k"] == 3
    assert call["threshold"] == 0.25


def test_search_uses_config_defaults(make_runtime, fake_mem0, tmp_path):
    path = write_json(tmp_path / "mem0.json", mem0_config(tmp_path))
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    client = runtime.memory.getClient()

    runtime.memory.search("q", user_id="u_1", agent_id="a1")
    call = client.calls[-1]
    assert call["top_k"] == 7
    assert call["threshold"] == 0.4


def test_search_rejects_blank_query(make_runtime, fake_mem0):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="query is required"):
        runtime.memory.search("  ", user_id="u_1", agent_id="a1")


def test_add_maps_scope_metadata_and_idem_key(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.add_result = {"results": [{"id": "m2", "event": "ADD"}]}

    result = runtime.memory.add(
        "prefers dark mode",
        user_id="u_1",
        agent_id="a1",
        run_id="run-1",
        session_id="s-1",
        metadata={"source": "chat"},
    )
    assert result == {"results": [{"id": "m2", "event": "ADD"}]}
    call = client.calls[-1]
    assert call["op"] == "add"
    assert call["messages"] == "prefers dark mode"
    assert call["filters"] == {"user_id": "u_1", "agent_id": "a1"}
    meta = call["metadata"]
    assert meta["run_id"] == "run-1"
    assert meta["session_id"] == "s-1"
    assert meta["source"] == "chat"
    expected = hashlib.sha256(
        "u_1\x00a1\x00prefers dark mode".encode("utf-8")
    ).hexdigest()[:32]
    assert meta["idem_key"] == expected


def test_add_rejects_blank_and_oversized_facts(make_runtime, fake_mem0):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="non-empty"):
        runtime.memory.add("  ", user_id="u_1", agent_id="a1")
    with pytest.raises(ValidationError, match="exceeds"):
        runtime.memory.add("x" * 1001, user_id="u_1", agent_id="a1")


def test_get_verifies_ownership(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()

    record = runtime.memory.get("m1", user_id="u_1", agent_id="a1")
    assert record["id"] == "m1"

    with pytest.raises(PermissionDeniedError, match="does not belong"):
        runtime.memory.get("m1", user_id="u_1", agent_id="other")


def test_list_returns_results_for_the_scope(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.get_all_result = {"count": 1, "results": [{"id": "m1"}]}

    assert runtime.memory.list(user_id="u_1", agent_id="a1", limit=2) == [{"id": "m1"}]
    call = client.calls[-1]
    assert call["op"] == "get_all"
    assert call["filters"] == {"user_id": "u_1", "agent_id": "a1"}
    assert call["page_size"] == 2


def test_delete_checks_scope_before_deleting(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()

    assert runtime.memory.delete("m1", user_id="u_1", agent_id="a1") is True
    assert [call["op"] for call in client.calls] == ["get", "delete"]


def test_delete_refuses_foreign_memory(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()

    with pytest.raises(PermissionDeniedError):
        runtime.memory.delete("m1", user_id="u_1", agent_id="other")
    assert [call["op"] for call in client.calls] == ["get"]


def test_delete_uses_one_config_snapshot_for_verify_and_delete(
    make_runtime, fake_mem0, tmp_path
):
    path = write_json(tmp_path / "mem0.json", mem0_config(tmp_path))
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    client = runtime.memory.getClient()
    original_get = client.get

    def get_and_rotate(memory_id):
        result = original_get(memory_id)
        write_json(
            tmp_path / "mem0.json",
            mem0_config(tmp_path, endpoint="https://mem0-new.test"),
        )
        return result

    client.get = get_and_rotate
    assert runtime.memory.delete("m1", user_id="u_1", agent_id="a1") is True
    assert [call["op"] for call in client.calls] == ["get", "delete"]
    # the replaced client stays open until close(), so the fixed snapshot works
    assert client.client.is_closed is False
    assert len(FakeMem0Client.instances) == 1

    runtime.memory.list(user_id="u_1", agent_id="a1")
    assert len(FakeMem0Client.instances) == 2
    assert FakeMem0Client.instances[-1]["host"] == "https://mem0-new.test"


# ── recall / remember helpers ───────────────────────────────────────


def test_recall_honours_auto_search(make_runtime, fake_mem0, tmp_path):
    path = write_json(
        tmp_path / "mem0.json",
        mem0_config(tmp_path, defaults={"autoSearch": False, "failOpen": True}),
    )
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    client = runtime.memory.getClient()
    client.search_result = {"results": [{"id": "m1"}]}

    assert runtime.memory.recall("q", user_id="u_1", agent_id="a1") == []
    assert client.calls == []


def test_recall_trims_to_max_chars(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.search_result = {
        "results": [
            {"id": "m1", "memory": "a" * 10},
            {"id": "m2", "memory": "b" * 10},
            {"id": "m3", "memory": "c" * 10},
        ]
    }

    hits = runtime.memory.recall("q", user_id="u_1", agent_id="a1", max_chars=15)
    assert [hit["id"] for hit in hits] == ["m1"]
    assert hits[0]["truncated"] is True


def test_remember_honours_auto_add(make_runtime, fake_mem0, tmp_path):
    path = write_json(
        tmp_path / "mem0.json",
        mem0_config(tmp_path, defaults={"autoAdd": False, "failOpen": True}),
    )
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    client = runtime.memory.getClient()

    assert runtime.memory.remember(["prefers dark"], user_id="u_1", agent_id="a1") == []
    assert client.calls == []


def test_remember_skips_blank_oversized_and_secret_facts(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()

    results = runtime.memory.remember(
        [
            "  ",
            "x" * 1001,
            "Authorization: Bearer abc",
            "prefers dark mode",
        ],
        user_id="u_1",
        agent_id="a1",
    )
    assert len(results) == 1
    add_calls = [call for call in client.calls if call["op"] == "add"]
    assert len(add_calls) == 1
    assert add_calls[0]["messages"] == "prefers dark mode"


# ── fail-open ───────────────────────────────────────────────────────


def test_fail_open_degrades_availability_errors(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.errors["search"] = httpx.ConnectError("unreachable")
    client.errors["add"] = httpx.ReadTimeout("slow")

    assert runtime.memory.search("q", user_id="u_1", agent_id="a1") == []
    assert runtime.memory.add("fact", user_id="u_1", agent_id="a1") is None
    assert runtime.memory.remember(["fact"], user_id="u_1", agent_id="a1") == []


def test_fail_open_does_not_swallow_non_availability_errors(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()

    class AuthenticationError(Exception):
        pass

    client.errors["search"] = AuthenticationError("bad key")
    with pytest.raises(AuthenticationError):
        runtime.memory.search("q", user_id="u_1", agent_id="a1")

    client.errors["add"] = NotSupportedError("install mem0ai")
    with pytest.raises(NotSupportedError):
        runtime.memory.add("fact", user_id="u_1", agent_id="a1")


def test_fail_closed_raises(make_runtime, fake_mem0, tmp_path):
    path = write_json(
        tmp_path / "mem0.json", mem0_config(tmp_path, defaults={"failOpen": False})
    )
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    client = runtime.memory.getClient()
    client.errors["search"] = httpx.ConnectError("unreachable")

    with pytest.raises(httpx.ConnectError):
        runtime.memory.search("q", user_id="u_1", agent_id="a1")


def test_get_list_and_delete_errors_are_never_swallowed(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.errors["get"] = RuntimeError("get boom")
    client.errors["get_all"] = RuntimeError("list boom")

    with pytest.raises(RuntimeError, match="get boom"):
        runtime.memory.get("m1", user_id="u_1", agent_id="a1")
    with pytest.raises(RuntimeError, match="get boom"):
        runtime.memory.delete("m1", user_id="u_1", agent_id="a1")
    with pytest.raises(RuntimeError, match="list boom"):
        runtime.memory.list(user_id="u_1", agent_id="a1")


def test_missing_api_key_file_degrades_when_fail_open(make_runtime, fake_mem0, tmp_path):
    cfg = mem0_config(tmp_path, apiKeyFile=str(tmp_path / "absent-key"))
    path = write_json(tmp_path / "mem0.json", cfg)
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})

    assert runtime.memory.search("q", user_id="u_1", agent_id="a1") == []
    with pytest.raises(ConfigurationError, match="apiKeyFile is not readable"):
        runtime.memory.getClient()


def test_missing_api_key_file_raises_when_fail_closed(make_runtime, fake_mem0, tmp_path):
    cfg = mem0_config(
        tmp_path,
        apiKeyFile=str(tmp_path / "absent-key"),
        defaults={"failOpen": False},
    )
    path = write_json(tmp_path / "mem0.json", cfg)
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})

    with pytest.raises(ConfigurationError, match="apiKeyFile is not readable"):
        runtime.memory.search("q", user_id="u_1", agent_id="a1")


# ── config reload / validation ──────────────────────────────────────


def test_config_reloads_when_the_file_changes(make_runtime, fake_mem0, tmp_path):
    path = write_json(tmp_path / "mem0.json", mem0_config(tmp_path))
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})

    first = runtime.memory.getClient()
    assert first.host == "https://mem0.test"

    write_json(
        tmp_path / "mem0.json",
        mem0_config(tmp_path, endpoint="https://mem0-new.test", namespace="other-ns"),
    )
    second = runtime.memory.getClient()
    assert second is not first
    assert second.host == "https://mem0-new.test"
    assert (
        second.client.headers[mem0_adapter.MEM0_NAMESPACE_HEADER] == "other-ns"
    )


def test_broken_config_keeps_the_last_good_snapshot(make_runtime, fake_mem0, tmp_path):
    path = write_json(tmp_path / "mem0.json", mem0_config(tmp_path))
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    first = runtime.memory.getClient()

    path.write_text("{not json", encoding="utf-8")

    again = runtime.memory.getClient()
    assert again is first
    assert runtime.memory.last_reload_error
    assert "JSONDecodeError" in runtime.memory.last_reload_error


def test_first_broken_config_raises_configuration_error(make_runtime, fake_mem0, tmp_path):
    path = tmp_path / "mem0.json"
    path.write_text("{not json", encoding="utf-8")
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})

    with pytest.raises(ConfigurationError, match="invalid memory config"):
        runtime.memory.getClient()


def test_unsupported_version_and_self_hosted_mode(make_runtime, fake_mem0, tmp_path):
    bad_version = write_json(
        tmp_path / "v2.json", mem0_config(tmp_path, version=2)
    )
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(bad_version)})
    with pytest.raises(ConfigurationError, match="unsupported memory config version"):
        runtime.memory.getClient()

    self_hosted = write_json(
        tmp_path / "self.json", mem0_config(tmp_path, mode="self_hosted")
    )
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(self_hosted)})
    with pytest.raises(NotSupportedError, match="self_hosted"):
        runtime.memory.getClient()


def test_config_file_without_endpoint_uses_bootstrap_host(make_runtime, fake_mem0, tmp_path):
    cfg = mem0_config(tmp_path)
    cfg.pop("endpoint")
    path = write_json(tmp_path / "mem0.json", cfg)
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})

    assert runtime.memory.config.endpoint == BOOTSTRAP_PAYLOAD["memory"]["host"]


def test_parse_config_defaults_and_unknown_fields():
    config = parse_config(
        {
            "version": 1,
            "mode": "platform",
            "endpoint": "https://mem0.test",
            "namespace": " acme ",
            "unknown": {"ignored": True},
        },
        source="file",
    )
    assert config.namespace == "acme"
    assert config.defaults == MemoryDefaults()


def test_parse_config_rejects_bad_defaults():
    with pytest.raises(ConfigurationError, match="topK"):
        parse_config(
            {"version": 1, "mode": "platform", "defaults": {"topK": 0}},
            source="file",
        )
    with pytest.raises(ConfigurationError, match="failOpen"):
        parse_config(
            {"version": 1, "mode": "platform", "defaults": {"failOpen": "yes"}},
            source="file",
        )


# ── telemetry / packaging ───────────────────────────────────────────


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


def test_scope_headers_are_sent_on_get_and_delete_and_restored(make_runtime, fake_mem0):
    runtime = make_runtime()
    client = runtime.memory.getClient()

    runtime.memory.get("m1", user_id="u_1", agent_id="a1")
    assert client.calls[-1]["headers"]["x-mem0-user-id"] == "u_1"
    assert client.calls[-1]["headers"]["x-mem0-agent-id"] == "a1"
    assert "x-mem0-user-id" not in client.client.headers

    runtime.memory.delete("m1", user_id="u_1", agent_id="a1")
    for call in client.calls[-2:]:
        assert call["headers"]["x-mem0-user-id"] == "u_1"
        assert call["headers"]["x-mem0-agent-id"] == "a1"
    assert "x-mem0-user-id" not in client.client.headers


def test_top_k_is_a_hard_cap_for_search_and_list(make_runtime, fake_mem0, tmp_path):
    path = write_json(tmp_path / "mem0.json", mem0_config(tmp_path))
    runtime = make_runtime(env={"MEM0_CONFIG_PATH": str(path)})
    client = runtime.memory.getClient()

    runtime.memory.search("q", user_id="u_1", agent_id="a1", limit=99)
    assert client.calls[-1]["top_k"] == 7  # config topK
    runtime.memory.search("q", user_id="u_1", agent_id="a1", limit=3)
    assert client.calls[-1]["top_k"] == 3

    runtime.memory.list(user_id="u_1", agent_id="a1", limit=99)
    assert client.calls[-1]["page_size"] == 7

    with pytest.raises(ValidationError, match="positive integer"):
        runtime.memory.search("q", user_id="u_1", agent_id="a1", limit=0)


# ── review: error classification, scope headers, preflight ──────────


def test_real_mem0_error_hierarchy_is_not_treated_as_availability(
    make_runtime, fake_mem0
):
    class MemoryError(Exception):
        pass

    class AuthenticationError(MemoryError):
        pass

    runtime = make_runtime()
    client = runtime.memory.getClient()
    client.errors["search"] = AuthenticationError("bad token")
    with pytest.raises(AuthenticationError):
        runtime.memory.search("q", user_id="u_1", agent_id="a1")

    client.errors["search"] = MemoryError("server error 500")
    assert runtime.memory.search("q", user_id="u_1", agent_id="a1") == []


def test_scope_headers_are_per_request_and_never_on_client_defaults(
    make_runtime, fake_mem0
):
    runtime = make_runtime()
    client = runtime.memory.getClient()
    assert "x-mem0-user-id" not in client.client.headers

    runtime.memory.get("m1", user_id="u_1", agent_id="a1")
    assert "x-mem0-user-id" not in client.client.headers

    token = mem0_adapter.bind_scope_headers({"X-Mem0-User-Id": "u_9"})
    try:
        request = httpx.Request("GET", "https://mem0.test/v1/memories/m1/")
        for outbound in client.client.auth.sync_auth_flow(request):
            pass
        assert outbound.headers["X-Mem0-User-Id"] == "u_9"
    finally:
        mem0_adapter.reset_scope_headers(token)

    request = httpx.Request("GET", "https://mem0.test/v1/memories/m1/")
    for outbound in client.client.auth.sync_auth_flow(request):
        pass
    assert "X-Mem0-User-Id" not in outbound.headers


def test_preflight_keeps_availability_distinguishable():
    def client_for(status):
        return httpx.Client(
            base_url="https://mem0.test",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(status, json={"detail": "x"})
            ),
        )

    mem0_adapter._preflight_ping(client_for(200))
    with pytest.raises(mem0_adapter.Mem0EndpointUnavailable):
        mem0_adapter._preflight_ping(client_for(503))
    with pytest.raises(ConfigurationError):
        mem0_adapter._preflight_ping(client_for(401))


def test_preflight_unavailable_degrades_only_search_and_remember(
    make_runtime, fake_mem0, monkeypatch
):
    def unavailable(client):
        raise mem0_adapter.Mem0EndpointUnavailable("endpoint down")

    monkeypatch.setattr(mem0_adapter, "_preflight_ping", unavailable)
    runtime = make_runtime()
    assert runtime.memory.search("q", user_id="u_1", agent_id="a1") == []
    assert runtime.memory.add("fact", user_id="u_1", agent_id="a1") is None
    with pytest.raises(ConfigurationError):
        runtime.memory.getClient()
    with pytest.raises(ConfigurationError):
        runtime.memory.get("m1", user_id="u_1", agent_id="a1")
