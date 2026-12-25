# -*- coding: utf-8 -*-
"""Client configuration resolved from arguments and environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .errors import ConfigurationError

ENV_URL = "AGENTRUNTIME_URL"
ENV_API_KEY = "AGENTRUNTIME_API_KEY"
ENV_WORKSPACE_ID = "AGENTRUNTIME_WORKSPACE_ID"
ENV_TIMEOUT = "AGENTRUNTIME_TIMEOUT"
ENV_MAX_RETRIES = "AGENTRUNTIME_MAX_RETRIES"
ENV_TRUSTED_ORIGINS = "AGENTRUNTIME_TRUSTED_ORIGINS"

DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_USER_AGENT = "apasara-agentruntime-python/0.1.0"

_REDACTED = "***"


def url_origin(url: str) -> Optional[str]:
    """Return ``scheme://host:port`` for an http(s) URL, or ``None``."""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return f"{parsed.scheme}://{parsed.hostname.lower()}:{port}"


def _normalize_origin(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigurationError("trusted origin must be a non-empty URL string")
    candidate = raw.strip().rstrip("/")
    origin = url_origin(candidate)
    if origin is None:
        raise ConfigurationError(
            f"trusted origin {raw!r} must be an http(s) origin"
        )
    parsed = urlparse(candidate)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ConfigurationError(
            f"trusted origin {raw!r} must not include a path, query or fragment"
        )
    return origin


def _positive_float(name: str, raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be greater than 0, got {value}")
    return value


def _non_negative_int(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer, got {raw!r}") from exc
    if value < 0:
        raise ConfigurationError(f"{name} must not be negative, got {value}")
    return value


@dataclass(frozen=True)
class RuntimeConfig:
    """Immutable client configuration.

    Args:
        url: Platform entry point, e.g. ``https://agentruntime.com``.
        api_key: Platform API key sent as ``Authorization: Bearer``.
        workspace_id: Optional workspace scope forwarded as ``X-Workspace-Id``.
        timeout: Per-request timeout for platform native endpoints, seconds.
        max_retries: Retry budget for idempotent platform native requests.
        default_headers: Extra headers added to every platform native request.
        user_agent: Overrides the default ``User-Agent``.
        allow_insecure: Permit a plain ``http://`` URL (local debugging only).
        proxy: Proxy URL handed to the underlying HTTP client.
        verify: TLS verification setting handed to the underlying HTTP client.
    """

    url: str
    api_key: str
    workspace_id: Optional[str] = None
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    default_headers: Mapping[str, str] = field(default_factory=dict)
    user_agent: str = DEFAULT_USER_AGENT
    allow_insecure: bool = False
    proxy: Optional[str] = None
    verify: Any = True
    trusted_origins: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.url or not isinstance(self.url, str):
            raise ConfigurationError("url is required")
        parsed = urlparse(self.url)
        if parsed.scheme not in ("https", "http"):
            raise ConfigurationError(
                f"url must be an http(s) URL, got {self.url!r}"
            )
        if parsed.scheme == "http" and not self.allow_insecure:
            raise ConfigurationError(
                "plain http URLs are rejected; pass allow_insecure=True for "
                "local debugging"
            )
        if not self.api_key or not isinstance(self.api_key, str):
            raise ConfigurationError(
                "api_key is required (argument or AGENTRUNTIME_API_KEY)"
            )
        if self.timeout <= 0:
            raise ConfigurationError("timeout must be greater than 0")
        if self.max_retries < 0:
            raise ConfigurationError("max_retries must not be negative")
        if self.trusted_origins:
            object.__setattr__(
                self,
                "trusted_origins",
                tuple(_normalize_origin(item) for item in self.trusted_origins),
            )

    @property
    def base_url(self) -> str:
        """The entry point without a trailing slash."""
        return self.url.rstrip("/")

    @property
    def origin(self) -> Optional[str]:
        """Normalized origin of the configured entry point."""
        return url_origin(self.url)

    def is_trusted_url(self, url: str) -> bool:
        """Whether platform credentials may be attached to ``url``.

        Only the entry point's own origin or origins explicitly listed in
        ``trusted_origins`` (``AGENTRUNTIME_TRUSTED_ORIGINS``) are trusted.
        """
        origin = url_origin(url)
        if origin is None:
            return False
        return origin == self.origin or origin in self.trusted_origins

    def headers(self) -> Dict[str, str]:
        """Headers applied to every platform native request."""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if self.workspace_id:
            headers["X-Workspace-Id"] = self.workspace_id
        headers.update(dict(self.default_headers))
        return headers

    def redacted(self) -> Dict[str, Any]:
        """Configuration without secrets, safe for logs and ``repr``."""
        return {
            "url": self.url,
            "api_key": _REDACTED,
            "workspace_id": self.workspace_id,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "allow_insecure": self.allow_insecure,
            "trusted_origins": self.trusted_origins,
        }

    @classmethod
    def resolve(
        cls,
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
        trusted_origins: Optional[Sequence[str]] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> "RuntimeConfig":
        """Merge explicit arguments over environment variables and defaults."""
        environment: Mapping[str, str] = os.environ if env is None else env

        resolved_url = url or environment.get(ENV_URL) or ""
        resolved_key = api_key or environment.get(ENV_API_KEY) or ""
        resolved_workspace = workspace_id or environment.get(ENV_WORKSPACE_ID)

        resolved_timeout = timeout
        if resolved_timeout is None:
            raw = environment.get(ENV_TIMEOUT)
            resolved_timeout = _positive_float(ENV_TIMEOUT, raw) if raw else DEFAULT_TIMEOUT

        resolved_retries = max_retries
        if resolved_retries is None:
            raw = environment.get(ENV_MAX_RETRIES)
            resolved_retries = (
                _non_negative_int(ENV_MAX_RETRIES, raw) if raw else DEFAULT_MAX_RETRIES
            )

        if trusted_origins is None:
            raw_origins = environment.get(ENV_TRUSTED_ORIGINS, "")
            resolved_origins: Tuple[str, ...] = tuple(
                part.strip() for part in str(raw_origins).split(",") if part.strip()
            )
        else:
            resolved_origins = tuple(str(item) for item in trusted_origins)

        return cls(
            url=resolved_url,
            api_key=resolved_key,
            workspace_id=resolved_workspace,
            timeout=float(resolved_timeout),
            max_retries=int(resolved_retries),
            default_headers=dict(default_headers or {}),
            user_agent=user_agent or DEFAULT_USER_AGENT,
            allow_insecure=allow_insecure,
            proxy=proxy,
            verify=verify,
            trusted_origins=resolved_origins,
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"RuntimeConfig({self.redacted()!r})"


__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT",
    "ENV_API_KEY",
    "ENV_MAX_RETRIES",
    "ENV_TIMEOUT",
    "ENV_TRUSTED_ORIGINS",
    "ENV_URL",
    "ENV_WORKSPACE_ID",
    "RuntimeConfig",
    "url_origin",
]
