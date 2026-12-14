# -*- coding: utf-8 -*-
"""AgentScope adapter: reuse the official sandbox classes, harden their edges.

``agentscope_runtime`` is used as-is for browser and code-interpreter sandboxes.
Two upstream behaviours are corrected here because they would otherwise leak
into user code:

* ``SandboxManager._make_request`` turns HTTP failures into an ``"Error: ..."``
  string instead of raising, so ``create_from_pool`` can hand back an error
  message that looks like a sandbox id.
* ``Sandbox._cleanup`` swallows release failures, so ``close()`` reports success
  even when the sandbox was never returned to the pool.

Native types are preserved: the objects returned to users are real subclasses of
``BrowserSandbox`` / ``BaseSandbox``, so ``isinstance`` checks keep working.
"""
from __future__ import annotations

from types import ModuleType
from typing import Any, Callable, Dict, Optional, Tuple

from ..errors import NotSupportedError, SandboxReleaseError, UpstreamSDKError

AGENTSCOPE_INSTALL_HINT = (
    "the 'agentscope-runtime' package is required for runtime.browser and "
    "runtime.codeinter; install this SDK with its default dependencies "
    "(pip install apasara-agentruntime)"
)

#: Manager routes this SDK relies on (AgentScope sandbox-manager protocol).
AGENTSCOPE_MANAGER_ROUTES = (
    "POST /create_from_pool",
    "POST /create",
    "POST /release",
    "POST /get_info",
    "POST /get_status",
    "POST /list_tools",
    "POST /call_tool",
    "POST /check_health",
    "POST /get_session_mapping",
)

#: Sandbox data-plane routes served behind the manager.
AGENTSCOPE_SANDBOX_ROUTES = (
    "POST /tools/run_ipython_cell",
    "POST /tools/run_shell_command",
    "GET /mcp/list_tools",
    "POST /mcp/call_tool",
)

_ERROR_PREFIXES = ("Error:", "error:")
_MANAGED_CACHE: Dict[Tuple[int, str], type] = {}


def load_sandbox_package() -> ModuleType:
    """Import ``agentscope_runtime.sandbox`` lazily."""
    try:
        import agentscope_runtime.sandbox as sandbox_package  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise NotSupportedError(AGENTSCOPE_INSTALL_HINT) from exc
    return sandbox_package


def load_manager_class() -> Any:
    """Return ``agentscope_runtime.sandbox.manager.SandboxManager``."""
    try:
        from agentscope_runtime.sandbox.manager import (  # noqa: PLC0415
            SandboxManager,
        )
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise NotSupportedError(AGENTSCOPE_INSTALL_HINT) from exc
    return SandboxManager


def load_sandbox_class(name: str) -> Any:
    """Return a sandbox class (``BrowserSandbox``, ``BaseSandbox``, ...) by name."""
    package = load_sandbox_package()
    candidate = getattr(package, name, None)
    if candidate is None:
        raise NotSupportedError(
            f"the installed agentscope-runtime does not expose {name!r}"
        )
    return candidate


def unwrap_result(value: Any, operation: str) -> Any:
    """Raise when the manager encoded a failure as its return value."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(_ERROR_PREFIXES):
            raise UpstreamSDKError(f"agentscope {operation} failed: {stripped}")
        if not stripped:
            raise UpstreamSDKError(f"agentscope {operation} returned an empty result")
    if value is None:
        raise UpstreamSDKError(f"agentscope {operation} returned no result")
    return value


def validate_identity(value: Any, operation: str = "create_from_pool") -> str:
    """Validate a sandbox identity returned by the manager."""
    unwrap_result(value, operation)
    if not isinstance(value, str):
        raise UpstreamSDKError(
            f"agentscope {operation} returned {type(value).__name__}, "
            "expected a sandbox identity string"
        )
    identity = value.strip()
    if not identity:
        raise UpstreamSDKError(f"agentscope {operation} returned an empty identity")
    return identity


def validate_release(value: Any, identity: str) -> bool:
    """Validate a manager ``release`` answer, raising on any doubt."""
    if isinstance(value, str) and value.strip().startswith(_ERROR_PREFIXES):
        raise SandboxReleaseError(
            f"releasing sandbox {identity} failed: {value.strip()}"
        )
    if value is True:
        return True
    if value in (False, None):
        raise SandboxReleaseError(
            f"releasing sandbox {identity} was not confirmed (got {value!r})"
        )
    return True


def make_managed_class(base_cls: Any, *, class_name: str) -> type:
    """Subclass a native sandbox class with strict release semantics.

    The subclass keeps the native type identity, so user code that checks
    ``isinstance(obj, BrowserSandbox)`` still passes.
    """
    cache_key = (id(base_cls), class_name)
    cached = _MANAGED_CACHE.get(cache_key)
    if cached is not None:
        return cached

    class ManagedSandbox(base_cls):  # type: ignore[valid-type,misc]
        """Native sandbox plus a release that cannot fail silently."""

        def __init__(self, *args: Any, _agentruntime_release: Optional[Callable[[str], bool]] = None, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._agentruntime_release = _agentruntime_release
            self._agentruntime_closed = False

        @property
        def is_closed(self) -> bool:
            """Whether the sandbox was already released."""
            return self._agentruntime_closed

        def close(self) -> None:
            """Release the sandbox, raising when the platform does not confirm."""
            if self._agentruntime_closed:
                return
            identity = self.sandbox_id
            if not identity:
                raise UpstreamSDKError(
                    "cannot close a sandbox that was never started"
                )
            if self._agentruntime_release is not None:
                self._agentruntime_release(identity)
            else:  # pragma: no cover - only reachable without a service binding
                unwrap_result(self.manager_api.release(identity), "release")
            self._agentruntime_closed = True

        def release(self) -> None:
            """Alias of :meth:`close`."""
            self.close()

        def kill(self) -> None:
            """Alias of :meth:`close`, matching the sandbox module wording."""
            self.close()

        def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
            self.close()

    ManagedSandbox.__name__ = class_name
    ManagedSandbox.__qualname__ = class_name
    ManagedSandbox.__doc__ = (
        f"Native {base_cls.__name__} bound to AgentRuntime with strict release."
    )
    _MANAGED_CACHE[cache_key] = ManagedSandbox
    return ManagedSandbox


__all__ = [
    "AGENTSCOPE_INSTALL_HINT",
    "AGENTSCOPE_MANAGER_ROUTES",
    "AGENTSCOPE_SANDBOX_ROUTES",
    "load_manager_class",
    "load_sandbox_class",
    "load_sandbox_package",
    "make_managed_class",
    "unwrap_result",
    "validate_identity",
    "validate_release",
]
