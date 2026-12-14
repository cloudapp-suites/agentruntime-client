# -*- coding: utf-8 -*-
"""Service objects exposed as namespaces on :class:`AgentRuntime`."""
from .agentscope_base import AgentScopeSandboxService
from .browser import BrowserService
from .code_interpreter import CodeInterpreterService
from .gateway import GatewayService
from .identity import IdentityService
from .otel import OtelService
from .sandbox import SandboxService

__all__ = [
    "AgentScopeSandboxService",
    "BrowserService",
    "CodeInterpreterService",
    "GatewayService",
    "IdentityService",
    "OtelService",
    "SandboxService",
]
