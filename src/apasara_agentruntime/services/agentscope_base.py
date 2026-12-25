# -*- coding: utf-8 -*-
"""Shared implementation for the AgentScope-backed sandbox services."""
from __future__ import annotations

import logging
import threading
import uuid
from typing import Any, Callable, Dict, Optional, Tuple

from ..bootstrap import AgentScopeEndpointConfig, BootstrapLoader
from ..config import RuntimeConfig
from ..errors import ConfigurationError, NotSupportedError
from ..transport import Transport
from ..upstream import agentscope as as_adapter

logger = logging.getLogger("apasara_agentruntime.agentscope")


class AgentScopeSandboxService:
    """Create native AgentScope sandboxes through the platform manager.

    Subclasses pick the bootstrap module, the native sandbox class and the
    default template. The returned objects are real subclasses of the upstream
    class, so ``isinstance(obj, BrowserSandbox)`` keeps working while
    ``close()`` can no longer fail silently.
    """

    #: Key of the module in the bootstrap document.
    module_name: str = "browser"
    #: Native class imported from ``agentscope_runtime.sandbox``.
    sandbox_class_name: str = "BrowserSandbox"
    #: Template used when the caller passes none.
    default_template: str = "browser"
    #: Default sandbox lifetime in seconds.
    default_timeout: Optional[int] = 900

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
        self._manager: Optional[Any] = None
        self._manager_key: Optional[tuple] = None
        self._managed_class: Optional[type] = None

    # ── upstream wiring ─────────────────────────────────────────────

    def _endpoint(self) -> AgentScopeEndpointConfig:
        return self._bootstrap.require_agentscope(self.module_name)

    def _bearer_token(self, endpoint: AgentScopeEndpointConfig) -> str:
        return endpoint.bearer_token or self._config.api_key

    def _resolve_manager(self) -> Tuple[AgentScopeEndpointConfig, Any]:
        """Return one consistent ``(endpoint, manager)`` pair."""
        endpoint = self._endpoint()
        token = self._bearer_token(endpoint)
        key = (endpoint.manager_url, token)
        with self._lock:
            if self._manager is not None and self._manager_key == key:
                return endpoint, self._manager
            manager_class = as_adapter.load_manager_class()
            manager = manager_class(base_url=endpoint.manager_url, bearer_token=token)
            self._manager = manager
            self._manager_key = key
            return endpoint, manager

    def _manager_client(self) -> Any:
        """Return a cached remote-mode ``SandboxManager``."""
        return self._resolve_manager()[1]

    def _bound_release(self, manager: Any) -> Callable[[str], bool]:
        """Release through the manager that allocated the sandbox."""

        def release(sandbox_id: str) -> bool:
            value = manager.release(sandbox_id)
            return as_adapter.validate_release(value, sandbox_id)

        return release

    def _sandbox_class(self) -> type:
        """Return the managed subclass of the native sandbox class."""
        with self._lock:
            if self._managed_class is None:
                base_cls = as_adapter.load_sandbox_class(self.sandbox_class_name)
                self._managed_class = as_adapter.make_managed_class(
                    base_cls,
                    class_name=f"Managed{self.sandbox_class_name}",
                )
            return self._managed_class

    def resolve_sandbox_type(self, template: Optional[str]) -> str:
        """Map a user template onto an AgentScope ``sandbox_type``."""
        endpoint = self._endpoint()
        requested = template or self.default_template
        if not requested or not isinstance(requested, str):
            raise ConfigurationError(f"{self.module_name} template must be a string")
        mapped = endpoint.templates.get(requested, requested)
        if not isinstance(mapped, str) or not mapped.strip():
            raise ConfigurationError(
                f"bootstrap maps template {requested!r} to an invalid sandbox type"
            )
        return mapped.strip()

    # ── lifecycle ───────────────────────────────────────────────────

    def create(
        self,
        template: Optional[str] = None,
        *,
        timeout: Optional[int] = None,
        metadata: Optional[Dict[str, str]] = None,
        session_ctx_id: Optional[str] = None,
        verify_timeout: bool = False,
    ) -> Any:
        """Create a sandbox and return the native AgentScope object.

        Args:
            template: Platform template; mapped to a ``sandbox_type`` by the
                bootstrap document, otherwise passed through for the platform to
                validate.
            timeout: Requested lifetime in seconds. It is forwarded in ``meta``;
                enforcement is the platform's job.
            metadata: Free-form labels stored with the sandbox.
            session_ctx_id: Reuse an existing session binding instead of a new one.
            verify_timeout: Ask the platform to prove the TTL was honoured and
                raise :class:`NotSupportedError` when it was ignored.
        """
        if timeout is not None and timeout <= 0:
            raise ConfigurationError("timeout must be greater than 0")

        endpoint, manager = self._resolve_manager()
        sandbox_type = self.resolve_sandbox_type(template)
        effective_timeout = timeout if timeout is not None else self.default_timeout

        meta: Dict[str, Any] = {
            "session_ctx_id": session_ctx_id or uuid.uuid4().hex,
        }
        if effective_timeout is not None:
            meta["timeout"] = effective_timeout
        if metadata:
            meta["metadata"] = dict(metadata)

        raw_identity = manager.create_from_pool(sandbox_type=sandbox_type, meta=meta)
        identity = as_adapter.validate_identity(raw_identity, "create_from_pool")

        sandbox = self._sandbox_class()(
            sandbox_id=identity,
            base_url=endpoint.manager_url,
            bearer_token=self._bearer_token(endpoint),
            sandbox_type=sandbox_type,
            _agentruntime_release=self._bound_release(manager),
        )
        try:
            # ``start`` only initialises the handle when an id is already bound;
            # it never creates a second sandbox.
            sandbox.start()
            if verify_timeout and effective_timeout is not None:
                self._confirm_timeout(
                    identity, effective_timeout, manager=manager
                )
        except Exception as exc:
            try:
                manager.release(identity)
            except Exception as rollback_exc:
                logger.warning(
                    "failed to roll back sandbox %r after %s",
                    identity,
                    type(exc).__name__,
                )
                try:
                    exc.rollback_error = rollback_exc  # type: ignore[attr-defined]
                except Exception:  # pragma: no cover - defensive
                    pass
            raise
        return sandbox

    def connect(self, sandbox_id: str) -> Any:
        """Attach to an existing sandbox without creating a new one."""
        if not sandbox_id or not isinstance(sandbox_id, str):
            raise ConfigurationError("sandbox_id is required")
        endpoint, manager = self._resolve_manager()
        sandbox = self._sandbox_class()(
            sandbox_id=sandbox_id.strip(),
            base_url=endpoint.manager_url,
            bearer_token=self._bearer_token(endpoint),
            sandbox_type=self.resolve_sandbox_type(None),
            _agentruntime_release=self._bound_release(manager),
        )
        sandbox.start()
        return sandbox

    def get_info(self, sandbox_id: str) -> Dict[str, Any]:
        """Return the manager's descriptor for a sandbox."""
        info = self._manager_client().get_info(sandbox_id)
        as_adapter.unwrap_result(info, "get_info")
        if not isinstance(info, dict):
            raise NotSupportedError(
                f"the platform returned {type(info).__name__} from get_info, "
                "expected an object"
            )
        return info

    def get_status(self, sandbox_id: str) -> Any:
        """Return the manager's status for a sandbox."""
        status = self._manager_client().get_status(sandbox_id)
        return as_adapter.unwrap_result(status, "get_status")

    def kill(self, sandbox_id: str) -> None:
        """Release a sandbox by id, raising when it was not confirmed."""
        self._strict_release(sandbox_id)

    def release(self, sandbox_id: str) -> None:
        """Alias of :meth:`kill`."""
        self._strict_release(sandbox_id)

    def list_tools(self, sandbox_id: str, tool_type: Optional[str] = None) -> Any:
        """List the tools a sandbox exposes."""
        result = self._manager_client().list_tools(sandbox_id, tool_type=tool_type)
        return as_adapter.unwrap_result(result, "list_tools")

    def call_tool(
        self,
        sandbox_id: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Call one sandbox tool without holding a handle."""
        result = self._manager_client().call_tool(
            sandbox_id,
            tool_name=tool_name,
            arguments=arguments or {},
        )
        return as_adapter.unwrap_result(result, "call_tool")

    def _strict_release(self, sandbox_id: str) -> bool:
        value = self._manager_client().release(sandbox_id)
        return as_adapter.validate_release(value, sandbox_id)

    def _confirm_timeout(
        self, sandbox_id: str, requested: int, *, manager: Any = None
    ) -> None:
        active_manager = manager or self._manager_client()
        info = active_manager.get_info(sandbox_id)
        as_adapter.unwrap_result(info, "get_info")
        if not isinstance(info, dict):
            raise NotSupportedError(
                f"the platform returned {type(info).__name__} from get_info, "
                "expected an object"
            )
        candidates = [info.get("timeout")]
        meta = info.get("meta")
        if isinstance(meta, dict):
            candidates.append(meta.get("timeout"))
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                if int(candidate) == int(requested):
                    return
            except (TypeError, ValueError):
                continue
        raise NotSupportedError(
            f"the platform did not confirm timeout={requested}s for sandbox "
            f"{sandbox_id}; get_info reported {info.get('timeout')!r}. "
            "Enforce the TTL server-side or stop passing timeout."
        )

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(module={self.module_name!r}, "
            f"sandbox_class={self.sandbox_class_name!r}, native=True)"
        )


__all__ = ["AgentScopeSandboxService"]
