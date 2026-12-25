# -*- coding: utf-8 -*-
"""Bootstrap: discover per-module endpoints from ``GET /v1/sdk/config``.

Users configure only ``url`` + ``api_key``. Everything else - the E2B control
plane, the AgentScope sandbox-manager, the otel/identity/gateway bases - is
published by the platform so private deployments can reroute without an SDK
release.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field

from .errors import ConfigurationError
from .transport import Transport

BOOTSTRAP_PATH = "/v1/sdk/config"

#: Module modes this SDK knows how to drive.
SANDBOX_MODE_E2B = "e2b"
BROWSER_MODE_AGENTSCOPE = "agentscope"
CODE_MODE_AGENTSCOPE = "agentscope"
MEMORY_MODE_MEM0 = "mem0"


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=False)


class SandboxEndpointConfig(_Model):
    """Where the E2B-compatible control and data planes live."""

    mode: str = SANDBOX_MODE_E2B
    domain: Optional[str] = None
    api_url: Optional[str] = None
    sandbox_url: Optional[str] = None
    api_key: Optional[str] = None


class AgentScopeEndpointConfig(_Model):
    """Where the AgentScope sandbox-manager protocol is served."""

    mode: str = BROWSER_MODE_AGENTSCOPE
    manager_url: Optional[str] = None
    bearer_token: Optional[str] = None
    templates: Dict[str, str] = Field(default_factory=dict)


class ModuleEndpointConfig(_Model):
    """A plain ``base_url`` module (otel, identity, gateway)."""

    base_url: Optional[str] = None


class Mem0EndpointConfig(_Model):
    """Where the mem0-compatible memory API is served."""

    mode: str = MEMORY_MODE_MEM0
    host: Optional[str] = None
    api_key: Optional[str] = None
    namespace: Optional[str] = None
    defaults: Dict[str, Any] = Field(default_factory=dict)


class BootstrapConfig(_Model):
    """Parsed ``GET /v1/sdk/config`` response."""

    sandbox: Optional[SandboxEndpointConfig] = None
    browser: Optional[AgentScopeEndpointConfig] = None
    codeinter: Optional[AgentScopeEndpointConfig] = None
    otel: Optional[ModuleEndpointConfig] = None
    identity: Optional[ModuleEndpointConfig] = None
    gateway: Optional[ModuleEndpointConfig] = None
    memory: Optional[Mem0EndpointConfig] = None
    expires_at: Optional[datetime] = None

    @classmethod
    def parse(cls, payload: Mapping[str, Any]) -> "BootstrapConfig":
        """Validate a raw bootstrap payload."""
        if not isinstance(payload, Mapping):
            raise ConfigurationError(
                f"bootstrap response must be a JSON object, got {type(payload).__name__}"
            )
        data: Dict[str, Any] = dict(payload)
        data["expires_at"] = _parse_datetime(data.get("expires_at"))
        try:
            return cls.model_validate(data)
        except Exception as exc:  # pydantic.ValidationError and friends
            raise ConfigurationError(f"invalid bootstrap response: {exc}") from exc

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        """Whether the cached bootstrap should be refreshed."""
        if self.expires_at is None:
            return False
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current >= self.expires_at


class BootstrapLoader:
    """Fetches and caches the bootstrap document."""

    def __init__(
        self,
        transport: Transport,
        *,
        path: str = BOOTSTRAP_PATH,
        clock: Any = None,
    ) -> None:
        self._transport = transport
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: Optional[BootstrapConfig] = None

    @property
    def cached(self) -> Optional[BootstrapConfig]:
        return self._cached

    def get(self, *, force: bool = False) -> BootstrapConfig:
        """Return a fresh-enough bootstrap document, fetching when needed."""
        with self._lock:
            cached = self._cached
            if cached is not None and not force and not cached.is_expired(self._now()):
                return cached
            payload = self._transport.request("GET", self._path)
            config = BootstrapConfig.parse(payload or {})
            self._cached = config
            return config

    def refresh(self) -> BootstrapConfig:
        """Force a reload.

        Refreshing only affects endpoints used by *new* handles. E2B sandboxes
        and AgentScope sandboxes created earlier keep the credentials and URLs
        they were bound to, and must be recreated after a reroute.
        """
        return self.get(force=True)

    def require_sandbox(self) -> SandboxEndpointConfig:
        """Return the sandbox config or explain why the module is unavailable."""
        config = self.get()
        if config.sandbox is None:
            raise ConfigurationError(
                "the platform did not publish a sandbox endpoint in bootstrap"
            )
        if config.sandbox.mode != SANDBOX_MODE_E2B:
            raise ConfigurationError(
                f"sandbox mode {config.sandbox.mode!r} is not supported by this SDK "
                f"version (expected {SANDBOX_MODE_E2B!r}); no silent fallback"
            )
        return config.sandbox

    def require_agentscope(self, module: str) -> AgentScopeEndpointConfig:
        """Return the AgentScope config for ``browser`` or ``codeinter``."""
        config = self.get()
        endpoint = getattr(config, module, None)
        if endpoint is None:
            raise ConfigurationError(
                f"the platform did not publish a {module} endpoint in bootstrap"
            )
        if endpoint.mode != BROWSER_MODE_AGENTSCOPE:
            raise ConfigurationError(
                f"{module} mode {endpoint.mode!r} is not supported by this SDK "
                f"version (expected {BROWSER_MODE_AGENTSCOPE!r}); no silent fallback"
            )
        if not endpoint.manager_url:
            raise ConfigurationError(f"{module} bootstrap is missing manager_url")
        return endpoint

    def module_base_url(self, module: str) -> Optional[str]:
        """Return the published base URL of a plain module, if any."""
        config = self.get()
        endpoint = getattr(config, module, None)
        return getattr(endpoint, "base_url", None) if endpoint else None

    def require_mem0(self) -> Mem0EndpointConfig:
        """Return the memory config or explain why the module is unavailable."""
        config = self.get()
        endpoint = config.memory
        if endpoint is None:
            raise ConfigurationError(
                "the platform did not publish a memory endpoint in bootstrap"
            )
        if endpoint.mode != MEMORY_MODE_MEM0:
            raise ConfigurationError(
                f"memory mode {endpoint.mode!r} is not supported by this SDK "
                f"version (expected {MEMORY_MODE_MEM0!r}); no silent fallback"
            )
        if not endpoint.host:
            raise ConfigurationError(
                "memory bootstrap is missing host; the SDK never falls back to "
                "the public mem0 API"
            )
        return endpoint

    def _now(self) -> Optional[datetime]:
        if self._clock is None:
            return None
        return self._clock()


__all__ = [
    "BOOTSTRAP_PATH",
    "MEMORY_MODE_MEM0",
    "AgentScopeEndpointConfig",
    "BootstrapConfig",
    "BootstrapLoader",
    "Mem0EndpointConfig",
    "ModuleEndpointConfig",
    "SandboxEndpointConfig",
]
