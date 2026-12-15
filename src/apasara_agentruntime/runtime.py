# -*- coding: utf-8 -*-
"""The unified entry point: one client, seven capability namespaces."""
from __future__ import annotations

import threading
from typing import Any, Dict, Mapping, Optional

from .bootstrap import BootstrapConfig, BootstrapLoader
from .config import RuntimeConfig
from .services.browser import BrowserService
from .services.code_interpreter import CodeInterpreterService
from .services.gateway import GatewayService
from .services.identity import IdentityService
from .services.memory import MemoryService
from .services.otel import OtelService
from .services.sandbox import SandboxService
from .transport import Transport


class AgentRuntime:
    """Unified AgentRuntime client.

    Example:
        >>> runtime = AgentRuntime(url="https://agentruntime.com", api_key="sk-...")
        >>> sandbox = runtime.sandbox.create(template="base")
        >>> browser = runtime.browser.create(template="browser")
        >>> otel = runtime.otel.get(cluster_id="cluster-1")
        >>> memory = runtime.memory.getClient()

    Modules are created lazily, so importing and constructing the client never
    pulls in the E2B, AgentScope or mem0 packages.
    """

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        workspace_id: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
        default_headers: Optional[Mapping[str, str]] = None,
        user_agent: Optional[str] = None,
        allow_insecure: bool = False,
        proxy: Optional[str] = None,
        verify: Any = True,
        transport: Optional[Transport] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Build a client from arguments, falling back to environment variables.

        Args:
            url: Platform entry point; defaults to ``AGENTRUNTIME_URL``.
            api_key: Platform API key; defaults to ``AGENTRUNTIME_API_KEY``.
            workspace_id: Optional workspace scope.
            timeout: Per-request timeout for platform native endpoints.
            max_retries: Retry budget for idempotent platform native requests.
            default_headers: Extra headers for platform native requests.
            user_agent: Overrides the default ``User-Agent``.
            allow_insecure: Permit ``http://`` (local debugging only).
            proxy: Proxy URL for platform native requests.
            verify: TLS verification for platform native requests.
            transport: Injected transport (tests).
            env: Injected environment mapping (tests).
        """
        self._config = RuntimeConfig.resolve(
            url,
            api_key,
            workspace_id=workspace_id,
            timeout=timeout,
            max_retries=max_retries,
            default_headers=default_headers,
            user_agent=user_agent,
            allow_insecure=allow_insecure,
            proxy=proxy,
            verify=verify,
            env=env,
        )
        self._transport = transport or Transport(self._config)
        self._bootstrap = BootstrapLoader(self._transport)
        self._lock = threading.Lock()
        self._services: Dict[str, Any] = {}
        self._closed = False

    # ── configuration ───────────────────────────────────────────────

    @classmethod
    def from_env(cls, **kwargs: Any) -> "AgentRuntime":
        """Build a client purely from ``AGENTRUNTIME_*`` environment variables."""
        return cls(**kwargs)

    @property
    def config(self) -> RuntimeConfig:
        """The resolved configuration (secrets redacted in ``repr``)."""
        return self._config

    @property
    def transport(self) -> Transport:
        """The platform native HTTP transport."""
        return self._transport

    @property
    def bootstrap_config(self) -> BootstrapConfig:
        """The cached bootstrap document, fetched on first use."""
        return self._bootstrap.get()

    def refresh_config(self) -> BootstrapConfig:
        """Reload the bootstrap document.

        Only affects handles created afterwards: E2B sandboxes and AgentScope
        sandboxes keep the endpoints and credentials they were bound to, so
        recreate them after a reroute or a credential rotation.
        """
        return self._bootstrap.refresh()

    # ── namespaces ──────────────────────────────────────────────────

    def _service(self, key: str, factory: Any) -> Any:
        with self._lock:
            service = self._services.get(key)
            if service is None:
                service = factory(self._config, self._transport, self._bootstrap)
                self._services[key] = service
            return service

    @property
    def sandbox(self) -> SandboxService:
        """E2B-compatible sandboxes (native ``e2b.Sandbox`` objects)."""
        return self._service("sandbox", SandboxService)

    @property
    def browser(self) -> BrowserService:
        """AgentScope-compatible browsers (native ``BrowserSandbox`` objects)."""
        return self._service("browser", BrowserService)

    @property
    def codeinter(self) -> CodeInterpreterService:
        """AgentScope-compatible code sandboxes (native ``BaseSandbox`` objects)."""
        return self._service("codeinter", CodeInterpreterService)

    @property
    def code_interpreter(self) -> CodeInterpreterService:
        """Alias of :attr:`codeinter`."""
        return self.codeinter

    @property
    def otel(self) -> OtelService:
        """OpenTelemetry configuration for platform observability clusters."""
        return self._service("otel", OtelService)

    @property
    def identity(self) -> IdentityService:
        """Workload identities, credential providers and token exchange."""
        return self._service("identity", IdentityService)

    @property
    def gateway(self) -> GatewayService:
        """MCP gateways, targets and sessions."""
        return self._service("gateway", GatewayService)

    @property
    def memory(self) -> MemoryService:
        """Memories through mem0-compatible endpoints (native ``mem0.MemoryClient``)."""
        return self._service("memory", MemoryService)

    # ── lifecycle ───────────────────────────────────────────────────

    def close(self) -> None:
        """Close the transport. Existing resource handles are left alone."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._transport.close()

    def __enter__(self) -> "AgentRuntime":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"AgentRuntime({self._config.redacted()!r})"


__all__ = ["AgentRuntime"]
