# -*- coding: utf-8 -*-
"""Bootstrap discovery, caching and module gating."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from apasara_agentruntime import ConfigurationError
from conftest import BOOTSTRAP_PAYLOAD, Platform, future, past


def test_bootstrap_is_fetched_once_and_cached(make_runtime):
    runtime = make_runtime()
    first = runtime.bootstrap_config
    second = runtime.bootstrap_config
    assert first is second
    assert len(runtime.platform.bootstrap_calls) == 1
    assert first.sandbox.mode == "e2b"
    assert first.browser.manager_url.endswith("/_agentscope")


def test_expired_bootstrap_is_refetched(make_runtime):
    payload = dict(BOOTSTRAP_PAYLOAD, expires_at=past(minutes=1))
    runtime = make_runtime(Platform(bootstrap=payload))
    runtime.bootstrap_config
    runtime.bootstrap_config
    assert len(runtime.platform.bootstrap_calls) == 2


def test_refresh_config_forces_reload(make_runtime):
    runtime = make_runtime()
    runtime.bootstrap_config
    refreshed = runtime.refresh_config()
    assert refreshed.sandbox.domain == "agentruntime.test"
    assert len(runtime.platform.bootstrap_calls) == 2


def test_unsupported_sandbox_mode_is_refused(make_runtime):
    payload = dict(BOOTSTRAP_PAYLOAD, sandbox={"mode": "custom", "domain": "x.test"})
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="no silent fallback"):
        runtime.sandbox.native_client


def test_missing_sandbox_section_is_refused(make_runtime):
    payload = {key: value for key, value in BOOTSTRAP_PAYLOAD.items() if key != "sandbox"}
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="did not publish a sandbox endpoint"):
        runtime.sandbox.native_client


def test_missing_agentscope_manager_url_is_refused(make_runtime):
    payload = dict(BOOTSTRAP_PAYLOAD, browser={"mode": "agentscope", "templates": {}})
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="manager_url"):
        runtime.browser.create()


def test_unsupported_browser_mode_is_refused(make_runtime):
    payload = dict(BOOTSTRAP_PAYLOAD, browser={"mode": "playwright", "manager_url": "https://x"})
    runtime = make_runtime(Platform(bootstrap=payload))
    with pytest.raises(ConfigurationError, match="no silent fallback"):
        runtime.browser.create()


def test_module_base_urls_come_from_bootstrap(make_runtime):
    runtime = make_runtime()
    assert runtime.identity._base_url() == "https://agentruntime.test/v1/identity"
    assert runtime.gateway._base_url() == "https://agentruntime.test/v1/gateways"
    assert runtime.otel._base_url() == "https://agentruntime.test/v1/otel"


def test_module_base_urls_fall_back_to_entry_point(make_runtime):
    payload = {key: value for key, value in BOOTSTRAP_PAYLOAD.items() if key not in {"otel", "identity", "gateway"}}
    runtime = make_runtime(Platform(bootstrap=payload))
    assert runtime.identity._base_url() == "https://agentruntime.test/v1/identity"
    assert runtime.otel._base_url() == "https://agentruntime.test/v1/otel"


def test_invalid_bootstrap_payload_is_rejected(make_runtime):
    runtime = make_runtime(Platform(bootstrap={"sandbox": "not-an-object"}))
    with pytest.raises(ConfigurationError, match="invalid bootstrap response"):
        runtime.bootstrap_config


def test_expiry_without_timestamp_never_expires():
    from apasara_agentruntime.bootstrap import BootstrapConfig

    config = BootstrapConfig.parse(dict(BOOTSTRAP_PAYLOAD))
    assert config.expires_at is None
    assert config.is_expired() is False
    later = datetime.now(timezone.utc) + timedelta(days=1)
    assert config.is_expired(later) is False


def test_expiry_uses_published_timestamp():
    from apasara_agentruntime.bootstrap import BootstrapConfig

    config = BootstrapConfig.parse(dict(BOOTSTRAP_PAYLOAD, expires_at=future(minutes=-1)))
    assert config.is_expired() is True
