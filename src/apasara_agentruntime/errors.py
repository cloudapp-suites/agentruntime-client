# -*- coding: utf-8 -*-
"""Exception hierarchy shared by every AgentRuntime module."""
from __future__ import annotations

from typing import Any, Dict, Optional

#: HTTP status -> exception class, filled in at the bottom of this module.
_STATUS_MAP: Dict[int, type] = {}


class AgentRuntimeError(Exception):
    """Base class for every error raised by this SDK."""


class ConfigurationError(AgentRuntimeError):
    """Local configuration or bootstrap response is unusable."""


class TransportError(AgentRuntimeError):
    """A request never produced a usable HTTP response."""


class ConnectionError(TransportError):  # noqa: A001 - intentional public name
    """The endpoint could not be reached."""


class RequestTimeoutError(TransportError):
    """The request exceeded its timeout."""


class APIError(AgentRuntimeError):
    """The platform answered with an error status."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        code: Optional[str] = None,
        request_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.request_id = request_id
        self.details = details or {}
        self.retry_after = retry_after

    def __str__(self) -> str:
        parts = [self.message]
        if self.status_code is not None:
            parts.append(f"status={self.status_code}")
        if self.code:
            parts.append(f"code={self.code}")
        if self.request_id:
            parts.append(f"request_id={self.request_id}")
        return " | ".join(parts)


class ValidationError(APIError):
    """400 - the request was rejected as malformed."""


class AuthenticationError(APIError):
    """401 - credentials missing, invalid or expired."""


class PermissionDeniedError(APIError):
    """403 - credentials valid but not allowed."""


class NotFoundError(APIError):
    """404 - the resource does not exist."""


class ConflictError(APIError):
    """409 - the resource state rejects the request."""


class RateLimitError(APIError):
    """429 - retry later."""


class QuotaExceededError(APIError):
    """402 - a platform quota was exceeded."""


class InternalServerError(APIError):
    """5xx - the platform failed to serve the request."""


class NotSupportedError(AgentRuntimeError):
    """The backend or an optional dependency cannot serve this call."""


class UpstreamSDKError(AgentRuntimeError):
    """An upstream SDK (E2B / AgentScope / MCP) failed or returned an error payload."""

    def __init__(
        self,
        message: str,
        *,
        cause: Optional[BaseException] = None,
        call_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.cause = cause
        self.call_id = call_id


class SandboxReleaseError(UpstreamSDKError):
    """Releasing a sandbox did not confirm success."""


def api_error_from_response(
    status_code: int,
    payload: Any,
    *,
    request_id: Optional[str] = None,
    retry_after: Optional[float] = None,
) -> APIError:
    """Build the most specific :class:`APIError` for an HTTP error response."""
    message = "request failed"
    code: Optional[str] = None
    details: Dict[str, Any] = {}

    if isinstance(payload, dict):
        details = dict(payload)
        for key in ("message", "detail", "error", "Message", "errorMessage"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                message = value
                break
        for key in ("code", "Code", "error_code", "__type"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                code = value
                break
    elif isinstance(payload, str) and payload.strip():
        message = payload.strip()

    cls = _STATUS_MAP.get(status_code)
    if cls is None:
        cls = InternalServerError if status_code >= 500 else APIError
    return cls(
        message,
        status_code=status_code,
        code=code,
        request_id=request_id,
        details=details,
        retry_after=retry_after,
    )


def wrap_upstream(
    exc: BaseException, *, context: str, call_id: Optional[str] = None
) -> UpstreamSDKError:
    """Wrap an exception raised inside an upstream SDK.

    Only the exception type is included in the message: upstream error bodies
    can echo request payloads or credentials, so the original exception stays
    attached as ``cause`` for local debugging instead of being formatted.
    """
    suffix = f" [call_id={call_id}]" if call_id else ""
    return UpstreamSDKError(
        f"{context}: {exc.__class__.__name__}{suffix}",
        cause=exc,
        call_id=call_id,
    )


_STATUS_MAP.update(
    {
        400: ValidationError,
        401: AuthenticationError,
        402: QuotaExceededError,
        403: PermissionDeniedError,
        404: NotFoundError,
        409: ConflictError,
        429: RateLimitError,
        500: InternalServerError,
        502: InternalServerError,
        503: InternalServerError,
        504: InternalServerError,
    }
)

__all__ = [
    "AgentRuntimeError",
    "APIError",
    "AuthenticationError",
    "ConfigurationError",
    "ConflictError",
    "ConnectionError",
    "InternalServerError",
    "NotSupportedError",
    "NotFoundError",
    "PermissionDeniedError",
    "QuotaExceededError",
    "RateLimitError",
    "RequestTimeoutError",
    "SandboxReleaseError",
    "TransportError",
    "UpstreamSDKError",
    "ValidationError",
    "api_error_from_response",
    "wrap_upstream",
]
