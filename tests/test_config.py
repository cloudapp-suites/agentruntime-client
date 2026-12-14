# -*- coding: utf-8 -*-
"""Configuration resolution and secret handling."""
from __future__ import annotations

import pytest

from apasara_agentruntime import ConfigurationError, RuntimeConfig

ENV = {
    "AGENTRUNTIME_URL": "https://from-env.test",
    "AGENTRUNTIME_API_KEY": "sk-env-key",
    "AGENTRUNTIME_WORKSPACE_ID": "ws-env",
    "AGENTRUNTIME_TIMEOUT": "12.5",
    "AGENTRUNTIME_MAX_RETRIES": "4",
}


def test_arguments_win_over_environment():
    config = RuntimeConfig.resolve(
        "https://explicit.test",
        "sk-explicit",
        workspace_id="ws-explicit",
        env=dict(ENV),
    )
    assert config.url == "https://explicit.test"
    assert config.api_key == "sk-explicit"
    assert config.workspace_id == "ws-explicit"


def test_environment_fallback():
    config = RuntimeConfig.resolve(env=dict(ENV))
    assert config.base_url == "https://from-env.test"
    assert config.api_key == "sk-env-key"
    assert config.workspace_id == "ws-env"
    assert config.timeout == 12.5
    assert config.max_retries == 4


def test_missing_api_key_is_rejected():
    with pytest.raises(ConfigurationError, match="api_key"):
        RuntimeConfig.resolve("https://explicit.test", env={})


def test_missing_url_is_rejected():
    with pytest.raises(ConfigurationError, match="url"):
        RuntimeConfig.resolve(api_key="sk-x", env={})


def test_plain_http_requires_opt_in():
    with pytest.raises(ConfigurationError, match="allow_insecure"):
        RuntimeConfig.resolve("http://local.test", "sk-x", env={})
    config = RuntimeConfig.resolve("http://local.test", "sk-x", allow_insecure=True, env={})
    assert config.base_url == "http://local.test"


def test_non_http_scheme_is_rejected():
    with pytest.raises(ConfigurationError, match="http"):
        RuntimeConfig.resolve("ftp://host", "sk-x", env={})


def test_invalid_numeric_environment():
    broken = dict(ENV, AGENTRUNTIME_TIMEOUT="abc")
    with pytest.raises(ConfigurationError, match="number"):
        RuntimeConfig.resolve(env=broken)
    broken_retries = dict(ENV, AGENTRUNTIME_MAX_RETRIES="-1")
    with pytest.raises(ConfigurationError, match="negative"):
        RuntimeConfig.resolve(env=broken_retries)


def test_base_url_strips_trailing_slash():
    config = RuntimeConfig.resolve("https://host.test/", "sk-x", env={})
    assert config.base_url == "https://host.test"


def test_headers_include_auth_workspace_and_user_agent():
    config = RuntimeConfig.resolve(
        "https://host.test",
        "sk-x",
        workspace_id="ws-1",
        default_headers={"X-Trace": "1"},
        user_agent="custom/1.0",
        env={},
    )
    headers = config.headers()
    assert headers["Authorization"] == "Bearer sk-x"
    assert headers["X-Workspace-Id"] == "ws-1"
    assert headers["User-Agent"] == "custom/1.0"
    assert headers["X-Trace"] == "1"


def test_repr_and_redacted_hide_the_api_key():
    config = RuntimeConfig.resolve("https://host.test", "sk-secret", env={})
    assert "sk-secret" not in repr(config)
    assert config.redacted()["api_key"] == "***"
