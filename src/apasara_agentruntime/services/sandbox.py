# -*- coding: utf-8 -*-
"""Sandbox service: a pass-through to the official E2B client."""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..transport import Transport
from ..upstream import e2b as e2b_adapter


class SandboxService:
    """Create and manage sandboxes through the platform's E2B endpoints.

    Every object returned here is a genuine ``e2b.Sandbox`` (or
    ``e2b.AsyncSandbox``), so the full upstream surface - ``commands``,
    ``files``, ``pty``, snapshots - works unchanged.
    """

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._lock = threading.Lock()
        self._client: Optional[Any] = None
        self._client_key: Optional[tuple] = None

    # ── native client ───────────────────────────────────────────────

    @property
    def native_client(self) -> Any:
        """The bound ``e2b.E2B`` client (escape hatch)."""
        endpoint = self._bootstrap.require_sandbox()
        key = (
            endpoint.domain,
            endpoint.api_url,
            endpoint.sandbox_url,
            endpoint.api_key or self._config.api_key,
            self._config.workspace_id,
            self._config.timeout,
            self._config.max_retries,
            self._config.proxy,
        )
        with self._lock:
            if self._client is not None and self._client_key == key:
                return self._client
            extra_headers: Dict[str, str] = {}
            if self._config.workspace_id:
                extra_headers["X-Workspace-Id"] = self._config.workspace_id
            extra_headers.update(
                {
                    key_name: value
                    for key_name, value in self._config.default_headers.items()
                }
            )
            client = e2b_adapter.build_client(
                endpoint,
                self._config.api_key,
                extra_headers=extra_headers or None,
                request_timeout=self._config.timeout,
                retries=self._config.max_retries,
                proxy=self._config.proxy,
            )
            self._client = client
            self._client_key = key
            return client

    @property
    def sandbox_class(self) -> Any:
        """The bound ``e2b.Sandbox`` class."""
        return self.native_client.Sandbox

    @property
    def async_sandbox_class(self) -> Any:
        """The bound ``e2b.AsyncSandbox`` class."""
        return self.native_client.AsyncSandbox

    # ── lifecycle ───────────────────────────────────────────────────

    def create(self, template: Optional[str] = None, **kwargs: Any) -> Any:
        """Create a sandbox and return the native ``e2b.Sandbox``.

        Args:
            template: Platform template name or id.
            **kwargs: Forwarded verbatim to ``e2b.Sandbox.create`` (``timeout``,
                ``envs``, ``metadata``, ``network``, ``idempotency_key``, ...).
        """
        return self.sandbox_class.create(template=template, **kwargs)

    async def acreate(self, template: Optional[str] = None, **kwargs: Any) -> Any:
        """Async variant returning a native ``e2b.AsyncSandbox``."""
        return await self.async_sandbox_class.create(template=template, **kwargs)

    def connect(self, sandbox_id: str, **kwargs: Any) -> Any:
        """Attach to an existing sandbox."""
        return self.sandbox_class.connect(sandbox_id, **kwargs)

    async def aconnect(self, sandbox_id: str, **kwargs: Any) -> Any:
        """Async variant of :meth:`connect`."""
        return await self.async_sandbox_class.connect(sandbox_id, **kwargs)

    def get_info(self, sandbox_id: str) -> Any:
        """Return platform metadata for a sandbox."""
        return self.sandbox_class.get_info(sandbox_id)

    def list(self, **kwargs: Any) -> Any:
        """Return the native E2B sandbox paginator."""
        return self.sandbox_class.list(**kwargs)

    def set_timeout(self, sandbox_id: str, timeout: int) -> Any:
        """Extend a sandbox lifetime, in seconds."""
        return self.sandbox_class.set_timeout(sandbox_id, timeout)

    def kill(self, sandbox_id: str) -> Any:
        """Destroy a sandbox by id."""
        return self.sandbox_class.kill(sandbox_id)

    async def akill(self, sandbox_id: str) -> Any:
        """Async variant of :meth:`kill`."""
        return await self.async_sandbox_class.kill(sandbox_id)

    def __repr__(self) -> str:
        return "SandboxService(mode='e2b', native=True)"


__all__ = ["SandboxService"]
