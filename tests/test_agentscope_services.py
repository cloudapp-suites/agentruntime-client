# -*- coding: utf-8 -*-
"""Browser and code-interpreter services on top of the AgentScope sandbox SDK."""
from __future__ import annotations

import re

import pytest

from apasara_agentruntime import (
    ConfigurationError,
    NotSupportedError,
    SandboxReleaseError,
    UpstreamSDKError,
)
from conftest import (
    BOOTSTRAP_PAYLOAD,
    FakeBaseSandbox,
    FakeBrowserSandbox,
    FakeSandboxManager,
    Platform,
)

HEX32 = re.compile(r"^[0-9a-f]{32}$")


def last_manager() -> FakeSandboxManager:
    return FakeSandboxManager.instances[-1]


# ── creation ────────────────────────────────────────────────────────


def test_browser_create_maps_template_and_binds_the_manager(make_runtime, fake_agentscope):
    runtime = make_runtime()
    browser = runtime.browser.create(template="chromium-headless")

    manager = last_manager()
    assert manager.base_url == BOOTSTRAP_PAYLOAD["browser"]["manager_url"]
    assert manager.bearer_token == "sk-test-key"

    assert len(manager.create_calls) == 1
    call = manager.create_calls[0]
    assert call["sandbox_type"] == "browser"
    assert call["meta"]["timeout"] == 900
    assert HEX32.match(call["meta"]["session_ctx_id"])

    assert isinstance(browser, FakeBrowserSandbox)
    assert type(browser).__name__ == "ManagedBrowserSandbox"
    assert browser.sandbox_id == "sbx-as-1"
    assert browser.started == 1
    assert browser.fs is not None


def test_code_interpreter_defaults(make_runtime, fake_agentscope):
    runtime = make_runtime()
    code = runtime.codeinter.create()

    manager = last_manager()
    assert manager.create_calls[0]["sandbox_type"] == "base"
    assert manager.create_calls[0]["meta"]["timeout"] == 600
    assert isinstance(code, FakeBaseSandbox)
    assert code.run_ipython_cell("print(1)")["isError"] is False
    assert manager.tool_calls[-1]["tool_name"] == "run_ipython_cell"


def test_unknown_template_is_passed_through(make_runtime, fake_agentscope):
    runtime = make_runtime()
    runtime.browser.create(template="gpu-browser")
    assert last_manager().create_calls[0]["sandbox_type"] == "gpu-browser"


def test_session_context_and_metadata_are_forwarded(make_runtime, fake_agentscope):
    runtime = make_runtime()
    runtime.browser.create(
        session_ctx_id="ctx-42",
        timeout=120,
        metadata={"team": "search"},
    )
    meta = last_manager().create_calls[0]["meta"]
    assert meta == {
        "session_ctx_id": "ctx-42",
        "timeout": 120,
        "metadata": {"team": "search"},
    }


def test_bootstrap_bearer_token_wins_over_the_api_key(make_runtime, fake_agentscope):
    payload = {
        **BOOTSTRAP_PAYLOAD,
        "browser": {**BOOTSTRAP_PAYLOAD["browser"], "bearer_token": "as-short-lived"},
    }
    runtime = make_runtime(Platform(bootstrap=payload))
    browser = runtime.browser.create()

    assert last_manager().bearer_token == "as-short-lived"
    assert browser.bearer_token == "as-short-lived"


def test_non_positive_timeout_is_rejected(make_runtime, fake_agentscope):
    runtime = make_runtime()
    with pytest.raises(ConfigurationError, match="greater than 0"):
        runtime.browser.create(timeout=0)


def test_non_string_template_is_rejected(make_runtime, fake_agentscope):
    runtime = make_runtime()
    with pytest.raises(ConfigurationError, match="must be a string"):
        runtime.browser.create(template=123)


