# -*- coding: utf-8 -*-
"""AgentRuntime SDK 快速上手示例。

用法：

    export AGENTRUNTIME_URL=https://agentruntime.com
    export AGENTRUNTIME_API_KEY=sk-xxxxxx
    python examples/quickstart.py [sandbox|browser|code|otel|identity|gateway|memory|mcp|skills|state ...]

不带参数时依次演示全部模块；每个模块独立 try/except，平台未开通某能力时不会中断整体演示。
凭证只从环境变量读取，不写入代码与日志。
"""
from __future__ import annotations

import os
import sys

from apasara_agentruntime import AgentRuntime, AgentRuntimeError


def demo_sandbox(runtime: AgentRuntime) -> None:
    sandbox = runtime.sandbox.create(template="base", timeout=300)
    print("sandbox:", sandbox.sandbox_id)
    print(sandbox.commands.run("python -V"))
    sandbox.kill()


def demo_browser(runtime: AgentRuntime) -> None:
    browser = runtime.browser.create(template="browser", timeout=900)
    try:
        browser.browser_navigate("https://example.com")
        print("snapshot:", browser.browser_snapshot())
    finally:
        browser.close()


def demo_code(runtime: AgentRuntime) -> None:
    code = runtime.codeinter.create(template="python")
    try:
        print(code.run_ipython_cell("print(1 + 1)"))
        print(code.run_shell_command("ls -la"))
    finally:
        code.close()


def demo_otel(runtime: AgentRuntime) -> None:
    cluster_id = os.environ.get("AGENTRUNTIME_OTEL_CLUSTER", "cluster-1")
    cluster = runtime.otel.get(cluster_id=cluster_id, service_name="quickstart")
    print("otlp endpoint:", cluster.signal_endpoint("traces"))
    print("env:", {key: value for key, value in cluster.env().items() if "HEADERS" not in key})


def demo_identity(runtime: AgentRuntime) -> None:
    identity = runtime.identity.create_workload_identity(
        "quickstart-agent",
        allowed_return_urls=["https://app.example.com/cb"],
    )
    print("workload identity:", identity.name)

    user_token = os.environ.get("AGENTRUNTIME_USER_TOKEN")
    user_id = os.environ.get("AGENTRUNTIME_USER_ID")
    if not (user_token or user_id):
        print("跳过令牌交换：需要 AGENTRUNTIME_USER_TOKEN 或 AGENTRUNTIME_USER_ID")
        return

    token = runtime.identity.get_workload_access_token(
        "quickstart-agent", user_token=user_token, user_id=None if user_token else user_id
    )
    print("workload token expires at:", token.expires_at)


def demo_gateway(runtime: AgentRuntime) -> None:
    gateway = runtime.gateway.create(
        "quickstart-gateway",
        auth=runtime.gateway.auth.api_key(os.environ.get("AGENTRUNTIME_GATEWAY_PROVIDER", "default")),
    )
    print("gateway:", gateway.id, gateway.url, gateway.status)
    for target in gateway.targets.list():
        print("target:", target.id, target.name, target.kind)


def demo_memory(runtime: AgentRuntime) -> None:
    memory = runtime.memory
    user_id = os.environ.get("AGENTRUNTIME_MEMORY_USER", "u_1001")
    agent_id = os.environ.get("AGENTRUNTIME_MEMORY_AGENT", "quickstart-agent")
    try:
        memory.add("我偏好深色模式", user_id=user_id, agent_id=agent_id)
        print("search:", memory.search("界面偏好", user_id=user_id, agent_id=agent_id))
        print("all:", memory.list(user_id=user_id, agent_id=agent_id))
        print("native client:", type(memory.getClient()).__name__)
    except Exception as exc:  # 作用域封装已按 failOpen 降级，这里兜住配置类错误
        print(f"{type(exc).__name__}: {exc}")


def demo_mcp(runtime: AgentRuntime) -> None:
    servers = runtime.mcp.servers()
    print("servers:", sorted(servers))
    for tool in runtime.mcp.tools():
        print("tool:", tool.alias, tool.description)
    if not servers:
        return
    name = sorted(servers)[0]
    with runtime.mcp.session(name) as session:
        print("tools:", [tool.alias for tool in session.list_tools()])


def demo_skills(runtime: AgentRuntime) -> None:
    catalog = runtime.skills.catalog()
    print("catalog:", [(skill.name, skill.version) for skill in catalog])
    if catalog:
        print(runtime.skills.read(catalog[0].name)[:200])


def demo_state(runtime: AgentRuntime) -> None:
    checkpoint = runtime.state.checkpoint(
        user_id="u_1001", session_id="s-quickstart", run_id="run-quickstart"
    )
    record = checkpoint.commit(seq=1, state={"step": 1})
    print("checkpoint:", checkpoint.path, "seq:", record.checkpoint_seq)
    probe = runtime.state.scale_in_ready(active_runs=lambda: 0)
    print("scale-in ready:", probe.handle())


DEMOS = {
    "sandbox": demo_sandbox,
    "browser": demo_browser,
    "code": demo_code,
    "otel": demo_otel,
    "identity": demo_identity,
    "gateway": demo_gateway,
    "memory": demo_memory,
    "mcp": demo_mcp,
    "skills": demo_skills,
    "state": demo_state,
}


def main(argv: list[str]) -> int:
    url = os.environ.get("AGENTRUNTIME_URL")
    api_key = os.environ.get("AGENTRUNTIME_API_KEY")
    if not url or not api_key:
        print("请先设置 AGENTRUNTIME_URL 与 AGENTRUNTIME_API_KEY")
        return 2

    selected = argv or list(DEMOS)
    unknown = [name for name in selected if name not in DEMOS]
    if unknown:
        print(f"未知模块：{unknown}；可选：{list(DEMOS)}")
        return 2

    with AgentRuntime(url=url, api_key=api_key) as runtime:
        for name in selected:
            print(f"\n=== {name} ===")
            try:
                DEMOS[name](runtime)
            except AgentRuntimeError as exc:
                print(f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
