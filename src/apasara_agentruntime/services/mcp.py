# -*- coding: utf-8 -*-
"""MCP service: consume the platform-injected MCP config and call tools.

The platform writes ``MCP_CONFIG_PATH`` (see harness-integration-spec §2) and
the SDK loads it, opens official MCP client sessions, resolves request headers
per call (``headersFromContext``, workload identity token, trace context) and
exposes a stable ``<server>__<tool>`` alias for the aggregated catalog.

Security boundaries:

* Workload identity tokens are only sent to trusted HTTPS endpoints (plain HTTP
  is refused unless ``allow_insecure=True`` for local debugging).
* Dynamic headers (token, context headers, trace context) are applied by an
  ``httpx.Auth`` from a per-call snapshot, never baked into client defaults;
  calls on one session are serialized so the background MCP writer reads the
  snapshot of the RPC it is sending.
* Calls are bounded end to end (handshake, pagination, full tool call) and HTTP
  redirects are disabled; a sent side-effecting call is never auto-retried.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

import httpx

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..errors import (
    AuthenticationError,
    ConfigurationError,
    NotFoundError,
    NotSupportedError,
    PermissionDeniedError,
    RequestTimeoutError,
    UpstreamSDKError,
    ValidationError,
    wrap_upstream,
)
from ..transport import Transport, inject_trace_context
from ..upstream import mcp as mcp_adapter
from .identity import require_identity_token

logger = logging.getLogger("apasara_agentruntime.mcp")

MCP_CONFIG_ENV = "MCP_CONFIG_PATH"
MCP_CONFIG_VERSION = 1
STDIO_ALLOWLIST_ENV = "AGENTRUNTIME_MCP_STDIO_ALLOWLIST"
ROUTING_SESSION_ENV = "AGENTRUNTIME_ROUTING_SESSION_ID"

SUPPORTED_TRANSPORTS = ("streamable_http", "sse", "stdio")
HTTP_TRANSPORTS = ("streamable_http", "sse")

DEFAULT_CONNECT_TIMEOUT_S = 60.0
DEFAULT_LIST_TIMEOUT_S = 60.0
DEFAULT_CALL_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class McpServer:
    """One parsed entry of ``mcpServers``."""

    name: str
    type: str
    url: Optional[str] = None
    command: Optional[str] = None
    args: Tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    headers_from_context: Mapping[str, str] = field(default_factory=dict)
    timeout_ms: Optional[int] = None
    enabled: bool = True
    managed_by: Optional[str] = None
    tools_allow: Tuple[str, ...] = ()
    tools_deny: Tuple[str, ...] = ()


@dataclass(frozen=True)
class McpTool:
    """One tool exposed by a server, with its stable cross-server alias."""

    server: str
    name: str
    alias: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class McpToolResult:
    """The outcome of one ``tools/call``; ``is_error`` matches MCP ``isError``."""

    call_id: str
    is_error: bool
    content: Any
    server: str
    tool: str


class _HeaderAuth(httpx.Auth):
    """Injects the current per-call header snapshot into outbound requests."""

    def __init__(self, provider: Callable[[], Dict[str, str]]) -> None:
        self._provider = provider

    def _apply(self, request: httpx.Request) -> None:
        for key, value in self._provider().items():
            request.headers[key] = value

    def sync_auth_flow(self, request: httpx.Request):
        self._apply(request)
        yield request

    async def async_auth_flow(self, request: httpx.Request):
        self._apply(request)
        yield request


def _no_redirect_http_client_factory(
    headers: Optional[Mapping[str, str]] = None,
    timeout: Any = None,
    auth: Any = None,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """HTTP client for MCP transports that never replays calls via redirects."""
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout if timeout is not None else httpx.Timeout(60.0),
        auth=auth,
        follow_redirects=False,
        max_redirects=0,
    )


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _as_str_tuple(raw: Any, *, field_name: str, name: str) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigurationError(f"mcp server {name!r}: {field_name} must be a list")
    values: List[str] = []
    for item in raw:
        if not isinstance(item, (str, int, float)) or isinstance(item, bool):
            raise ConfigurationError(
                f"mcp server {name!r}: {field_name} entries must be strings"
            )
        values.append(str(item))
    return tuple(values)


def _as_str_mapping(raw: Any, *, field_name: str, name: str) -> Dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigurationError(f"mcp server {name!r}: {field_name} must be an object")
    return {str(key): str(value) for key, value in raw.items() if key is not None}


def _parse_server(name: str, raw: Mapping[str, Any]) -> McpServer:
    transport = raw.get("type")
    if transport not in SUPPORTED_TRANSPORTS:
        raise ConfigurationError(
            f"mcp server {name!r}: unsupported type {transport!r}; "
            f"expected one of {list(SUPPORTED_TRANSPORTS)}"
        )

    timeout_ms = raw.get("timeoutMs")
    if timeout_ms is not None:
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise ConfigurationError(
                f"mcp server {name!r}: timeoutMs must be a positive integer"
            )

    managed_by = raw.get("managedBy")
    if managed_by is not None and not isinstance(managed_by, str):
        raise ConfigurationError(f"mcp server {name!r}: managedBy must be a string")

    headers = _as_str_mapping(raw.get("headers"), field_name="headers", name=name)
    for key in list(headers):
        if key.lower() == "authorization":
            headers.pop(key)
            logger.warning(
                "mcp server %r: Authorization header in config ignored; "
                "it is generated from the identity token",
                name,
            )

    headers_from_context = _as_str_mapping(
        raw.get("headersFromContext"), field_name="headersFromContext", name=name
    )
    env = _as_str_mapping(raw.get("env"), field_name="env", name=name)
    args = _as_str_tuple(raw.get("args"), field_name="args", name=name)

    tools = raw.get("tools")
    tools_allow: Tuple[str, ...] = ()
    tools_deny: Tuple[str, ...] = ()
    if tools is not None:
        if not isinstance(tools, Mapping):
            raise ConfigurationError(f"mcp server {name!r}: tools must be an object")
        tools_allow = _as_str_tuple(
            tools.get("allow"), field_name="tools.allow", name=name
        )
        tools_deny = _as_str_tuple(
            tools.get("deny"), field_name="tools.deny", name=name
        )

    url = raw.get("url")
    command = raw.get("command")
    if transport in HTTP_TRANSPORTS:
        if not isinstance(url, str) or not url.strip():
            raise ConfigurationError(
                f"mcp server {name!r}: url is required for transport {transport!r}"
            )
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigurationError(
                f"mcp server {name!r}: url must be an http(s) URL"
            )
    else:
        if not isinstance(command, str) or not command.strip():
            raise ConfigurationError(
                f"mcp server {name!r}: command is required for transport 'stdio'"
            )

    return McpServer(
        name=name,
        type=str(transport),
        url=url.strip() if isinstance(url, str) and url.strip() else None,
        command=command.strip() if isinstance(command, str) and command.strip() else None,
        args=args,
        env=env,
        headers=headers,
        headers_from_context=headers_from_context,
        timeout_ms=timeout_ms,
        enabled=True,
        managed_by=managed_by,
        tools_allow=tools_allow,
        tools_deny=tools_deny,
    )


class McpSession:
    """Synchronous MCP client session bound to one configured server."""

    def __init__(
        self,
        server: McpServer,
        *,
        resolve_headers: Callable[[Mapping[str, Any]], Dict[str, str]],
        context: Optional[Mapping[str, Any]] = None,
        is_current: Optional[Callable[[], bool]] = None,
        mcp_api: Any = None,
    ) -> None:
        self.server = server
        self._resolve_headers = resolve_headers
        self._context: Dict[str, Any] = dict(context or {})
        self._is_current = is_current
        self._extra_context: Optional[Mapping[str, Any]] = None
        self._call_lock = threading.Lock()
        self._mcp_api = mcp_api
        self._portal_cm: Any = None
        self._portal: Any = None
        self._transport_cm: Any = None
        self._session_cm: Any = None
        self._session: Any = None
        self._auth: Optional[_HeaderAuth] = None
        self._base_headers: Dict[str, str] = {}
        self._call_snapshot: Optional[Dict[str, str]] = None
        self._resolved_headers: Dict[str, str] = {}
        self._closed = False

    # ── lifecycle ───────────────────────────────────────────────────

    def __enter__(self) -> "McpSession":
        last_exc: Optional[BaseException] = None
        for attempt in range(2):
            try:
                self._open()
                return self
            except (
                AuthenticationError,
                NotSupportedError,
                ConfigurationError,
                ValidationError,
                PermissionDeniedError,
            ):
                self.close()
                raise
            except RequestTimeoutError as exc:
                self.close()
                last_exc = exc
                if attempt + 1 >= 2:
                    raise
            except Exception as exc:
                self.close()
                wrapped = wrap_upstream(exc, context=f"mcp session {self.server.name!r}")
                last_exc = wrapped
                if attempt + 1 >= 2:
                    raise wrapped from exc
        raise last_exc or UpstreamSDKError(  # pragma: no cover - defensive
            f"mcp session {self.server.name!r} failed"
        )

    def _open(self) -> None:
        self._closed = False
        api = self._mcp_api or mcp_adapter.load_mcp()
        self._mcp_api = api
        self._base_headers = self._current_headers()
        self._call_snapshot = self._base_headers
        self._auth = _HeaderAuth(self._snapshot_headers)
        self._portal_cm = api.start_blocking_portal()
        self._portal = self._portal_cm.__enter__()
        try:
            self._transport_cm = self._portal.wrap_async_context_manager(
                self._build_transport(api)
            )
            streams = self._transport_cm.__enter__()
            read_stream, write_stream = streams[0], streams[1]
            self._session_cm = self._portal.wrap_async_context_manager(
                api.ClientSession(read_stream, write_stream)
            )
            self._session = self._session_cm.__enter__()
            connect_timeout = self._connect_timeout()

            async def initialize() -> None:
                with api.fail_after(connect_timeout):
                    await self._session.initialize()

            try:
                self._portal.call(initialize)
            except TimeoutError as exc:
                raise RequestTimeoutError(
                    f"mcp server {self.server.name!r} initialize timed out after "
                    f"{connect_timeout}s"
                ) from exc
        except BaseException:
            self._teardown()
            raise

    def _build_transport(self, api: Any) -> Any:
        kind = self.server.type
        if kind == "streamable_http":
            return self._http_transport(api.streamablehttp_client, "streamable_http")
        if kind == "sse":
            return self._http_transport(api.sse_client, "sse")
        if kind == "stdio":
            if not self.server.command:
                raise ConfigurationError(
                    f"mcp server {self.server.name!r} is missing command"
                )
            params = api.StdioServerParameters(
                command=self.server.command,
                args=list(self.server.args),
                env=dict(self.server.env) or None,
            )
            return api.stdio_client(params)
        raise ConfigurationError(
            f"mcp server {self.server.name!r} has unsupported type {kind!r}"
        )

    def _http_transport(self, factory: Any, kind: str) -> Any:
        if not self.server.url:
            raise ConfigurationError(
                f"mcp server {self.server.name!r} is missing url"
            )
        kwargs: Dict[str, Any] = {
            "timeout": self._connect_timeout(),
            "sse_read_timeout": self._call_timeout(),
        }
        if _accepts_kwarg(factory, "auth"):
            kwargs["auth"] = self._auth
        else:  # pragma: no cover - older mcp 1.x without auth support
            kwargs["headers"] = dict(self._call_snapshot or {})
        if _accepts_kwarg(factory, "httpx_client_factory"):
            kwargs["httpx_client_factory"] = _no_redirect_http_client_factory
        try:
            return factory(self.server.url, **kwargs)
        except TypeError as exc:  # pragma: no cover - signature drift
            raise ConfigurationError(
                f"mcp {kind} transport for {self.server.name!r} is incompatible "
                f"with this client: {type(exc).__name__}"
            ) from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._teardown()
        self._session = None
        self._session_cm = None
        self._transport_cm = None
        self._portal = None
        self._portal_cm = None

    def _teardown(self) -> None:
        for closer in (
            lambda: self._session_cm.__exit__(None, None, None) if self._session_cm else None,
            lambda: self._transport_cm.__exit__(None, None, None) if self._transport_cm else None,
            lambda: self._portal_cm.__exit__(None, None, None) if self._portal_cm else None,
        ):
            try:
                closer()
            except Exception:  # pragma: no cover - best effort teardown
                continue
        self._session = None
        self._session_cm = None
        self._transport_cm = None
        self._portal = None
        self._portal_cm = None

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed or self._session is None or self._portal is None:
            raise ConfigurationError("mcp session is not open")
        if self._is_current is not None and not self._is_current():
            raise ConfigurationError(
                f"mcp server {self.server.name!r} config changed; reopen the session"
            )

    # ── headers & timeouts ──────────────────────────────────────────

    def _current_headers(self) -> Dict[str, str]:
        context: Dict[str, Any] = dict(self._context)
        if self._extra_context:
            context.update(self._extra_context)
        headers = self._resolve_headers(context)
        self._resolved_headers = headers
        return headers

    def _snapshot_headers(self) -> Dict[str, str]:
        if self._call_snapshot is not None:
            return dict(self._call_snapshot)
        return dict(self._base_headers)

    def _connect_timeout(self) -> float:
        if self.server.timeout_ms:
            return self.server.timeout_ms / 1000.0
        return DEFAULT_CONNECT_TIMEOUT_S

    def _list_timeout(self, timeout_ms: Optional[int] = None) -> float:
        if timeout_ms is not None:
            return timeout_ms / 1000.0
        if self.server.timeout_ms:
            return self.server.timeout_ms / 1000.0
        return DEFAULT_LIST_TIMEOUT_S

    def _call_timeout(self, timeout_ms: Optional[int] = None) -> float:
        if timeout_ms is not None:
            return timeout_ms / 1000.0
        if self.server.timeout_ms:
            return self.server.timeout_ms / 1000.0
        return DEFAULT_CALL_TIMEOUT_S

    def _tool_allowed(self, name: str) -> bool:
        if self.server.tools_deny and name in self.server.tools_deny:
            return False
        if self.server.tools_allow and name not in self.server.tools_allow:
            return False
        return True

    def _timeout_error(self, op: str, timeout: float, call_id: Optional[str]) -> RequestTimeoutError:
        suffix = f" [call_id={call_id}]" if call_id else ""
        error = RequestTimeoutError(
            f"mcp {op} {self.server.name!r} timed out after {timeout}s{suffix}"
        )
        if call_id:
            error.call_id = call_id  # type: ignore[attr-defined]
        return error

    # ── operations ──────────────────────────────────────────────────

    def list_tools(self, *, timeout_ms: Optional[int] = None) -> List[McpTool]:
        """List the server's tools, following ``nextCursor`` within one budget."""
        self._ensure_open()
        api = self._mcp_api
        timeout = self._list_timeout(timeout_ms)
        deadline = time.monotonic() + timeout
        with self._call_lock:
            self._extra_context = None
            try:
                self._call_snapshot = self._current_headers()
                tools: List[McpTool] = []
                cursor: Optional[str] = None
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise self._timeout_error("list_tools", timeout, None)

                    async def fetch(next_cursor: Optional[str] = cursor) -> Any:
                        with api.fail_after(max(remaining, 0.001)):
                            if next_cursor is None:
                                return await self._session.list_tools()
                            return await self._session.list_tools(next_cursor)

                    try:
                        result = self._portal.call(fetch)
                    except TimeoutError as exc:
                        raise self._timeout_error("list_tools", timeout, None) from exc
                    except Exception as exc:
                        raise wrap_upstream(
                            exc, context=f"mcp list_tools {self.server.name!r}"
                        ) from exc
                    for raw_tool in getattr(result, "tools", None) or []:
                        tool = self._to_tool(raw_tool)
                        if tool is not None and self._tool_allowed(tool.name):
                            tools.append(tool)
                    cursor = getattr(result, "nextCursor", None)
                    if not cursor:
                        break
                return tools
            finally:
                self._extra_context = None
                self._call_snapshot = self._base_headers

    def call_tool(
        self,
        name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        context: Optional[Mapping[str, Any]] = None,
        timeout_ms: Optional[int] = None,
        call_id: Optional[str] = None,
    ) -> McpToolResult:
        """Call one tool; ``isError`` results are returned, transport errors raise."""
        resolved_call_id = call_id or uuid.uuid4().hex
        try:
            return self._call_tool(
                resolved_call_id,
                name,
                arguments,
                context=context,
                timeout_ms=timeout_ms,
            )
        except Exception as exc:
            if getattr(exc, "call_id", None) is None:
                try:
                    exc.call_id = resolved_call_id  # type: ignore[attr-defined]
                except Exception:  # pragma: no cover - defensive
                    pass
            raise

    def _call_tool(
        self,
        call_id: str,
        name: str,
        arguments: Optional[Mapping[str, Any]],
        *,
        context: Optional[Mapping[str, Any]],
        timeout_ms: Optional[int],
    ) -> McpToolResult:
        self._ensure_open()
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("tool name is required")
        tool_name = name.strip()
        if not self._tool_allowed(tool_name):
            raise PermissionDeniedError(
                f"tool {tool_name!r} is not allowed on server {self.server.name!r}"
            )
        api = self._mcp_api
        timeout = self._call_timeout(timeout_ms)
        with self._call_lock:
            self._extra_context = dict(context) if context else None
            try:
                # Snapshot headers in the caller's context so traceparent and
                # context headers belong to this RPC, then send through Auth.
                self._call_snapshot = self._current_headers()
                payload = dict(arguments or {})

                async def invoke() -> Any:
                    with api.fail_after(timeout):
                        return await self._session.call_tool(
                            tool_name,
                            payload,
                            read_timeout_seconds=timedelta(seconds=timeout),
                        )

                try:
                    result = self._portal.call(invoke)
                except TimeoutError as exc:
                    raise self._timeout_error(
                        f"call_tool {tool_name}", timeout, call_id
                    ) from exc
                except Exception as exc:
                    raise wrap_upstream(
                        exc,
                        context=f"mcp call_tool {self.server.name}.{tool_name}",
                        call_id=call_id,
                    ) from exc
            finally:
                self._extra_context = None
                self._call_snapshot = self._base_headers
        return McpToolResult(
            call_id=call_id,
            is_error=bool(
                getattr(result, "isError", False) or getattr(result, "is_error", False)
            ),
            content=getattr(result, "content", None),
            server=self.server.name,
            tool=tool_name,
        )

    def _to_tool(self, raw_tool: Any) -> Optional[McpTool]:
        if isinstance(raw_tool, Mapping):
            name = raw_tool.get("name")
            description = raw_tool.get("description") or ""
            schema = raw_tool.get("inputSchema") or raw_tool.get("input_schema") or {}
        else:
            name = getattr(raw_tool, "name", None)
            description = getattr(raw_tool, "description", None) or ""
            schema = getattr(raw_tool, "inputSchema", None) or getattr(
                raw_tool, "input_schema", None
            ) or {}
        if not isinstance(name, str) or not name:
            return None
        return McpTool(
            server=self.server.name,
            name=name,
            alias=f"{self.server.name}__{name}",
            description=str(description),
            input_schema=dict(schema) if isinstance(schema, Mapping) else {},
        )

    def __repr__(self) -> str:
        return (
            f"McpSession(server={self.server.name!r}, type={self.server.type!r}, "
            f"open={not self._closed})"
        )


