# -*- coding: utf-8 -*-
"""apasara-agentruntime: one client for AgentRuntime capabilities.

Modules
-------
``sandbox``
    E2B-compatible sandboxes; returns native ``e2b.Sandbox`` objects.
``browser`` / ``codeinter``
    AgentScope-compatible browser and code sandboxes; returns native
    ``BrowserSandbox`` / ``BaseSandbox`` objects.
``otel``
    OpenTelemetry configuration for platform observability clusters.
``identity`` / ``gateway``
    Workload identities, credential providers, MCP gateways and targets.
``memory``
    mem0-compatible memories; ``runtime.memory.getClient()`` returns a native
    ``mem0.MemoryClient``.
"""
from __future__ import annotations

from .bootstrap import BootstrapConfig
from .config import RuntimeConfig
from .errors import (
    AgentRuntimeError,
    APIError,
    AuthenticationError,
    ConfigurationError,
    ConflictError,
    ConnectionError,
    InternalServerError,
    NotFoundError,
    NotSupportedError,
    PermissionDeniedError,
    QuotaExceededError,
    RateLimitError,
    RequestTimeoutError,
    SandboxReleaseError,
    TransportError,
    UpstreamSDKError,
    ValidationError,
)
from .models import (
    CredentialProvider,
    GatewayModel,
    OAuth2TokenResult,
    OtelClusterModel,
    TargetModel,
    WorkloadAccessToken,
    WorkloadIdentity,
)
from .pagination import Page
from .runtime import AgentRuntime

__version__ = "0.1.0"

__all__ = [
    "APIError",
    "AgentRuntime",
    "AgentRuntimeError",
    "AuthenticationError",
    "BootstrapConfig",
    "ConfigurationError",
    "ConflictError",
    "ConnectionError",
    "CredentialProvider",
    "GatewayModel",
    "InternalServerError",
    "NotFoundError",
    "NotSupportedError",
    "OAuth2TokenResult",
    "OtelClusterModel",
    "Page",
    "PermissionDeniedError",
    "QuotaExceededError",
    "RateLimitError",
    "RequestTimeoutError",
    "RuntimeConfig",
    "SandboxReleaseError",
    "TargetModel",
    "TransportError",
    "UpstreamSDKError",
    "ValidationError",
    "WorkloadAccessToken",
    "WorkloadIdentity",
    "__version__",
]
