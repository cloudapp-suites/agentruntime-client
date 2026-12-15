# -*- coding: utf-8 -*-
"""mem0 adapter: bind the official ``mem0`` client to platform endpoints.

The memory module is a pass-through: ``runtime.memory.getClient()`` returns a
real ``mem0.MemoryClient`` whose host is published by the platform bootstrap.
Nothing here re-implements mem0 semantics.
"""
from __future__ import annotations

import os
from types import ModuleType
from typing import Any, Mapping, Optional

import httpx

from ..bootstrap import Mem0EndpointConfig
from ..errors import ConfigurationError, NotSupportedError

MEM0_INSTALL_HINT = (
    "the 'mem0ai' package is required for runtime.memory; "
    "install with: pip install 'apasara-agentruntime[memory]'"
)

#: mem0 reads this at import time, so it must be set before the first import.
MEM0_TELEMETRY_ENV = "MEM0_TELEMETRY"

#: Routes the bound client is expected to call for the v0.1 capability set.
MEM0_ROUTES = (
    "GET /v1/ping/",
    "POST /v3/memories/add/",
    "POST /v3/memories/search/",
    "POST /v3/memories/",
    "GET /v1/memories/{memory_id}/",
    "PUT /v1/memories/{memory_id}/",
    "DELETE /v1/memories/{memory_id}/",
    "DELETE /v1/memories/",
    "GET /v1/memories/{memory_id}/history/",
    "GET /v1/entities/",
)


def load_mem0_module() -> ModuleType:
    """Import ``mem0`` lazily, with telemetry off unless the user opted in.

    mem0 resolves ``MEM0_TELEMETRY`` when its telemetry module is imported and
    sends client events to PostHog by default, so the variable has to be set
    before the import - flipping it afterwards has no effect.
    """
    os.environ.setdefault(MEM0_TELEMETRY_ENV, "false")
    try:
        import mem0  # noqa: PLC0415 - lazy by design
    except ImportError as exc:
        raise NotSupportedError(MEM0_INSTALL_HINT) from exc
    return mem0


def client_class(module: ModuleType) -> Any:
    """Return the ``MemoryClient`` class exposed by the installed mem0."""
    candidate = getattr(module, "MemoryClient", None)
    if candidate is None:  # pragma: no cover - guarded by the version floor
        raise NotSupportedError(
            "the installed 'mem0ai' version does not expose MemoryClient; "
            "upgrade to mem0ai>=2.2"
        )
    return candidate


def build_client(
    endpoint: Mem0EndpointConfig,
    api_key: str,
    *,
    timeout: Optional[float] = None,
    proxy: Optional[str] = None,
    verify: Any = True,
    extra_headers: Optional[Mapping[str, str]] = None,
    module: Optional[ModuleType] = None,
) -> Any:
    """Build a ``mem0.MemoryClient`` pointed at the platform memory host.

    Args:
        endpoint: Memory section of the bootstrap document.
        api_key: Platform API key; the platform must accept it as a mem0 key.
        timeout: Per-request timeout of the injected HTTP client.
        proxy: Proxy URL for the injected HTTP client.
        verify: TLS verification for the injected HTTP client.
        extra_headers: Added to every request (workspace scope, ...); mem0
            merges its own auth headers on top without dropping these.
        module: Injected ``mem0`` module (tests).

    Raises:
        ConfigurationError: The bootstrap published no host.
        ValueError: mem0 rejected the key or the platform ``/v1/ping/`` failed.
    """
    if not endpoint.host:
        raise ConfigurationError(
            "memory bootstrap must publish 'host'; the SDK never guesses a "
            "mem0 endpoint and never falls back to the public mem0 API"
        )

    mem0_module = module or load_mem0_module()
    factory = client_class(mem0_module)

    http_client = httpx.Client(
        timeout=timeout if timeout is not None else httpx.Timeout(300.0),
        proxy=proxy,
        verify=verify,
        headers=dict(extra_headers or {}),
    )
    try:
        return factory(
            api_key=endpoint.api_key or api_key,
            host=endpoint.host,
            client=http_client,
        )
    except BaseException:
        # The mem0 constructor pings /v1/ping/ and raises on failure; nothing
        # owns the injected client in that case.
        http_client.close()
        raise


__all__ = [
    "MEM0_INSTALL_HINT",
    "MEM0_ROUTES",
    "MEM0_TELEMETRY_ENV",
    "build_client",
    "client_class",
    "load_mem0_module",
]