class McpService:
    """Load ``MCP_CONFIG_PATH`` and expose sessions and the aggregated catalog."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
        *,
        environment: Optional[Mapping[str, str]] = None,
        stdio_allowlist: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._environment: Mapping[str, str] = (
            os.environ if environment is None else environment
        )
        if stdio_allowlist is None:
            raw = self._environment.get(STDIO_ALLOWLIST_ENV, "")
            self._stdio_allowlist: Tuple[str, ...] = tuple(
                part.strip() for part in str(raw).split(os.pathsep) if part.strip()
            )
        else:
            self._stdio_allowlist = tuple(str(item) for item in stdio_allowlist if item)

        self._lock = threading.RLock()
        self._servers: Dict[str, McpServer] = {}
        self._loaded = False
        self._ever_loaded = False
        self._stamp: Optional[tuple] = None
        self._last_reload_error: Optional[str] = None
        self._generation = 0

    # ── configuration ───────────────────────────────────────────────

    @property
    def config_path(self) -> Optional[str]:
        raw = self._environment.get(MCP_CONFIG_ENV)
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    @property
    def last_reload_error(self) -> Optional[str]:
        with self._lock:
            return self._last_reload_error

    def servers(self) -> Dict[str, McpServer]:
        """Enabled and usable servers from the current config snapshot."""
        with self._lock:
            self._ensure_loaded()
            return dict(self._servers)

    def server(self, name: str) -> McpServer:
        with self._lock:
            self._ensure_loaded()
            server = self._servers.get(name)
        if server is None:
            raise NotFoundError(f"unknown MCP server {name!r}")
        return server

    def _handle_load_failure(self, exc: BaseException, path: Path, stamp: Optional[tuple]) -> None:
        with self._lock:
            self._last_reload_error = f"{type(exc).__name__}: {exc}"
            if self._ever_loaded:
                # Keep serving the last good snapshot; don't reparse until it changes.
                self._stamp = stamp
                self._loaded = True
                return
        raise ConfigurationError(f"invalid MCP config at {path}: {exc}") from exc

    def _ensure_loaded(self) -> None:
        path_raw = self.config_path
        if not path_raw:
            with self._lock:
                if self._servers:
                    self._generation += 1
                self._servers = {}
                self._loaded = True
                self._stamp = None
                self._last_reload_error = None
            return
        path = Path(path_raw)
        try:
            stat = path.stat()
        except FileNotFoundError:
            with self._lock:
                if self._servers:
                    self._generation += 1
                self._servers = {}
                self._loaded = True
                self._stamp = None
                self._last_reload_error = None
            return
        except OSError as exc:
            self._handle_load_failure(exc, path, None)
            return
        stamp: Optional[tuple] = (str(path), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._loaded and stamp == self._stamp:
                return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            incoming = self._parse_config(payload)
            with self._lock:
                merged = self._merge(
                    self._servers if self._ever_loaded else {}, incoming
                )
        except Exception as exc:
            self._handle_load_failure(exc, path, stamp)
            return
        with self._lock:
            if merged != self._servers:
                self._generation += 1
            self._servers = merged
            self._stamp = stamp
            self._loaded = True
            self._ever_loaded = True
            self._last_reload_error = None

    def _parse_config(self, payload: Any) -> Dict[str, McpServer]:
        if not isinstance(payload, Mapping):
            raise ConfigurationError("MCP config must be a JSON object")
        version = payload.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != MCP_CONFIG_VERSION:
            raise ConfigurationError(
                f"unsupported MCP config version {version!r}; "
                f"expected {MCP_CONFIG_VERSION}"
            )
        raw_servers = payload.get("mcpServers") or {}
        if not isinstance(raw_servers, Mapping):
            raise ConfigurationError("MCP config 'mcpServers' must be an object")
        parsed: Dict[str, McpServer] = {}
        for name, raw in raw_servers.items():
            if not isinstance(name, str) or not name.strip():
                raise ConfigurationError(
                    "MCP config server names must be non-empty strings"
                )
            if not isinstance(raw, Mapping):
                raise ConfigurationError(f"mcp server {name!r} must be an object")
            enabled = raw.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ConfigurationError(
                    f"mcp server {name!r}: enabled must be a boolean"
                )
            if not enabled:
                continue
            server = _parse_server(name, raw)
            if server.type == "stdio":
                if not server.command or server.command not in self._stdio_allowlist:
                    logger.warning(
                        "mcp server %r skipped: stdio command %r is not in the allowlist",
                        name,
                        server.command,
                    )
                    continue
            parsed[name] = server
        return parsed

    @staticmethod
    def _merge(
        previous: Mapping[str, McpServer], incoming: Mapping[str, McpServer]
    ) -> Dict[str, McpServer]:
        merged: Dict[str, McpServer] = {}
        for name, server in incoming.items():
            old = previous.get(name)
            if old is not None and old != server and server.managed_by != "platform":
                logger.warning(
                    "mcp server %r override refused: managedBy=%r",
                    name,
                    server.managed_by,
                )
                merged[name] = old
            else:
                merged[name] = server
        return merged

    # ── headers ─────────────────────────────────────────────────────

    def _routing_session_id(self) -> str:
        value = self._environment.get(ROUTING_SESSION_ENV)
        if isinstance(value, str) and value.strip():
            return value.strip()
        try:
            hostname = Path("/etc/hostname").read_text(encoding="utf-8").strip()
        except OSError:
            hostname = ""
        if not hostname:
            hostname = socket.gethostname()
        return hashlib.sha256(hostname.encode("utf-8")).hexdigest()[:32]

    def _require_trusted_http(self, server: McpServer) -> None:
        url = server.url or ""
        parsed = urlparse(url)
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and self._config.allow_insecure
        ):
            raise ConfigurationError(
                f"mcp server {server.name!r} must use https; workload tokens are never "
                "sent over plain http (pass allow_insecure=True for local debugging)"
            )
        if not self._config.is_trusted_url(url):
            raise ConfigurationError(
                f"mcp server {server.name!r} origin is not trusted for workload "
                "credentials; list it in trusted_origins / "
                "AGENTRUNTIME_TRUSTED_ORIGINS if the platform owns that endpoint"
            )

    def _resolve_headers(
        self, server: McpServer, context: Mapping[str, Any]
    ) -> Dict[str, str]:
        headers: Dict[str, str] = dict(server.headers)
        for header, key in server.headers_from_context.items():
            value = context.get(key)
            if value is None and key == "routing_session_id":
                value = self._routing_session_id()
            if value is not None:
                headers[header] = str(value)
        if server.type in HTTP_TRANSPORTS:
            self._require_trusted_http(server)
            token = require_identity_token(self._environment)
            headers["Authorization"] = f"Bearer {token}"
        trace_headers: Dict[str, str] = {}
        inject_trace_context(trace_headers)
        headers.update(trace_headers)
        return headers

    # ── sessions & catalog ──────────────────────────────────────────

    def _is_session_current(
        self, name: str, server: McpServer, generation: int
    ) -> bool:
        with self._lock:
            try:
                self._ensure_loaded()
            except ConfigurationError:
                return False
            return (
                self._generation == generation
                and self._servers.get(name) == server
            )

    def session(
        self,
        name: str,
        *,
        context: Optional[Mapping[str, Any]] = None,
    ) -> McpSession:
        """Build an unopened session for ``name``; use it as a context manager."""
        with self._lock:
            self._ensure_loaded()
            server = self._servers.get(name)
            generation = self._generation
        if server is None:
            raise NotFoundError(f"unknown MCP server {name!r}")
        return McpSession(
            server,
            resolve_headers=lambda ctx: self._resolve_headers(server, ctx),
            context=context,
            is_current=lambda: self._is_session_current(name, server, generation),
        )

    def sessions(
        self,
        *,
        context: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, McpSession]:
        """Build unopened sessions for every enabled server."""
        return {
            name: self.session(name, context=context) for name in self.servers()
        }

    def tools(
        self, *, context: Optional[Mapping[str, Any]] = None
    ) -> List[McpTool]:
        """Aggregated, alias-stable tool catalog across enabled servers."""
        catalog: List[McpTool] = []
        for name in self.servers():
            try:
                with self.session(name, context=context) as session:
                    catalog.extend(session.list_tools())
            except (
                UpstreamSDKError,
                AuthenticationError,
                NotSupportedError,
                RequestTimeoutError,
            ) as exc:
                logger.warning(
                    "mcp tools skipped server %r: %s", name, type(exc).__name__
                )
                continue
        return catalog

    def call_tool(
        self,
        alias: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        context: Optional[Mapping[str, Any]] = None,
        timeout_ms: Optional[int] = None,
        call_id: Optional[str] = None,
    ) -> McpToolResult:
        """Call a tool by its ``<server>__<tool>`` alias."""
        resolved_call_id = call_id or uuid.uuid4().hex
        try:
            if not isinstance(alias, str) or not alias.strip():
                raise ValidationError("tool alias is required")
            servers = self.servers()
            for name in sorted(servers, key=len, reverse=True):
                prefix = f"{name}__"
                if alias.startswith(prefix):
                    tool_name = alias[len(prefix):]
                    with self.session(name, context=context) as session:
                        return session.call_tool(
                            tool_name,
                            arguments,
                            timeout_ms=timeout_ms,
                            call_id=resolved_call_id,
                        )
            raise ValidationError(f"unknown MCP tool alias {alias!r}")
        except Exception as exc:
            if getattr(exc, "call_id", None) is None:
                try:
                    exc.call_id = resolved_call_id  # type: ignore[attr-defined]
                except Exception:  # pragma: no cover - defensive
                    pass
            raise

    def __repr__(self) -> str:
        try:
            names = sorted(self.servers())
        except Exception:  # pragma: no cover - config failure during repr
            names = sorted(self._servers)
        return (
            f"McpService(config_path={self.config_path!r}, "
            f"servers={names!r})"
        )


__all__ = [
    "DEFAULT_CALL_TIMEOUT_S",
    "DEFAULT_CONNECT_TIMEOUT_S",
    "DEFAULT_LIST_TIMEOUT_S",
    "HTTP_TRANSPORTS",
    "MCP_CONFIG_ENV",
    "MCP_CONFIG_VERSION",
    "McpServer",
    "McpService",
    "McpSession",
    "McpTool",
    "McpToolResult",
    "STDIO_ALLOWLIST_ENV",
    "SUPPORTED_TRANSPORTS",
]
