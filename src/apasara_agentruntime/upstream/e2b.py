# -*- coding: utf-8 -*-
"""E2B adapter: bind the official ``e2b`` client to platform endpoints.

The sandbox module is a pass-through: ``runtime.sandbox.create()`` returns a
real ``e2b.Sandbox`` whose control plane (``/v2/sandboxes``) and envd data
plane are served by the platform. Nothing here re-implements E2B semantics.
"""
from __future__ import annotations

from types import ModuleType
from typing import Any, Dict, Mapping, Optional

from ..bootstrap import SandboxEndpointConfig
from ..errors import ConfigurationError, NotSupportedError

E2B_INSTALL_HINT = (
    "the 'e2b' package is required for runtime.sandbox; "
    "install this SDK with its default dependencies (pip install apasara-agentruntime)"
)

#: Control-plane routes the bound e2b client is expected to call. Published so
#: platform implementers and conformance tests share one source of truth.
E2B_CONTROL_ROUTES = (
    "POST /v2/sandboxes",
    "GET /v2/sandboxes",
    "GET /v2/sandboxes/{sandbox_id}",
    "DELETE /v2/sandboxes/{sandbox_id}",
    "POST /v2/sandboxes/{sandbox_id}/connect",
    "POST /v2/sandboxes/{sandbox_id}/timeout",
)

#: Headers the bound client puts on every sandbox data-plane request.
E2B_SANDBOX_HEADERS = ("E2b-Sandbox-Id", "E2b-Sandbox-Port", "X-Access-Token")


def load_e2b_module() -> ModuleType:
    """Import ``e2b`` lazily so unrelated modules stay cheap to import."""
    try:
        import e2b  # noqa: PLC0415 - lazy by design
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise NotSupportedError(E2B_INSTALL_HINT) from exc
    return e2b


def client_class(module: ModuleType) -> Any:
    """Return the ``E2B`` client class, which binds connection parameters."""
    candidate = getattr(module, "E2B", None)
    if candidate is None:  # pragma: no cover - guarded by the version floor
        raise NotSupportedError(
            "the installed 'e2b' version does not expose the E2B client class; "
            "upgrade to e2b>=2.67"
        )
    return candidate


def build_client(
    endpoint: SandboxEndpointConfig,
    api_key: str,
    *,
    extra_headers: Optional[Mapping[str, str]] = None,
    request_timeout: Optional[float] = None,
    retries: Optional[int] = None,
    proxy: Optional[str] = None,
    module: Optional[ModuleType] = None,
) -> Any:
    """Build an ``e2b.E2B`` client pointed at the platform endpoints.

    Args:
        endpoint: Sandbox section of the bootstrap document.
        api_key: Platform API key; the platform must accept it as an E2B key.
        extra_headers: Added to control-plane requests (workspace scope, ...).
        request_timeout: Per-request timeout for the E2B client.
        retries: E2B control-plane retry budget.
        proxy: Proxy URL for the E2B client.
        module: Injected ``e2b`` module (tests).
    """
    if not endpoint.domain and not endpoint.api_url:
        raise ConfigurationError(
            "sandbox bootstrap must publish either 'domain' or 'api_url'; "
            "the SDK never guesses an E2B endpoint"
        )

    e2b_module = module or load_e2b_module()
    factory = client_class(e2b_module)

    params: Dict[str, Any] = {"api_key": endpoint.api_key or api_key}
    if endpoint.domain:
        params["domain"] = endpoint.domain
    if endpoint.api_url:
        params["api_url"] = endpoint.api_url
    if endpoint.sandbox_url:
        params["sandbox_url"] = endpoint.sandbox_url
    if extra_headers:
        params["api_headers"] = dict(extra_headers)
    if request_timeout is not None:
        params["request_timeout"] = request_timeout
    if retries is not None:
        params["retries"] = retries
    if proxy:
        params["proxy"] = proxy

    return factory(**params)


__all__ = [
    "E2B_CONTROL_ROUTES",
    "E2B_INSTALL_HINT",
    "E2B_SANDBOX_HEADERS",
    "build_client",
    "client_class",
    "load_e2b_module",
]
