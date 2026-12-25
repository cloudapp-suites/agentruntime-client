# -*- coding: utf-8 -*-
"""Memory service: mem0 pass-through plus platform config, scoping and fail-open.

Two layers share one namespace:

* ``getClient()`` returns the native ``mem0.MemoryClient`` bound to the
  platform endpoint, API key and tenant namespace - the escape hatch.
* The scoped operations (``search`` / ``add`` / ``get`` / ``list`` /
  ``delete`` / ``recall`` / ``remember``) enforce ``user_id`` + ``agent_id``
  on every call, apply the ``MEM0_CONFIG_PATH`` defaults (``topK``,
  ``minScore``, ``timeoutMs``, ``failOpen``, ``autoSearch``, ``autoAdd``) and
  degrade gracefully when ``failOpen`` is on.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import httpx

from ..bootstrap import BootstrapLoader, Mem0EndpointConfig
from ..config import RuntimeConfig
from ..errors import (
    ConfigurationError,
    NotSupportedError,
    PermissionDeniedError,
    ValidationError,
)
from ..transport import Transport
from ..upstream import mem0 as mem0_adapter

logger = logging.getLogger("apasara_agentruntime.memory")

MEMORY_CONFIG_ENV = "MEM0_CONFIG_PATH"
MEMORY_CONFIG_VERSION = 1
MEMORY_MODE_PLATFORM = "platform"
MEMORY_MODE_SELF_HOSTED = "self_hosted"

#: Scope headers attached to get/delete so the platform can re-check ownership.
MEM0_SCOPE_USER_HEADER = "X-Mem0-User-Id"
MEM0_SCOPE_AGENT_HEADER = "X-Mem0-Agent-Id"

#: Longest fact accepted by the scoped write helpers.
MAX_FACT_CHARS = 1000

_DEGRADED = object()
_DEGRADABLE_MEM0_ERRORS = frozenset({"NetworkError", "RateLimitError", "MemoryError"})
_SECRET_MARKERS = (
    "-----begin",
    "bearer ",
    "authorization:",
    "password=",
    "api_key=",
    "apikey=",
    "secret_key=",
)


@dataclass(frozen=True)
class MemoryDefaults:
    """Resolved ``defaults`` block of the memory configuration."""

    top_k: int = 5
    min_score: Optional[float] = None
    timeout_ms: int = 3000
    fail_open: bool = True
    auto_search: bool = True
    auto_add: bool = True


@dataclass(frozen=True)
class MemoryConfig:
    """Resolved memory configuration without secrets."""

    version: int = MEMORY_CONFIG_VERSION
    mode: str = MEMORY_MODE_PLATFORM
    endpoint: Optional[str] = None
    api_key_file: Optional[str] = None
    namespace: Optional[str] = None
    defaults: MemoryDefaults = MemoryDefaults()
    source: str = "defaults"


class _MemoryKeyUnavailable(ConfigurationError):
    """The configured apiKeyFile is missing or empty."""


def _short_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _is_degradable(exc: BaseException) -> bool:
    """Whether ``failOpen`` may swallow this failure.

    Only availability failures qualify: missing apiKeyFile, an unreachable or
    temporarily unavailable endpoint, transport/timeout errors, 408/429/5xx
    and mem0's exact NetworkError/RateLimitError/MemoryError classes.
    Auth, validation, quota and installation errors always surface; matching is
    by exact class name so mem0's AuthenticationError (a MemoryError subclass)
    is never treated as availability.
    """
    if isinstance(exc, (_MemoryKeyUnavailable, mem0_adapter.Mem0EndpointUnavailable)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response is not None and exc.response.status_code in (
            408,
            429,
            500,
            502,
            503,
            504,
        )
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    return type(exc).__name__ in _DEGRADABLE_MEM0_ERRORS


def _scope_headers(user_id: str, agent_id: str) -> Dict[str, str]:
    return {MEM0_SCOPE_USER_HEADER: user_id, MEM0_SCOPE_AGENT_HEADER: agent_id}


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"memory defaults.{field} must be a positive integer")
    return value


def _bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(f"memory defaults.{field} must be a boolean")
    return value


def parse_defaults(raw: Any) -> MemoryDefaults:
    """Parse the camelCase ``defaults`` block into :class:`MemoryDefaults`."""
    if raw is None:
        return MemoryDefaults()
    if not isinstance(raw, Mapping):
        raise ConfigurationError("memory config 'defaults' must be an object")

    top_k = _positive_int(raw.get("topK", 5), "topK")
    timeout_ms = _positive_int(raw.get("timeoutMs", 3000), "timeoutMs")

    min_score = raw.get("minScore")
    if min_score is not None:
        if isinstance(min_score, bool) or not isinstance(min_score, (int, float)):
            raise ConfigurationError("memory defaults.minScore must be a number")
        min_score = float(min_score)

    return MemoryDefaults(
        top_k=top_k,
        min_score=min_score,
        timeout_ms=timeout_ms,
        fail_open=_bool(raw.get("failOpen", True), "failOpen"),
        auto_search=_bool(raw.get("autoSearch", True), "autoSearch"),
        auto_add=_bool(raw.get("autoAdd", True), "autoAdd"),
    )


def _optional_str(raw: Any, field: str) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigurationError(f"memory config '{field}' must be a string")
    value = raw.strip()
    return value or None


def parse_config(payload: Any, *, source: str) -> MemoryConfig:
    """Validate a ``MEM0_CONFIG_PATH`` document."""
    if not isinstance(payload, Mapping):
        raise ConfigurationError("memory config must be a JSON object")
    version = payload.get("version")
    if version != MEMORY_CONFIG_VERSION:
        raise ConfigurationError(
            f"unsupported memory config version {version!r}; "
            f"expected {MEMORY_CONFIG_VERSION}"
        )
    mode = payload.get("mode", MEMORY_MODE_PLATFORM)
    if mode not in (MEMORY_MODE_PLATFORM, MEMORY_MODE_SELF_HOSTED):
        raise ConfigurationError(
            f"memory config mode {mode!r} is not supported; "
            f"expected 'platform' or 'self_hosted'"
        )
    return MemoryConfig(
        version=version,
        mode=mode,
        endpoint=_optional_str(payload.get("endpoint"), "endpoint"),
        api_key_file=_optional_str(payload.get("apiKeyFile"), "apiKeyFile"),
        namespace=_optional_str(payload.get("namespace"), "namespace"),
        defaults=parse_defaults(payload.get("defaults")),
        source=source,
    )


def _require_scope(user_id: Any, agent_id: Any) -> tuple:
    for field, value in (("user_id", user_id), ("agent_id", agent_id)):
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{field} is required for memory operations")
    return user_id.strip(), agent_id.strip()


def _require_memory_id(memory_id: Any) -> str:
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValidationError("memory_id is required")
    return memory_id.strip()


def _idem_key(user_id: str, agent_id: str, fact: str) -> str:
    normalized = " ".join(fact.split())
    payload = f"{user_id}\x00{agent_id}\x00{normalized}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def _looks_like_secret(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _SECRET_MARKERS)


def _verify_scope(record: Any, user_id: str, agent_id: str) -> None:
    if not isinstance(record, Mapping):
        raise PermissionDeniedError(
            "memory record does not belong to the requested user_id/agent_id"
        )
    if record.get("user_id") != user_id or record.get("agent_id") != agent_id:
        raise PermissionDeniedError(
            "memory does not belong to the requested user_id/agent_id"
        )


def _trim_to_chars(memories: List[Any], max_chars: int) -> List[Any]:
    if max_chars <= 0:
        return []
    kept: List[Any] = []
    used = 0
    for item in memories:
        text = item.get("memory") if isinstance(item, Mapping) else None
        size = len(text) if isinstance(text, str) else len(json.dumps(item, ensure_ascii=False, default=str))
        if used + size > max_chars:
            if kept:
                last = dict(kept[-1]) if isinstance(kept[-1], Mapping) else kept[-1]
                if isinstance(last, dict):
                    last["truncated"] = True
                    kept[-1] = last
            break
        kept.append(item)
        used += size
    return kept


class MemoryService:
    """Memories through the platform's mem0-compatible endpoints."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
        *,
        default_namespace: Optional[str] = None,
        environment: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._default_namespace = default_namespace
        self._environment: Mapping[str, str] = os.environ if environment is None else environment

        self._lock = threading.RLock()
        self._call_lock = threading.RLock()
        self._call_depth = 0
        self._config_snapshot: Optional[MemoryConfig] = None
        self._bootstrap_api_key: Optional[str] = None
        self._stamp: Optional[tuple] = None
        self._last_reload_error: Optional[str] = None
        self._clients: Dict[tuple, Any] = {}
        self._retired_clients: List[Any] = []

    # ── configuration ───────────────────────────────────────────────

    @property
    def config_path(self) -> Optional[str]:
        raw = self._environment.get(MEMORY_CONFIG_ENV)
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    @property
    def config(self) -> MemoryConfig:
        """The resolved configuration snapshot (no secrets)."""
        with self._lock:
            return self._ensure_config()

    @property
    def defaults(self) -> MemoryDefaults:
        """The resolved ``defaults`` block."""
        with self._lock:
            return self._ensure_config().defaults

    @property
    def last_reload_error(self) -> Optional[str]:
        with self._lock:
            return self._last_reload_error

    def _bootstrap_endpoint(self) -> Optional[Mem0EndpointConfig]:
        try:
            return self._bootstrap.require_mem0()
        except ConfigurationError:
            return None

    def _stamp_for(self, path: Path, cfg: Optional[MemoryConfig] = None) -> Optional[tuple]:
        try:
            stat = path.stat()
        except OSError:
            return None
        marker: tuple = (str(path), stat.st_mtime_ns, stat.st_size)
        key_file = cfg.api_key_file if cfg else None
        if key_file:
            try:
                key_stat = Path(key_file).stat()
                marker = marker + (key_file, key_stat.st_mtime_ns, key_stat.st_size)
            except OSError:
                marker = marker + (key_file, None, None)
        return marker

    def _ensure_config(self) -> MemoryConfig:
        path_raw = self.config_path
        if path_raw:
            path = Path(path_raw)
            with self._lock:
                cached = self._config_snapshot
                cached_stamp = self._stamp
            probe_stamp = self._stamp_for(
                path,
                cached if (cached is not None and cached.source == "file") else None,
            )
            if cached is not None and cached_stamp == probe_stamp and probe_stamp is not None:
                return cached

            if probe_stamp is None:
                # Injected file missing: fall back to the bootstrap section.
                return self._bootstrap_config()

            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                cfg = parse_config(payload, source="file")
                stamp = self._stamp_for(path, cfg)
                if cfg.mode == MEMORY_MODE_SELF_HOSTED:
                    raise NotSupportedError(
                        "memory mode 'self_hosted' is not supported by this SDK version; "
                        "configure 'platform' or wait for the local mem0 memory backend"
                    )
                if cfg.endpoint is None:
                    endpoint = self._bootstrap_endpoint()
                    if endpoint is None or not endpoint.host:
                        raise ConfigurationError(
                            "memory config has no endpoint and bootstrap published no memory host"
                        )
                    cfg = replace(cfg, endpoint=endpoint.host)
                if cfg.api_key_file is None:
                    endpoint = self._bootstrap_endpoint()
                    bootstrap_key = endpoint.api_key if endpoint else None
                else:
                    bootstrap_key = None
            except NotSupportedError:
                raise
            except Exception as exc:
                with self._lock:
                    self._last_reload_error = _short_error(exc)
                    if self._config_snapshot is not None and self._config_snapshot.source == "file":
                        # Keep serving the last good configuration.
                        self._stamp = probe_stamp
                        return self._config_snapshot
                raise ConfigurationError(
                    f"invalid memory config at {path}: {exc}"
                ) from exc

            with self._lock:
                stale = list(self._clients.values())
                self._clients.clear()
                self._config_snapshot = cfg
                self._bootstrap_api_key = bootstrap_key
                self._stamp = stamp
                self._last_reload_error = None
            self._retire_clients(stale)
            return cfg

        return self._bootstrap_config()

    def _bootstrap_config(self) -> MemoryConfig:
        endpoint = self._bootstrap.require_mem0()
        cfg = MemoryConfig(
            version=MEMORY_CONFIG_VERSION,
            mode=MEMORY_MODE_PLATFORM,
            endpoint=endpoint.host,
            api_key_file=None,
            namespace=endpoint.namespace,
            defaults=parse_defaults(endpoint.defaults or None),
            source="bootstrap",
        )
        stale: List[Any] = []
        with self._lock:
            if (
                self._config_snapshot is None
                or self._config_snapshot != cfg
                or self._bootstrap_api_key != endpoint.api_key
            ):
                stale = list(self._clients.values())
                self._clients.clear()
            self._config_snapshot = cfg
            self._bootstrap_api_key = endpoint.api_key
            self._stamp = None
        self._retire_clients(stale)
        return cfg

    def _resolve_api_key(self, cfg: MemoryConfig) -> str:
        if cfg.api_key_file:
            path = Path(cfg.api_key_file)
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise _MemoryKeyUnavailable(
                    f"memory apiKeyFile is not readable: {path}"
                ) from exc
            if not value:
                raise _MemoryKeyUnavailable(f"memory apiKeyFile is empty: {path}")
            return value
        return self._bootstrap_api_key or self._config.api_key

    def _resolve_namespace(self, cfg: MemoryConfig, namespace: Optional[str]) -> Optional[str]:
        for candidate in (namespace, self._default_namespace, cfg.namespace):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None

    # ── native client ───────────────────────────────────────────────

    def getClient(
        self,
        namespace: Optional[str] = None,
        *,
        timeout_ms: Optional[int] = None,
    ) -> Any:
        """Return the bound ``mem0.MemoryClient``.

        ``namespace`` overrides the tenant namespace sent as
        ``X-Mem0-Namespace``; it falls back to the constructor default and the
        platform-injected config. Clients are cached per
        ``(endpoint, key, namespace, timeout)``.
        """
        with self._lock:
            cfg = self._ensure_config()
            return self._client_for(cfg, namespace=namespace, timeout_ms=timeout_ms)

    def _client_for(
        self,
        cfg: MemoryConfig,
        *,
        namespace: Optional[str] = None,
        timeout_ms: Optional[int] = None,
    ) -> Any:
        api_key = self._resolve_api_key(cfg)
        resolved_ns = self._resolve_namespace(cfg, namespace)
        timeout_seconds = (
            timeout_ms if timeout_ms is not None else cfg.defaults.timeout_ms
        ) / 1000.0
        key = (
            cfg.endpoint,
            api_key,
            resolved_ns,
            timeout_seconds,
            self._config.proxy,
            str(self._config.verify),
            self._config.workspace_id,
        )
        with self._lock:
            client = self._clients.get(key)
            if client is not None:
                return client
            extra_headers: Dict[str, str] = {}
            if self._config.workspace_id:
                extra_headers["X-Workspace-Id"] = self._config.workspace_id
            extra_headers.update(dict(self._config.default_headers))
            client = mem0_adapter.build_client(
                cfg.endpoint or "",
                api_key,
                namespace=resolved_ns,
                timeout=timeout_seconds,
                proxy=self._config.proxy,
                verify=self._config.verify,
                extra_headers=extra_headers or None,
            )
            self._clients[key] = client
            return client

    # ── scoped operations ───────────────────────────────────────────

    @contextmanager
    def _scoped_session(self):
        """Serialize scoped calls and reclaim retired clients when idle."""
        with self._call_lock:
            first = self._call_depth == 0
            self._call_depth += 1
            try:
                if first:
                    self._flush_retired_clients()
                yield
            finally:
                self._call_depth -= 1

    def _flush_retired_clients(self) -> None:
        with self._lock:
            retired = list(self._retired_clients)
            self._retired_clients.clear()
        self._close_clients(retired)

    def _call(
        self,
        op: str,
        fn: Any,
        *,
        namespace: Optional[str],
        timeout_ms: Optional[int],
        allow_fail_open: bool,
        cfg: Optional[MemoryConfig] = None,
        client: Optional[Any] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        if cfg is None:
            with self._lock:
                cfg = self._ensure_config()
        fail_open = allow_fail_open and cfg.defaults.fail_open
        started = time.monotonic()
        count = 0
        try:
            with self._scoped_session():
                if client is None:
                    with self._lock:
                        client = self._client_for(
                            cfg, namespace=namespace, timeout_ms=timeout_ms
                        )
                scope_token = (
                    mem0_adapter.bind_scope_headers(extra_headers)
                    if extra_headers
                    else None
                )
                try:
                    result = fn(client)
                finally:
                    if scope_token is not None:
                        mem0_adapter.reset_scope_headers(scope_token)
            if isinstance(result, Mapping):
                count = len(result.get("results") or [])
            logger.info(
                "memory op=%s ok=True duration_ms=%.1f count=%d",
                op,
                (time.monotonic() - started) * 1000.0,
                count,
                extra={
                    "op": op,
                    "ok": True,
                    "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
                    "count": count,
                },
            )
            return result
        except (ValidationError, PermissionDeniedError):
            raise
        except Exception as exc:
            logger.warning(
                "memory op=%s ok=False error_type=%s",
                op,
                type(exc).__name__,
                extra={
                    "op": op,
                    "ok": False,
                    "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
                    "count": 0,
                    "error_type": type(exc).__name__,
                },
            )
            if fail_open and _is_degradable(exc):
                return _DEGRADED
            raise

    def search(
        self,
        query: str,
        *,
        user_id: str,
        agent_id: str,
        limit: Optional[int] = None,
        min_score: Optional[float] = None,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> List[Any]:
        """Recall memories for one ``user_id`` + ``agent_id`` scope."""
        user_id, agent_id = _require_scope(user_id, agent_id)
        if not isinstance(query, str) or not query.strip():
            raise ValidationError("query is required and must be a non-empty string")
        with self._lock:
            cfg = self._ensure_config()
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            raise ValidationError("limit must be a positive integer")
        top_k = (
            min(limit, cfg.defaults.top_k) if limit is not None else cfg.defaults.top_k
        )
        threshold = min_score if min_score is not None else cfg.defaults.min_score
        kwargs: Dict[str, Any] = {
            "filters": {"user_id": user_id, "agent_id": agent_id},
            "top_k": int(top_k),
        }
        if threshold is not None:
            kwargs["threshold"] = float(threshold)
        result = self._call(
            "search",
            lambda client: client.search(query, **kwargs),
            namespace=namespace,
            timeout_ms=timeout_ms,
            allow_fail_open=True,
        )
        if result is _DEGRADED:
            return []
        if isinstance(result, Mapping):
            return list(result.get("results") or [])
        if isinstance(result, list):
            return result
        return []

    def add(
        self,
        fact: str,
        *,
        user_id: str,
        agent_id: str,
        run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> Any:
        """Write one stable fact into the scope. Returns the mem0 payload."""
        user_id, agent_id = _require_scope(user_id, agent_id)
        if not isinstance(fact, str) or not fact.strip():
            raise ValidationError("fact must be a non-empty string")
        if len(fact) > MAX_FACT_CHARS:
            raise ValidationError(
                f"fact exceeds {MAX_FACT_CHARS} characters; split or summarize it"
            )
        meta: Dict[str, Any] = dict(metadata or {})
        if run_id is not None:
            meta["run_id"] = run_id
        if session_id is not None:
            meta["session_id"] = session_id
        meta.setdefault("idem_key", _idem_key(user_id, agent_id, fact))
        result = self._call(
            "add",
            lambda client: client.add(
                fact,
                filters={"user_id": user_id, "agent_id": agent_id},
                metadata=meta,
            ),
            namespace=namespace,
            timeout_ms=timeout_ms,
            allow_fail_open=True,
        )
        return None if result is _DEGRADED else result

    def get(
        self,
        memory_id: str,
        *,
        user_id: str,
        agent_id: str,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> Any:
        """Read one memory after checking it belongs to the requested scope."""
        user_id, agent_id = _require_scope(user_id, agent_id)
        memory_id = _require_memory_id(memory_id)
        with self._lock:
            cfg = self._ensure_config()
            client = self._client_for(cfg, namespace=namespace, timeout_ms=timeout_ms)
        record = self._call(
            "get",
            lambda c: c.get(memory_id),
            namespace=namespace,
            timeout_ms=timeout_ms,
            allow_fail_open=False,
            cfg=cfg,
            client=client,
            extra_headers=_scope_headers(user_id, agent_id),
        )
        _verify_scope(record, user_id, agent_id)
        return record

    def list(
        self,
        *,
        user_id: str,
        agent_id: str,
        limit: Optional[int] = None,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> List[Any]:
        """List memories of one ``user_id`` + ``agent_id`` scope."""
        user_id, agent_id = _require_scope(user_id, agent_id)
        with self._lock:
            cfg = self._ensure_config()
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            raise ValidationError("limit must be a positive integer")
        page_size = (
            min(limit, cfg.defaults.top_k) if limit is not None else cfg.defaults.top_k
        )
        result = self._call(
            "list",
            lambda client: client.get_all(
                filters={"user_id": user_id, "agent_id": agent_id},
                page_size=int(page_size),
            ),
            namespace=namespace,
            timeout_ms=timeout_ms,
            allow_fail_open=False,
        )
        if isinstance(result, Mapping):
            return list(result.get("results") or [])
        if isinstance(result, list):
            return result
        return []

    def delete(
        self,
        memory_id: str,
        *,
        user_id: str,
        agent_id: str,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> bool:
        """Delete one memory after checking it belongs to the requested scope.

        The ownership read and the delete share one config snapshot, backend
        and namespace: a hot reload between the two cannot split them across
        different backends.
        """
        user_id, agent_id = _require_scope(user_id, agent_id)
        memory_id = _require_memory_id(memory_id)
        scope_headers = _scope_headers(user_id, agent_id)
        with self._scoped_session():
            with self._lock:
                cfg = self._ensure_config()
                client = self._client_for(
                    cfg, namespace=namespace, timeout_ms=timeout_ms
                )
            record = self._call(
                "get",
                lambda c: c.get(memory_id),
                namespace=namespace,
                timeout_ms=timeout_ms,
                allow_fail_open=False,
                cfg=cfg,
                client=client,
                extra_headers=scope_headers,
            )
            _verify_scope(record, user_id, agent_id)
            self._call(
                "delete",
                lambda c: c.delete(memory_id),
                namespace=namespace,
                timeout_ms=timeout_ms,
                allow_fail_open=False,
                cfg=cfg,
                client=client,
                extra_headers=scope_headers,
            )
        return True

    def recall(
        self,
        query: str,
        *,
        user_id: str,
        agent_id: str,
        limit: Optional[int] = None,
        min_score: Optional[float] = None,
        max_chars: Optional[int] = None,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> List[Any]:
        """Auto-recall helper: honours ``autoSearch`` and ``max_chars``."""
        with self._lock:
            cfg = self._ensure_config()
        if not cfg.defaults.auto_search:
            return []
        results = self.search(
            query,
            user_id=user_id,
            agent_id=agent_id,
            limit=limit,
            min_score=min_score,
            timeout_ms=timeout_ms,
            namespace=namespace,
        )
        if max_chars is None:
            return results
        return _trim_to_chars(results, max_chars)

    def remember(
        self,
        facts: Any,
        *,
        user_id: str,
        agent_id: str,
        run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        timeout_ms: Optional[int] = None,
        namespace: Optional[str] = None,
    ) -> List[Any]:
        """Auto-write helper: honours ``autoAdd``, length caps and secret screening."""
        user_id, agent_id = _require_scope(user_id, agent_id)
        with self._lock:
            cfg = self._ensure_config()
        if not cfg.defaults.auto_add:
            return []
        items = [facts] if isinstance(facts, str) else list(facts or [])
        results: List[Any] = []
        for fact in items:
            if not isinstance(fact, str):
                continue
            text = fact.strip()
            if not text or len(text) > MAX_FACT_CHARS or _looks_like_secret(text):
                logger.info(
                    "memory remember skipped fact",
                    extra={"op": "remember", "ok": True, "count": 0},
                )
                continue
            result = self.add(
                text,
                user_id=user_id,
                agent_id=agent_id,
                run_id=run_id,
                session_id=session_id,
                metadata=metadata,
                timeout_ms=timeout_ms,
                namespace=namespace,
            )
            if result is not None:
                results.append(result)
        return results

    # ── lifecycle ───────────────────────────────────────────────────

    def _retire_clients(self, clients: List[Any]) -> None:
        """Queue replaced clients; they close once no scoped call is in flight."""
        if clients:
            with self._lock:
                self._retired_clients.extend(clients)

    @staticmethod
    def _close_clients(clients: List[Any]) -> None:
        for client in clients:
            http_client = getattr(client, "client", None)
            closer = getattr(http_client, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # pragma: no cover - best effort
                    pass

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients.values()) + list(self._retired_clients)
            self._clients.clear()
            self._retired_clients.clear()
        self._close_clients(clients)

    def __repr__(self) -> str:
        return "MemoryService(mode='mem0', native=True)"


__all__ = [
    "MAX_FACT_CHARS",
    "MEMORY_CONFIG_ENV",
    "MEMORY_CONFIG_VERSION",
    "MEMORY_MODE_PLATFORM",
    "MEMORY_MODE_SELF_HOSTED",
    "MemoryConfig",
    "MemoryDefaults",
    "MemoryService",
    "parse_config",
    "parse_defaults",
]
