# -*- coding: utf-8 -*-
"""HTTP transport for platform native endpoints.

The E2B and AgentScope data planes are driven by their own SDK clients; this
transport only serves ``/v1`` platform endpoints (bootstrap, otel, identity,
gateway) and applies the SDK-wide conventions: bearer auth, request ids,
idempotency tokens, bounded retries and error mapping.
"""
from __future__ import annotations

import random
import threading
import time
import uuid
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

import httpx

from .config import RuntimeConfig
from .errors import (
    APIError,
    ConfigurationError,
    ConnectionError as SdkConnectionError,
    RequestTimeoutError,
    api_error_from_response,
)

#: Statuses that are safe to retry when the request is idempotent.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
#: HTTP methods that never change server state on their own.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

_BACKOFF_BASE = 0.2
_BACKOFF_MAX = 8.0
_RETRY_AFTER_MAX = 30.0

_SENSITIVE_HEADERS = frozenset({"authorization", "x-api-key", "cookie"})


def _redact_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    return {
        key: ("***" if key.lower() in _SENSITIVE_HEADERS else value)
        for key, value in headers.items()
    }


def _parse_retry_after(response: httpx.Response) -> Optional[float]:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, _RETRY_AFTER_MAX)


def _parse_error_payload(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        text = (response.text or "").strip()
        return text[:500] if text else None


def inject_trace_context(headers: Dict[str, str]) -> None:
    """Add W3C trace context when an OpenTelemetry API is importable."""
    try:
        from opentelemetry import propagate
    except ImportError:
        return
    try:
        propagate.inject(headers)
    except Exception:  # pragma: no cover - never break a request on tracing
        return


class Transport:
    """Synchronous HTTP client bound to one :class:`RuntimeConfig`."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        client: Optional[httpx.Client] = None,
        sleeper: Any = time.sleep,
        clock: Any = time.monotonic,
        rng: Any = random.random,
    ) -> None:
        self._config = config
        self._sleeper = sleeper
        self._clock = clock
        self._rng = rng
        self._lock = threading.Lock()
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(config.timeout),
            verify=config.verify,
            proxy=config.proxy,
            follow_redirects=False,
        )
        self._closed = False

    @property
    def config(self) -> RuntimeConfig:
        return self._config

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "Transport":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ── request plumbing ────────────────────────────────────────────

    def resolve_url(self, path: str, base_url: Optional[str] = None) -> str:
        """Resolve a request path against a module base URL or the entry point.

        Concatenation is deliberate: ``urljoin`` reads ``foo:bar`` as a scheme,
        which would drop the host for paths such as ``resource-token-auths:complete``.
        """
        if path.startswith(("http://", "https://")):
            return path
        base = (base_url or self._config.base_url).rstrip("/")
        if not path:
            return base
        if not path.startswith("/"):
            path = "/" + path
        return base + path

    def request(
        self,
        method: str,
        path: str,
        *,
        base_url: Optional[str] = None,
        params: Optional[Mapping[str, Any]] = None,
        json_body: Optional[Any] = None,
        timeout: Optional[float] = None,
        headers: Optional[Mapping[str, str]] = None,
        idempotent: Optional[bool] = None,
        client_token: Optional[str] = None,
        raw: bool = False,
    ) -> Any:
        """Perform a request and return parsed JSON, or the response if ``raw``.

        Args:
            method: HTTP method.
            path: Absolute URL, or a path resolved against ``base_url``.
            base_url: Module base URL from bootstrap; defaults to the entry point.
            params: Query string parameters.
            json_body: JSON request body.
            timeout: Overrides the configured per-request timeout.
            headers: Extra headers; they win over the configured defaults.
            idempotent: Force retry eligibility; inferred from the method when
                omitted. Retries also happen for non-idempotent requests that
                carry a ``client_token``.
            client_token: Idempotency key sent as ``X-Client-Token``.
            raw: Return the :class:`httpx.Response` instead of parsed JSON.
        """
        upper = method.upper()
        url = self.resolve_url(path, base_url)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ConfigurationError(
                f"request URL must be an http(s) URL, got {url!r}"
            )
        if parsed.scheme == "http" and not self._config.allow_insecure:
            raise ConfigurationError(
                "plain http endpoints are rejected; pass allow_insecure=True "
                "for local debugging"
            )
        if parsed.username or parsed.password:
            raise ConfigurationError("request URL must not embed credentials")
        request_id = uuid.uuid4().hex

        request_headers: Dict[str, str] = dict(self._config.headers())
        if not self._config.is_trusted_url(url):
            # Platform credentials stay bound to the entry origin or explicitly
            # trusted origins; cross-origin calls need their own credentials.
            request_headers.pop("Authorization", None)
        request_headers["X-Request-ID"] = request_id
        if client_token:
            request_headers["X-Client-Token"] = client_token
        if headers:
            request_headers.update(dict(headers))
        inject_trace_context(request_headers)

        retryable = (
            (upper in IDEMPOTENT_METHODS) if idempotent is None else bool(idempotent)
        ) or bool(client_token)

        attempts = self._config.max_retries + 1 if retryable else 1
        last_exc: Optional[BaseException] = None

        for attempt in range(attempts):
            try:
                response = self._client.request(
                    upper,
                    url,
                    params=dict(params) if params else None,
                    json=json_body,
                    headers=request_headers,
                    timeout=timeout if timeout is not None else self._config.timeout,
                )
            except httpx.TimeoutException as exc:
                last_exc = RequestTimeoutError(
                    f"{upper} {url} timed out after "
                    f"{timeout or self._config.timeout}s: {exc}"
                )
                if attempt + 1 >= attempts:
                    raise last_exc from exc
                self._sleep_backoff(attempt, None)
                continue
            except httpx.HTTPError as exc:
                last_exc = SdkConnectionError(f"{upper} {url} failed: {exc}")
                if attempt + 1 >= attempts:
                    raise last_exc from exc
                self._sleep_backoff(attempt, None)
                continue

            if 200 <= response.status_code < 300:
                if raw:
                    return response
                if not response.content:
                    return None
                try:
                    return response.json()
                except ValueError as exc:
                    raise api_error_from_response(
                        response.status_code,
                        response.text[:500],
                        request_id=response.headers.get("X-Request-ID", request_id),
                    ) from exc

            if 300 <= response.status_code < 400:
                raise APIError(
                    f"unexpected redirect (HTTP {response.status_code}) from "
                    f"{upper} {url}",
                    status_code=response.status_code,
                    request_id=response.headers.get("X-Request-ID", request_id),
                )

            retry_after = _parse_retry_after(response)
            if (
                response.status_code in RETRYABLE_STATUS
                and attempt + 1 < attempts
            ):
                self._sleep_backoff(attempt, retry_after)
                continue

            raise api_error_from_response(
                response.status_code,
                _parse_error_payload(response),
                request_id=response.headers.get("X-Request-ID", request_id),
                retry_after=retry_after,
            )

        # Defensive: the loop either returns or raises.
        raise last_exc or SdkConnectionError(f"{upper} {url} failed")  # pragma: no cover

    def _sleep_backoff(self, attempt: int, retry_after: Optional[float]) -> None:
        if retry_after is not None:
            delay = retry_after
        else:
            delay = min(_BACKOFF_MAX, _BACKOFF_BASE * (2**attempt))
            delay += delay * 0.2 * self._rng()
        if delay > 0:
            self._sleeper(delay)

    def debug_headers(self) -> Dict[str, str]:
        """Headers with secrets redacted, for diagnostics."""
        return _redact_headers(self._config.headers())


__all__ = [
    "IDEMPOTENT_METHODS",
    "RETRYABLE_STATUS",
    "Transport",
    "inject_trace_context",
]
