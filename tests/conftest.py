# -*- coding: utf-8 -*-
"""Shared fixtures: an in-process platform plus fake upstream SDKs."""
from __future__ import annotations

import json
import types
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

from apasara_agentruntime import AgentRuntime
from apasara_agentruntime.config import RuntimeConfig
from apasara_agentruntime.transport import Transport

BASE_URL = "https://agentruntime.test"
API_KEY = "sk-test-key"

BOOTSTRAP_PAYLOAD: Dict[str, Any] = {
    "sandbox": {
        "mode": "e2b",
        "domain": "agentruntime.test",
        "api_url": "https://agentruntime.test/_e2b/api",
        "sandbox_url": "https://agentruntime.test/_e2b/sandbox",
    },
    "browser": {
        "mode": "agentscope",
        "manager_url": "https://agentruntime.test/_agentscope",
        "templates": {"browser": "browser", "chromium-headless": "browser"},
    },
    "codeinter": {
        "mode": "agentscope",
        "manager_url": "https://agentruntime.test/_agentscope",
        "templates": {"python": "base", "python-3.12": "base"},
    },
    "otel": {"base_url": "https://agentruntime.test/v1/otel"},
    "identity": {"base_url": "https://agentruntime.test/v1/identity"},
    "gateway": {"base_url": "https://agentruntime.test/v1/gateways"},
    "memory": {"mode": "mem0", "host": "https://agentruntime.test/_mem0"},
}


def json_response(payload: Any, status_code: int = 200, headers: Optional[Dict[str, str]] = None) -> httpx.Response:
    return httpx.Response(
        status_code,
        content=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
    )


