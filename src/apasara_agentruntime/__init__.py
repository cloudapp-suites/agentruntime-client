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
    ``mem0.MemoryClient``, scoped helpers enforce ``user_id`` + ``agent_id``
    and the platform-injected defaults.
``mcp`` / ``skills`` / ``state``
    Platform-injected MCP config and tool sessions, skill manifest with safe
    reads and sandbox execution, and long-running checkpoints / scale-in probe.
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
from .services.mcp import McpServer, McpTool, McpToolResult
from .services.memory import MemoryConfig, MemoryDefaults
from .services.skills import Skill
from .services.state import Checkpoint, CheckpointRecord, ScaleInReady

__version__ = "0.1.0"

__all__ = [
    "APIError",
    "AgentRuntime",
    "AgentRuntimeError",
    "AuthenticationError",
    "BootstrapConfig",
    "Checkpoint",
    "CheckpointRecord",
    "ConfigurationError",
    "ConflictError",
    "ConnectionError",
    "CredentialProvider",
    "GatewayModel",
    "InternalServerError",
    "McpServer",
    "McpTool",
    "McpToolResult",
    "MemoryConfig",
    "MemoryDefaults",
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
    "ScaleInReady",
    "Skill",
    "TargetModel",
    "TransportError",
    "UpstreamSDKError",
    "ValidationError",
    "WorkloadAccessToken",
    "WorkloadIdentity",
    "__version__",
]
