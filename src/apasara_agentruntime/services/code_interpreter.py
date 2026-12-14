# -*- coding: utf-8 -*-
"""Code interpreter service: native AgentScope ``BaseSandbox`` objects."""
from __future__ import annotations

from .agentscope_base import AgentScopeSandboxService


class CodeInterpreterService(AgentScopeSandboxService):
    """Create code sandboxes exposing the AgentScope execution tools.

    The handle provides ``run_ipython_cell`` and ``run_shell_command`` exactly as
    AgentScope defines them, returning the upstream ``CallToolResult`` shape. The
    E2B ``run_code`` rich-result model is deliberately not mixed in.
    """

    module_name = "codeinter"
    sandbox_class_name = "BaseSandbox"
    default_template = "python"
    default_timeout = 600


__all__ = ["CodeInterpreterService"]