class Platform:
    """A scripted in-process platform.

    ``routes`` maps ``(METHOD, path)`` to a payload, a callable taking the
    request, or an :class:`httpx.Response`. Every request is recorded.
    """

    def __init__(
        self,
        routes: Optional[Dict[tuple, Any]] = None,
        *,
        bootstrap: Optional[Dict[str, Any]] = None,
        bootstrap_calls: Optional[List[httpx.Request]] = None,
    ) -> None:
        self.routes: Dict[tuple, Any] = dict(routes or {})
        self.bootstrap_payload = (
            bootstrap if bootstrap is not None else dict(BOOTSTRAP_PAYLOAD)
        )
        self.bootstrap_calls: List[httpx.Request] = bootstrap_calls if bootstrap_calls is not None else []
        self.calls: List[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path == "/v1/sdk/config":
            self.bootstrap_calls.append(request)
            return json_response(self.bootstrap_payload)
        route = self.routes.get((request.method, path))
        if route is None:
            for (method, pattern), value in self.routes.items():
                if method == request.method and pattern.endswith("*") and path.startswith(pattern[:-1]):
                    route = value
                    break
        if route is None:
            return json_response({"message": f"no route for {request.method} {path}"}, 404)
        if callable(route):
            route = route(request)
        if isinstance(route, httpx.Response):
            return route
        status = 201 if request.method == "POST" else 200
        return json_response(route, status)

    def bodies(self) -> List[Any]:
        """JSON bodies of every recorded request."""
        result = []
        for request in self.calls:
            if not request.content:
                result.append(None)
                continue
            result.append(json.loads(request.content.decode("utf-8")))
        return result

    def body_for(self, path: str) -> Any:
        """The JSON body of the last request to ``path``."""
        for request, body in zip(reversed(self.calls), reversed(self.bodies())):
            if request.url.path == path:
                return body
        raise AssertionError(f"no request recorded for {path}")


@pytest.fixture
def make_runtime() -> Callable[..., AgentRuntime]:
    """Build an :class:`AgentRuntime` wired to a scripted platform."""

    def factory(
        platform: Optional[Platform] = None,
        *,
        sleeper: Optional[Callable[[float], None]] = None,
        **config_kwargs: Any,
    ) -> AgentRuntime:
        plat = platform or Platform()
        delays: List[float] = []

        def record_sleep(seconds: float) -> None:
            delays.append(seconds)
            if sleeper is not None:
                sleeper(seconds)

        config_kwargs.setdefault("url", BASE_URL)
        config_kwargs.setdefault("api_key", API_KEY)
        config_kwargs.setdefault("env", {})
        config = RuntimeConfig.resolve(**config_kwargs)
        transport = Transport(
            config,
            client=httpx.Client(transport=httpx.MockTransport(plat.handler)),
            sleeper=record_sleep,
        )
        transport.recorded_delays = delays  # type: ignore[attr-defined]
        runtime = AgentRuntime(transport=transport, **config_kwargs)
        runtime.platform = plat  # type: ignore[attr-defined]
        runtime.delays = delays  # type: ignore[attr-defined]
        return runtime

    return factory


# ── fake E2B ────────────────────────────────────────────────────────


class FakeE2BSandbox:
    """Stand-in for ``e2b.Sandbox`` recording class-level calls."""

    created: List[Dict[str, Any]] = []
    connected: List[Dict[str, Any]] = []
    killed: List[str] = []
    infos: List[str] = []
    timeouts: List[Dict[str, Any]] = []

    def __init__(self, sandbox_id: str = "sbx_fake") -> None:
        self.sandbox_id = sandbox_id
        self.commands = types.SimpleNamespace(run=lambda cmd, **kw: {"stdout": cmd})
        self.files = types.SimpleNamespace(write=lambda *a, **k: None)

    @classmethod
    def create(cls, template: Optional[str] = None, **kwargs: Any) -> "FakeE2BSandbox":
        cls.created.append({"template": template, **kwargs})
        return cls()

    @classmethod
    def connect(cls, sandbox_id: str, **kwargs: Any) -> "FakeE2BSandbox":
        cls.connected.append({"sandbox_id": sandbox_id, **kwargs})
        return cls(sandbox_id)

    @classmethod
    def kill(cls, sandbox_id: str) -> None:
        cls.killed.append(sandbox_id)

    @classmethod
    def get_info(cls, sandbox_id: str) -> Dict[str, Any]:
        cls.infos.append(sandbox_id)
        return {"sandbox_id": sandbox_id, "state": "running"}

    @classmethod
    def set_timeout(cls, sandbox_id: str, timeout: int) -> None:
        cls.timeouts.append({"sandbox_id": sandbox_id, "timeout": timeout})

    @classmethod
    def list(cls, **kwargs: Any) -> Dict[str, Any]:
        return {"items": [], **kwargs}


class FakeE2BAsyncSandbox(FakeE2BSandbox):
    """Stand-in for ``e2b.AsyncSandbox``."""

    created_async: List[Dict[str, Any]] = []
    connected_async: List[Dict[str, Any]] = []
    killed_async: List[str] = []

    @classmethod
    async def create(cls, template: Optional[str] = None, **kwargs: Any) -> "FakeE2BAsyncSandbox":
        cls.created_async.append({"template": template, **kwargs})
        return cls()

    @classmethod
    async def connect(cls, sandbox_id: str, **kwargs: Any) -> "FakeE2BAsyncSandbox":
        cls.connected_async.append({"sandbox_id": sandbox_id, **kwargs})
        return cls(sandbox_id)

    @classmethod
    async def kill(cls, sandbox_id: str) -> None:
        cls.killed_async.append(sandbox_id)


class FakeE2BClient:
    """Stand-in for the ``e2b.E2B`` bound client."""

    instances: List[Dict[str, Any]] = []

    def __init__(self, **params: Any) -> None:
        FakeE2BClient.instances.append(params)
        self.params = params
        self.Sandbox = FakeE2BSandbox
        self.AsyncSandbox = FakeE2BAsyncSandbox


@pytest.fixture
def fake_e2b(monkeypatch: pytest.MonkeyPatch) -> FakeE2BClient:
    """Patch the lazy ``e2b`` import with an in-process fake."""
    from apasara_agentruntime.upstream import e2b as e2b_adapter

    FakeE2BSandbox.created.clear()
    FakeE2BSandbox.connected.clear()
    FakeE2BSandbox.killed.clear()
    FakeE2BSandbox.infos.clear()
    FakeE2BSandbox.timeouts.clear()
    FakeE2BAsyncSandbox.created_async.clear()
    FakeE2BAsyncSandbox.connected_async.clear()
    FakeE2BAsyncSandbox.killed_async.clear()
    FakeE2BClient.instances.clear()

    module = types.ModuleType("e2b")
    module.E2B = FakeE2BClient
    module.Sandbox = FakeE2BSandbox
    monkeypatch.setattr(e2b_adapter, "load_e2b_module", lambda: module)
    return FakeE2BClient


# ── fake AgentScope ─────────────────────────────────────────────────


class FakeSandboxManager:
    """Stand-in for ``agentscope_runtime.sandbox.manager.SandboxManager``."""

    def __init__(
        self,
        config: Any = None,
        base_url: Optional[str] = None,
        bearer_token: Optional[str] = None,
        default_type: Any = "base",
    ) -> None:
        self.base_url = base_url
        self.bearer_token = bearer_token
        self.create_calls: List[Dict[str, Any]] = []
        self.release_calls: List[str] = []
        self.info_calls: List[str] = []
        self.tool_calls: List[Dict[str, Any]] = []
        #: Value returned by ``create_from_pool``; tests flip this.
        self.create_result: Any = "sbx-as-1"
        self.release_result: Any = True
        self.info_result: Any = {"container_name": "sbx-as-1", "state": "RUNNING"}
        FakeSandboxManager.instances.append(self)

    instances: List["FakeSandboxManager"] = []

    def create_from_pool(self, sandbox_type: Any = None, meta: Optional[Dict] = None) -> Any:
        self.create_calls.append({"sandbox_type": sandbox_type, "meta": meta})
        return self.create_result

    def release(self, identity: str) -> Any:
        self.release_calls.append(identity)
        return self.release_result

    def get_info(self, identity: str) -> Any:
        self.info_calls.append(identity)
        return self.info_result

    def get_status(self, identity: str) -> Any:
        return "RUNNING"

    def list_tools(self, identity: str, tool_type: Any = None, **kwargs: Any) -> Any:
        self.tool_calls.append({"identity": identity, "tool_type": tool_type})
        return {"browser": {"browser_navigate": {"name": "browser_navigate"}}}

    def call_tool(self, identity: str, tool_name: Any = None, arguments: Any = None) -> Any:
        self.tool_calls.append(
            {"identity": identity, "tool_name": tool_name, "arguments": arguments}
        )
        return {"content": [{"type": "text", "text": "ok"}], "isError": False}


class FakeAgentScopeSandbox:
    """Stand-in for ``agentscope_runtime.sandbox.Sandbox`` remote mode."""

    def __init__(
        self,
        sandbox_id: Optional[str] = None,
        base_url: Optional[str] = None,
        bearer_token: Optional[str] = None,
        sandbox_type: Any = "base",
        workspace_dir: Optional[str] = None,
    ) -> None:
        if base_url and workspace_dir:
            raise RuntimeError("workspace_dir is only supported in embedded mode")
        self._sandbox_id = sandbox_id
        self.base_url = base_url
        self.bearer_token = bearer_token
        self.sandbox_type = sandbox_type
        self.fs: Any = None
        self.started = 0
        self.manager_api = (
            FakeSandboxManager.instances[-1]
            if FakeSandboxManager.instances
            else FakeSandboxManager()
        )

    @property
    def sandbox_id(self) -> Optional[str]:
        return self._sandbox_id

    def start(self) -> "FakeAgentScopeSandbox":
        return self.__enter__()

    def __enter__(self) -> "FakeAgentScopeSandbox":
        if self._sandbox_id is None:
            self._sandbox_id = self.manager_api.create_from_pool(
                sandbox_type=self.sandbox_type, meta={"session_ctx_id": "auto"}
            )
        self.started += 1
        self.fs = types.SimpleNamespace(owner=self)
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        # Native behaviour: swallow release failures.
        try:
            self.manager_api.release(self.sandbox_id)
        except Exception:
            pass

    def get_info(self) -> Dict[str, Any]:
        return self.manager_api.get_info(self.sandbox_id)

    def list_tools(self, tool_type: Any = None) -> Any:
        return self.manager_api.list_tools(self.sandbox_id, tool_type=tool_type)

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        return self.manager_api.call_tool(self.sandbox_id, name, arguments or {})


class FakeBrowserSandbox(FakeAgentScopeSandbox):
    """Stand-in for ``BrowserSandbox``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("sandbox_type", "browser")
        super().__init__(*args, **kwargs)

    def browser_navigate(self, url: str) -> Any:
        return self.call_tool("browser_navigate", {"url": url})

    def browser_snapshot(self) -> Any:
        return self.call_tool("browser_snapshot", {})

    def run_ipython_cell(self, code: str) -> Any:
        return self.call_tool("run_ipython_cell", {"code": code})


class FakeBaseSandbox(FakeAgentScopeSandbox):
    """Stand-in for ``BaseSandbox``."""

    def run_ipython_cell(self, code: str) -> Any:
        return self.call_tool("run_ipython_cell", {"code": code})

    def run_shell_command(self, command: str) -> Any:
        return self.call_tool("run_shell_command", {"command": command})


@pytest.fixture
def fake_agentscope(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Patch the lazy AgentScope imports with in-process fakes."""
    from apasara_agentruntime.upstream import agentscope as as_adapter

    FakeSandboxManager.instances.clear()
    classes = {
        "BrowserSandbox": FakeBrowserSandbox,
        "BaseSandbox": FakeBaseSandbox,
    }
    monkeypatch.setattr(as_adapter, "load_manager_class", lambda: FakeSandboxManager)
    monkeypatch.setattr(as_adapter, "load_sandbox_class", lambda name: classes[name])
    as_adapter._MANAGED_CACHE.clear()
    return {"manager": FakeSandboxManager, "classes": classes}


# ── fake mem0 ───────────────────────────────────────────────────────


class FakeMem0Client:
    """Stand-in for ``mem0.MemoryClient``, mirroring its client injection."""

    instances: List[Dict[str, Any]] = []
    #: Set to simulate a failing constructor-time ``GET /v1/ping/``.
    ping_error: Optional[BaseException] = None

    def __init__(
        self,
        api_key: Optional[str] = None,
        host: Optional[str] = None,
        client: Optional[httpx.Client] = None,
    ) -> None:
        FakeMem0Client.instances.append(
            {"api_key": api_key, "host": host, "client": client}
        )
        self.api_key = api_key
        self.host = host
        self.client = client
        if client is not None:
            client.base_url = httpx.URL(host)
            client.headers["Authorization"] = f"Token {api_key}"
        if FakeMem0Client.ping_error is not None:
            raise FakeMem0Client.ping_error


@pytest.fixture
def fake_mem0(monkeypatch: pytest.MonkeyPatch) -> FakeMem0Client:
    """Patch the lazy ``mem0`` import with an in-process fake."""
    from apasara_agentruntime.upstream import mem0 as mem0_adapter

    FakeMem0Client.instances.clear()
    FakeMem0Client.ping_error = None

    module = types.ModuleType("mem0")
    module.MemoryClient = FakeMem0Client
    monkeypatch.setattr(mem0_adapter, "load_mem0_module", lambda: module)
    return FakeMem0Client


def future(minutes: int = 30) -> str:
    """ISO timestamp ``minutes`` in the future."""
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def past(minutes: int = 5) -> str:
    """ISO timestamp ``minutes`` in the past."""
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
