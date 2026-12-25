# -*- coding: utf-8 -*-
"""mem0 adapter: bind the official ``mem0`` client to platform endpoints.

The memory module is a pass-through: ``runtime.memory.getClient()`` returns a
real ``mem0.MemoryClient`` whose host, key and tenant namespace come from the
platform bootstrap or the platform-injected ``MEM0_CONFIG_PATH`` file. Nothing
here re-implements mem0 semantics.
"""
from __future__ import annotations

import os
from contextvars import ContextVar, Token
from types import ModuleType
from typing import Any, Dict, Mapping, Optional

import httpx

from ..errors import ConfigurationError, NotSupportedError

MEM0_INSTALL_HINT = (
    "the 'mem0ai' package is required for runtime.memory; "
    "install with: pip install 'apasara-agentruntime[memory]'"
)

#: mem0 reads this at import time, so it must be set before the first import.
MEM0_TELEMETRY_ENV = "MEM0_TELEMETRY"

#: Header carrying the platform tenant namespace; mem0 has no namespace wire
#: field, so the compatible layer reads it from here.
MEM0_NAMESPACE_HEADER = "X-Mem0-Namespace"

#: Statuses that mean the memory service is temporarily unavailable.
_UNAVAILABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

_SCOPE_HEADERS: ContextVar[Optional[Mapping[str, str]]] = ContextVar(
    "agentruntime_mem0_scope_headers", default=None
)


class Mem0EndpointUnavailable(ConfigurationError):
    """The memory endpoint could not be reached or is temporarily unavailable."""


class _ScopedHeadersAuth(httpx.Auth):
    """Adds the active scope headers per request via a context variable.

    Scope headers never touch the client's default headers, so a native call
    on the same shared client cannot observe another request's user/agent.
    """

    def __init__(self) -> None:
        pass

    def _apply(self, request: httpx.Request) -> None:
        scope = _SCOPE_HEADERS.get()
        if scope:
            for key, value in scope.items():
                request.headers[key] = value

    def sync_auth_flow(self, request: httpx.Request):
        self._apply(request)
        yield request

    async def async_auth_flow(self, request: httpx.Request):
        self._apply(request)
        yield request


def bind_scope_headers(headers: Mapping[str, str]) -> Token:
    """Bind request-scoped headers (user/agent) for the current sync call."""
    return _SCOPE_HEADERS.set(dict(headers))


def reset_scope_headers(token: Token) -> None:
    _SCOPE_HEADERS.reset(token)


def current_scope_headers() -> Optional[Dict[str, str]]:
    scope = _SCOPE_HEADERS.get()
    return dict(scope) if scope else None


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


def _preflight_ping(http_client: httpx.Client) -> None:
    """Probe ``GET /v1/ping/`` before mem0 does, preserving the HTTP status.

    mem0's constructor turns any HTTP error into a bare ``ValueError``; doing
    the request ourselves keeps availability failures distinguishable from
    auth or config failures so ``failOpen`` can treat them differently.
    """
    try:
        response = http_client.get("/v1/ping/")
    except httpx.HTTPError as exc:
        raise Mem0EndpointUnavailable(
            f"memory endpoint is unreachable: {type(exc).__name__}"
        ) from exc
    status = response.status_code
    if status in _UNAVAILABLE_STATUSES:
        raise Mem0EndpointUnavailable(
            f"memory endpoint is unavailable (HTTP {status})"
        )
    if status >= 400:
        raise ConfigurationError(
            f"memory endpoint rejected the request (HTTP {status})"
        )


def build_client(
    host: str,
    api_key: str,
    *,
    namespace: Optional[str] = None,
    timeout: Optional[float] = None,
    proxy: Optional[str] = None,
    verify: Any = True,
    extra_headers: Optional[Mapping[str, str]] = None,
    module: Optional[ModuleType] = None,
) -> Any:
    """Build a ``mem0.MemoryClient`` pointed at the platform memory host.

    Args:
        host: Memory API base URL; required, never defaulted to the public API.
        api_key: Platform API key or the value read from ``MEM0_CONFIG_PATH.apiKeyFile``.
        namespace: Tenant namespace, sent as ``X-Mem0-Namespace`` when present.
        timeout: Per-request timeout of the injected HTTP client.
        proxy: Proxy URL for the injected HTTP client.
        verify: TLS verification for the injected HTTP client.
        extra_headers: Added to every request (workspace scope, ...); mem0
            merges its own auth headers on top without dropping these.
        module: Injected ``mem0`` module (tests).

    Raises:
        ConfigurationError: ``host`` is missing.
        ValueError: mem0 rejected the key or the platform ``/v1/ping/`` failed.
    """
    if not host:
        raise ConfigurationError(
            "memory bootstrap must publish 'host'; the SDK never guesses a "
            "mem0 endpoint and never falls back to the public mem0 API"
        )

    mem0_module = module or load_mem0_module()
    factory = client_class(mem0_module)

    headers = dict(extra_headers or {})
    if namespace:
        headers[MEM0_NAMESPACE_HEADER] = namespace

    http_client = httpx.Client(
        base_url=host,
        timeout=timeout if timeout is not None else httpx.Timeout(300.0),
        proxy=proxy,
        verify=verify,
        headers=headers,
        auth=_ScopedHeadersAuth(),
    )
    try:
        _preflight_ping(http_client)
        return factory(api_key=api_key, host=host, client=http_client)
    except BaseException:
        # Nothing owns the injected client when construction fails.
        http_client.close()
        raise


__all__ = [
    "MEM0_INSTALL_HINT",
    "MEM0_NAMESPACE_HEADER",
    "MEM0_ROUTES",
    "MEM0_TELEMETRY_ENV",
    "Mem0EndpointUnavailable",
    "bind_scope_headers",
    "build_client",
    "client_class",
    "current_scope_headers",
    "load_mem0_module",
    "reset_scope_headers",
]
