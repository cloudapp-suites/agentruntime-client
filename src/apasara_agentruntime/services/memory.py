# -*- coding: utf-8 -*-
"""Memory service: a pass-through to the official mem0 client."""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..transport import Transport
from ..upstream import mem0 as mem0_adapter


class MemoryService:
    """Memories through the platform's mem0-compatible endpoints.

    :meth:`getClient` hands back a genuine ``mem0.MemoryClient``, so the whole
    upstream surface - ``add``, ``search``, ``get_all``, ``update``,
    ``delete``, ``history`` - works unchanged. Entity scoping follows mem0:
    ``add`` takes top-level ``user_id`` / ``agent_id`` / ``app_id`` /
    ``run_id``, while ``search`` and ``get_all`` require them inside
    ``filters``.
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

    def getClient(self) -> Any:
        """Return the bound ``mem0.MemoryClient``.

        The client is cached until the bootstrap publishes a different host or
        key; the platform host always comes from bootstrap, never from the
        public mem0 API.
        """
        endpoint = self._bootstrap.require_mem0()
        key = (
            endpoint.host,
            endpoint.api_key or self._config.api_key,
            self._config.timeout,
            self._config.proxy,
            self._config.workspace_id,
        )
        with self._lock:
            if self._client is not None and self._client_key == key:
                return self._client
            extra_headers: Dict[str, str] = {}
            if self._config.workspace_id:
                extra_headers["X-Workspace-Id"] = self._config.workspace_id
            extra_headers.update(dict(self._config.default_headers))
            client = mem0_adapter.build_client(
                endpoint,
                self._config.api_key,
                timeout=self._config.timeout,
                proxy=self._config.proxy,
                verify=self._config.verify,
                extra_headers=extra_headers or None,
            )
            self._client = client
            self._client_key = key
            return client

    def __repr__(self) -> str:
        return "MemoryService(mode='mem0', native=True)"


__all__ = ["MemoryService"]
