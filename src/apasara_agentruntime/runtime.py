# -*- coding: utf-8 -*-
"""The unified entry point: one client, ten capability namespaces."""
from __future__ import annotations

import os
import threading
from typing import Any, Dict, Mapping, Optional, Sequence

from .bootstrap import BootstrapConfig, BootstrapLoader
from .config import RuntimeConfig
from .services.browser import BrowserService
from .services.code_interpreter import CodeInterpreterService
from .services.gateway import GatewayService
from .services.identity import IdentityService
from .services.mcp import McpService
from .services.memory import MemoryService
from .services.otel import OtelService
from .services.sandbox import SandboxService
from .services.skills import SkillService
from .services.state import StateService
from .transport import Transport

SKILL_ROOTS_ENV = "AGENTRUNTIME_SKILL_ROOTS"
MCP_STDIO_ALLOWLIST_ENV = "AGENTRUNTIME_MCP_STDIO_ALLOWLIST"
SESSION_MOUNT_ENV = "AGENTRUNTIME_SESSION_MOUNT"


def _split_paths(raw: Optional[str]) -> Optional[tuple]:
    if not raw:
        return None
    parts = tuple(part.strip() for part in str(raw).split(os.pathsep) if part.strip())
    return parts or None


class AgentRuntime:
    """Unified AgentRuntime client.

    Example:
        >>> runtime = AgentRuntime(url="https://agentruntime.com", api_key="sk-...")
        >>> sandbox = runtime.sandbox.create(template="base")
        >>> browser = runtime.browser.create(template="browser")
        >>> otel = runtime.otel.get(cluster_id="cluster-1")
        >>> memory = runtime.memory.getClient()

    Modules are created lazily, so importing and constructing the client never
    pulls in the E2B, AgentScope, mem0 or MCP packages.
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
        mount_dir: Optional[str] = None,
        skill_roots: Optional[Sequence[str]] = None,
        mcp_stdio_allowlist: Optional[Sequence[str]] = None,
        memory_namespace: Optional[str] = None,
        trusted_origins: Optional[Sequence[str]] = None,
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
            mount_dir: Session mount root for checkpoints; defaults to
                ``AGENTRUNTIME_SESSION_MOUNT``.
            skill_roots: Allowed roots for skill paths; defaults to
                ``AGENTRUNTIME_SKILL_ROOTS``.
            mcp_stdio_allowlist: Approved stdio commands for ``runtime.mcp``;
                defaults to ``AGENTRUNTIME_MCP_STDIO_ALLOWLIST``.
            memory_namespace: Default tenant namespace for ``runtime.memory``;
                per-call ``namespace`` overrides it, config falls back to it.
            trusted_origins: Extra origins allowed to receive platform
                credentials (same-origin is always trusted); defaults to
                ``AGENTRUNTIME_TRUSTED_ORIGINS``.
            transport: Injected transport (tests).
            env: Injected environment mapping (tests and platform injection).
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
            trusted_origins=trusted_origins,
            env=env,
        )
        self._environment: Mapping[str, str] = os.environ if env is None else env
        self._transport = transport or Transport(self._config)
        self._bootstrap = BootstrapLoader(self._transport)
        self._mount_dir = mount_dir if mount_dir is not None else self._environment.get(SESSION_MOUNT_ENV)
        self._skill_roots = tuple(skill_roots) if skill_roots is not None else _split_paths(self._environment.get(SKILL_ROOTS_ENV))
        self._mcp_stdio_allowlist = (
            tuple(mcp_stdio_allowlist)
            if mcp_stdio_allowlist is not None
            else _split_paths(self._environment.get(MCP_STDIO_ALLOWLIST_ENV))
        )
        self._memory_namespace = memory_namespace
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
        return self._service(
            "otel",
            lambda c, t, b: OtelService(c, t, b, environment=self._environment),
        )

    @property
    def identity(self) -> IdentityService:
        """Workload identities, credential providers and token exchange."""
        return self._service(
            "identity",
            lambda c, t, b: IdentityService(c, t, b, environment=self._environment),
        )

    @property
    def gateway(self) -> GatewayService:
        """MCP gateways, targets and sessions."""
        return self._service("gateway", GatewayService)

    @property
    def memory(self) -> MemoryService:
        """Memories through mem0-compatible endpoints (native ``mem0.MemoryClient``)."""
        return self._service(
            "memory",
            lambda c, t, b: MemoryService(
                c,
                t,
                b,
                default_namespace=self._memory_namespace,
                environment=self._environment,
            ),
        )

    @property
    def mcp(self) -> McpService:
        """Platform-injected MCP tool config and sessions."""
        return self._service(
            "mcp",
            lambda c, t, b: McpService(
                c,
                t,
                b,
                environment=self._environment,
                stdio_allowlist=self._mcp_stdio_allowlist,
            ),
        )

    @property
    def skills(self) -> SkillService:
        """Platform-injected skill manifest with safe reads and sandbox execution."""
        return self._service(
            "skills",
            lambda c, t, b: SkillService(
                c,
                t,
                b,
                environment=self._environment,
                skill_roots=self._skill_roots,
            ),
        )

    @property
    def state(self) -> StateService:
        """Long-running checkpoint storage and scale-in probe helpers."""
        return self._service(
            "state",
            lambda c, t, b: StateService(
                c,
                t,
                b,
                mount_dir=self._mount_dir,
                environment=self._environment,
            ),
        )

    # ── lifecycle ───────────────────────────────────────────────────

    def close(self) -> None:
        """Close the transport and any SDK-owned local resources."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            services = list(self._services.values())
        for service in services:
            closer = getattr(service, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # pragma: no cover - best effort
                    pass
        self._transport.close()

    def __enter__(self) -> "AgentRuntime":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"AgentRuntime({self._config.redacted()!r})"


__all__ = ["AgentRuntime"]
