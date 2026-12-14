# -*- coding: utf-8 -*-
"""Browser service: native AgentScope ``BrowserSandbox`` objects."""
from __future__ import annotations

from .agentscope_base import AgentScopeSandboxService


class BrowserService(AgentScopeSandboxService):
    """Create cloud browsers driven by the AgentScope browser tool set.

    The handle exposes every upstream method unchanged: ``browser_navigate``,
    ``browser_snapshot``, ``browser_click``, ``browser_type``,
    ``browser_take_screenshot``, tab handling, diagnostics, plus the generic
    ``run_ipython_cell`` / ``run_shell_command`` / ``call_tool`` escape hatches.
    """

    module_name = "browser"
    sandbox_class_name = "BrowserSandbox"
    default_template = "browser"
    default_timeout = 900


__all__ = ["BrowserService"]