def test_invalid_template_mapping_is_rejected(make_runtime, fake_agentscope):
    payload = {
        **BOOTSTRAP_PAYLOAD,
        "browser": {**BOOTSTRAP_PAYLOAD["browser"], "templates": {"browser": "   "}},
    }
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="invalid sandbox type"):
        runtime.browser.create()


# ── upstream failures must not look like sandboxes ──────────────────


def test_error_string_from_create_from_pool_raises(
    make_runtime, fake_agentscope, monkeypatch
):
    monkeypatch.setattr(
        FakeSandboxManager,
        "create_from_pool",
        lambda self, sandbox_type=None, meta=None: "Error: HTTP 403 Forbidden",
    )
    runtime = make_runtime()
    with pytest.raises(UpstreamSDKError, match="403"):
        runtime.browser.create()


def test_non_string_identity_raises(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(
        FakeSandboxManager,
        "create_from_pool",
        lambda self, sandbox_type=None, meta=None: {"id": "sbx"},
    )
    runtime = make_runtime()
    with pytest.raises(UpstreamSDKError, match="expected a sandbox identity string"):
        runtime.browser.create()


def test_empty_identity_raises(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(
        FakeSandboxManager,
        "create_from_pool",
        lambda self, sandbox_type=None, meta=None: "   ",
    )
    runtime = make_runtime()
    with pytest.raises(UpstreamSDKError):
        runtime.browser.create()


# ── release cannot fail silently ────────────────────────────────────


def test_close_releases_once_and_marks_closed(make_runtime, fake_agentscope):
    runtime = make_runtime()
    browser = runtime.browser.create()

    browser.close()
    assert browser.is_closed is True
    assert last_manager().release_calls == ["sbx-as-1"]

    browser.close()
    assert last_manager().release_calls == ["sbx-as-1"]


def test_unconfirmed_release_raises(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(FakeSandboxManager, "release", lambda self, identity: False)
    runtime = make_runtime()
    browser = runtime.browser.create()

    with pytest.raises(SandboxReleaseError, match="was not confirmed"):
        browser.close()
    assert browser.is_closed is False


def test_release_error_string_raises(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(
        FakeSandboxManager, "release", lambda self, identity: "Error: pool full"
    )
    runtime = make_runtime()
    browser = runtime.browser.create()

    with pytest.raises(SandboxReleaseError, match="pool full"):
        browser.release()


def test_context_manager_closes_strictly(make_runtime, fake_agentscope):
    runtime = make_runtime()
    with runtime.browser.create() as browser:
        assert browser.is_closed is False
    assert browser.is_closed is True
    assert last_manager().release_calls == ["sbx-as-1"]


def test_service_kill_uses_the_strict_release(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(FakeSandboxManager, "release", lambda self, identity: None)
    runtime = make_runtime()
    with pytest.raises(SandboxReleaseError):
        runtime.browser.kill("sbx-as-9")


# ── manager operations ──────────────────────────────────────────────


def test_manager_queries_are_unwrapped(make_runtime, fake_agentscope):
    runtime = make_runtime()
    service = runtime.browser

    assert service.get_info("sbx-as-1") == {
        "container_name": "sbx-as-1",
        "state": "RUNNING",
    }
    assert service.get_status("sbx-as-1") == "RUNNING"
    assert "browser" in service.list_tools("sbx-as-1")
    result = service.call_tool("sbx-as-1", "browser_snapshot", {})
    assert result["isError"] is False


def test_manager_error_string_raises(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(
        FakeSandboxManager, "get_info", lambda self, identity: "Error: not found"
    )
    runtime = make_runtime()
    with pytest.raises(UpstreamSDKError, match="not found"):
        runtime.browser.get_info("sbx-as-1")


def test_non_object_info_raises(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(FakeSandboxManager, "get_info", lambda self, identity: "running")
    runtime = make_runtime()
    with pytest.raises(NotSupportedError, match="expected an object"):
        runtime.browser.get_info("sbx-as-1")


def test_handle_tool_calls_reach_the_manager(make_runtime, fake_agentscope):
    runtime = make_runtime()
    browser = runtime.browser.create()
    browser.browser_navigate("https://example.com")

    call = last_manager().tool_calls[-1]
    assert call["identity"] == "sbx-as-1"
    assert call["tool_name"] == "browser_navigate"
    assert call["arguments"] == {"url": "https://example.com"}


def test_manager_is_cached_until_the_bootstrap_changes(make_runtime, fake_agentscope):
    platform = Platform()
    runtime = make_runtime(platform)

    runtime.browser.create()
    first = last_manager()
    runtime.browser.create()
    assert last_manager() is first

    platform.bootstrap_payload = {
        **BOOTSTRAP_PAYLOAD,
        "browser": {
            **BOOTSTRAP_PAYLOAD["browser"],
            "manager_url": "https://rerouted.test/_agentscope",
        },
    }
    runtime.refresh_config()
    runtime.browser.create()

    assert last_manager() is not first
    assert last_manager().base_url == "https://rerouted.test/_agentscope"


# ── connect & timeout verification ──────────────────────────────────


def test_connect_does_not_create_a_sandbox(make_runtime, fake_agentscope):
    runtime = make_runtime()
    browser = runtime.browser.connect("sbx-existing")

    assert browser.sandbox_id == "sbx-existing"
    assert browser.started == 1
    assert FakeSandboxManager.instances[-1].create_calls == []


def test_connect_requires_an_id(make_runtime, fake_agentscope):
    runtime = make_runtime()
    with pytest.raises(ConfigurationError, match="sandbox_id is required"):
        runtime.browser.connect("")


def test_verify_timeout_accepts_a_confirmed_ttl(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(
        FakeSandboxManager, "get_info", lambda self, identity: {"timeout": 120}
    )
    runtime = make_runtime()
    browser = runtime.browser.create(timeout=120, verify_timeout=True)
    assert browser.sandbox_id == "sbx-as-1"


def test_verify_timeout_rejects_an_ignored_ttl(make_runtime, fake_agentscope):
    runtime = make_runtime()
    with pytest.raises(NotSupportedError, match="did not confirm timeout"):
        runtime.browser.create(timeout=120, verify_timeout=True)


def test_verify_timeout_reads_nested_meta(make_runtime, fake_agentscope, monkeypatch):
    monkeypatch.setattr(
        FakeSandboxManager,
        "get_info",
        lambda self, identity: {"meta": {"timeout": 300}},
    )
    runtime = make_runtime()
    assert runtime.browser.create(timeout=300, verify_timeout=True)


def test_repr_names_the_module(make_runtime, fake_agentscope):
    runtime = make_runtime()
    assert repr(runtime.browser) == (
        "BrowserService(module='browser', sandbox_class='BrowserSandbox', native=True)"
    )


def test_failed_ttl_verification_rolls_back_the_allocation(make_runtime, fake_agentscope):
    runtime = make_runtime()
    with pytest.raises(NotSupportedError):
        runtime.browser.create(timeout=60, verify_timeout=True)
    assert last_manager().release_calls == ["sbx-as-1"]


def test_handle_releases_through_the_allocating_manager_after_reroute(
    make_runtime, fake_agentscope
):
    platform = Platform()
    runtime = make_runtime(platform)
    first = runtime.browser.create()
    manager_a = last_manager()

    platform.bootstrap_payload = {
        **BOOTSTRAP_PAYLOAD,
        "browser": {
            **BOOTSTRAP_PAYLOAD["browser"],
            "manager_url": "https://agentruntime.test/_agentscope-b",
        },
    }
    runtime.refresh_config()
    second = runtime.browser.create()
    manager_b = last_manager()
    assert manager_b is not manager_a

    first.close()
    assert manager_a.release_calls == ["sbx-as-1"]
    assert manager_b.release_calls == []
    second.close()
    assert manager_b.release_calls == ["sbx-as-1"]
