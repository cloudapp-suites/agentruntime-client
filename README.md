# apasara-agentruntime

面向 Agent Runtime 平台的统一 Python SDK：一个客户端，十个能力命名空间。

- `sandbox`：直接透传官方 `e2b` SDK，返回原生 `e2b.Sandbox`
- `browser` / `codeinter`：直接复用官方 `agentscope-runtime` 沙箱类，返回原生 `BrowserSandbox` / `BaseSandbox` 子类
- `otel`：封装 OpenTelemetry，导出平台下发的 OTLP 端点与凭证
- `identity` / `gateway`：命名参考 Amazon Bedrock AgentCore，报文为平台原生
- `memory`：mem0 透传 + 平台配置/作用域/降级封装，`getClient()` 返回原生 `mem0.MemoryClient`
- `mcp`：读取平台注入的 `MCP_CONFIG_PATH`，提供带稳定别名的 MCP 会话
- `skills`：读取 `SKILL_CONFIG_PATH`，安全读取技能正文并在沙箱执行脚本
- `state`：挂载盘上的 checkpoint 原子读写与缩容探针助手

SDK 不自造数据面协议：E2B、AgentScope、mem0 与 MCP 都由各自官方客户端直连平台端点，本包只负责端点发现、配置热更新、凭证注入与错误收敛。

## 安装

```bash
pip install apasara-agentruntime                 # 含 e2b、agentscope-runtime
pip install 'apasara-agentruntime[otel]'          # OpenTelemetry 导出
pip install 'apasara-agentruntime[mcp]'           # gateway.session 与 runtime.mcp（mcp 1.x）
pip install 'apasara-agentruntime[memory]'        # mem0 记忆
pip install 'apasara-agentruntime[all]'
```

要求 Python >= 3.11。

## 快速开始

```python
from apasara_agentruntime import AgentRuntime

runtime = AgentRuntime(url="https://agentruntime.com", api_key="sk-xxxxxx")
```

### 1. 沙箱（E2B 原生）

```python
sandbox = runtime.sandbox.create(template="base", timeout=300)
result = sandbox.commands.run("python -V")
sandbox.files.write("/tmp/a.txt", "hello")
sandbox.kill()

# 已有沙箱
sandbox = runtime.sandbox.connect("sbx_123")
runtime.sandbox.set_timeout("sbx_123", 600)
runtime.sandbox.get_info("sbx_123")
```

`runtime.sandbox.native_client` 是绑定好平台端点的 `e2b.E2B` 客户端，可作为逃生舱使用；异步场景用 `acreate` / `aconnect` / `akill`。

### 2. Browser Use（AgentScope 原生）

```python
browser = runtime.browser.create(template="browser", timeout=900)
browser.browser_navigate("https://example.com")
snapshot = browser.browser_snapshot()
browser.close()          # 释放未被平台确认时会抛 SandboxReleaseError
```

### 3. Code Interpreter（AgentScope 原生）

```python
code = runtime.codeinter.create(template="python")
code.run_ipython_cell("print(1 + 1)")
code.run_shell_command("ls -la")
code.close()
```

`runtime.code_interpreter` 是 `runtime.codeinter` 的别名。`create()` 支持 `timeout`、`metadata`、`session_ctx_id`；`verify_timeout=True` 时会向平台核对 TTL，未生效则抛 `NotSupportedError`。

### 4. 可观测（OpenTelemetry）

```python
cluster = runtime.otel.get(cluster_id="cluster-1", service_name="my-agent")

# 方式一：标准 OTel 变量，交给子进程或官方 SDK
env = cluster.env()

# 方式二：进程内安装（全局 TracerProvider 只能装一次）
with cluster.install(service_name="my-agent") as tracing:
    tracer = tracing.tracer(__name__)
    with tracer.start_as_current_span("step"):
        ...

# 方式三：只构建作用域内 Provider，不动全局
provider = cluster.tracer_provider(sample_rate=0.1)
```

`cluster.exporter()` 返回的导出器会在平台凭证轮换后自动重建底层 OTLP exporter。`cluster.env()` 会输出平台配置的 `OTEL_TRACES_SAMPLER` / `OTEL_TRACES_SAMPLER_ARG` 与 `OTEL_RESOURCE_ATTRIBUTES`；Harness 只拿到环境变量时用 `runtime.otel.from_env()` 构建同样的句柄：

```python
cluster = runtime.otel.from_env(service_name="my-harness")
with cluster.span("harness.step", step_id="s1", iteration=2) as span:
    ...
```

### 5. Identity

```python
identity = runtime.identity.create_workload_identity(
    "my-agent", allowed_return_urls=["https://app.example.com/cb"]
)
runtime.identity.create_api_key_credential_provider("serp", api_key="sk-outbound")

token = runtime.identity.get_workload_access_token("my-agent", user_token="<jwt>")
api_key = runtime.identity.get_resource_api_key(token, "serp")

oauth = runtime.identity.get_resource_oauth2_token(token, "github", ["repo"])
if oauth.needs_user_authorization:
    print("请用户访问：", oauth.authorization_url)
```

`user_token` 与 `user_id` 必须二选一；令牌对象是 `str` 子类，`repr` 不含明文。

Harness 工作负载可直接读取平台注入的身份令牌（每次调用重读，支持轮换）：

```python
runtime.identity.identity_token()          # AGENT_IDENTITY_TOKEN > AGENT_IDENTITY_TOKEN_PATH，缺失返回 None
runtime.identity.require_identity_token()  # 缺失抛 AuthenticationError
```

### 6. Gateway

```python
gateway = runtime.gateway.create(
    "order-tools",
    auth=runtime.gateway.auth.custom_jwt("https://idp.example.com/.well-known/openid-configuration"),
)
gateway.targets.create(
    "orders",
    "openapi",
    {"openapi": "3.0.0", "info": {"title": "orders", "version": "1.0"}},
    auth=runtime.gateway.target_auth.api_key("serp"),
)
gateway.targets.synchronize()

with runtime.gateway.session(gateway.id, bearer_token="<jwt>") as session:
    tools = session.list_tools()
    session.call_tool("list_orders", {"limit": 10})
```

入站鉴权必须显式给出：开放网关写 `auth=runtime.gateway.auth.none()`，省略会直接报错，不会静默创建公网端点。`gateway.session(..., url=...)` 显式传 URL 时不会隐式继承控制面 API Key，需自带 `bearer_token` 或 `Authorization` 头，且 URL 必须为 HTTPS（`allow_insecure=True` 例外）。未显式传 URL 时，解析出的 Gateway 只有在入口同源或列入 `trusted_origins` / `AGENTRUNTIME_TRUSTED_ORIGINS` 时才继承控制面 Key，跨域请自带凭证。

### 7. 记忆（mem0 + 平台配置与作用域）

```python
# 主入口：作用域化读写，强制 user_id + agent_id
memory = runtime.memory
memory.add("我偏好深色模式", user_id="u_1001", agent_id="my-agent")
hits = memory.search("界面偏好", user_id="u_1001", agent_id="my-agent")
memory.get(hits[0]["id"], user_id="u_1001", agent_id="my-agent")
memory.list(user_id="u_1001", agent_id="my-agent")
memory.delete(hits[0]["id"], user_id="u_1001", agent_id="my-agent")

# autoSearch / autoAdd 开关与字符预算
memories = memory.recall("界面偏好", user_id="u_1001", agent_id="my-agent", max_chars=2000)
memory.remember(["偏好深色模式"], user_id="u_1001", agent_id="my-agent", run_id="run-1")

# 逃生舱：原生 mem0.MemoryClient（不经过作用域与 failOpen 封装）
raw = memory.getClient(namespace="acme-prod")
```

配置来源优先级：`MEM0_CONFIG_PATH` 注入文件 > bootstrap `memory` 段。注入文件结构：

```json
{
  "version": 1,
  "mode": "platform",
  "endpoint": "https://mem0.platform.example.com",
  "apiKeyFile": "/var/run/agentruntime/credentials/mem0-key",
  "namespace": "acme-prod",
  "defaults": {
    "topK": 5, "minScore": 0.3, "timeoutMs": 3000,
    "failOpen": true, "autoSearch": true, "autoAdd": true
  }
}
```

- **namespace**：调用参数 `namespace=` > 构造参数 `AgentRuntime(memory_namespace=...)` > 注入文件 `namespace`；底层统一以 `X-Mem0-Namespace` 头发送。它属于可信应用代码参数，不能来自模型输入，也不能替代服务端租户鉴权。
- **作用域**：读写缺 `user_id` / `agent_id` 直接抛 `ValidationError`；`get` / `delete` 先校验归属再操作，并按请求经 `httpx.Auth` 附带 `X-Mem0-User-Id` / `X-Mem0-Agent-Id`（不改共享客户端默认头，原生客户端并发调用不会串身份）；`run_id` / `session_id` 只写入 `metadata`。`topK` 同时是 `search` / `list` 的硬上限。
- **降级**：`failOpen` 只作用于 `search` / `add`（含 `recall` / `remember`），且只吞可用性错误（连接 / 超时 / 探活 408·429·5xx / mem0 `NetworkError`、`RateLimitError`、`MemoryError` 精确类 / `apiKeyFile` 缺失）：`true` 时搜索返回 `[]`、写入丢弃并告警，`false` 时抛出；`mem0` 的 `AuthenticationError`、`ValidationError`、配额错误、安装错误以及 `get` / `list` / `delete` 无论取值都抛出。构建客户端前 SDK 会先探活 `/v1/ping/` 以保留 HTTP 状态分类。`delete` 的归属校验与删除共用同一配置快照与客户端；被替换的客户端在下一个 scoped 调用开始时关闭。
- **幂等**：写入自动带 `metadata.idem_key`（`user_id + agent_id + 事实文本` 的 sha256 前缀）；日志只记 `op` / `duration_ms` / `count` / `ok`，不记正文与密钥。
- 配置按 mtime 热更新；文件损坏时保留上一份可用配置并记录 `runtime.memory.last_reload_error`。
- 未安装 `mem0ai` 抛带安装提示的 `NotSupportedError`；首次导入 mem0 前 SDK 会把 `MEM0_TELEMETRY` 设为 `false`（用户已显式设置则保留）。

### 8. MCP（平台注入的 MCP 配置）

```python
for tool in runtime.mcp.tools():          # 聚合目录，别名固定为 <server>__<tool>
    print(tool.alias, tool.description)

with runtime.mcp.session("crm", context={"routing_session_id": sid}) as session:
    tools = session.list_tools()
    result = session.call_tool("list_orders", {"limit": 10})   # McpToolResult(content, is_error, call_id)

result = runtime.mcp.call_tool("crm__list_orders", {"limit": 10})
```

`MCP_CONFIG_PATH` 指向平台写入的 `mcpServers` JSON（`streamable_http` / `sse` / `stdio`，字段见 harness 接入规范 §2）：

- 每次调用重读 `headersFromContext`（如 `x-agentrun-session-id`）、身份令牌 `Authorization: Bearer` 与 `traceparent`，以快照方式经 `httpx.Auth` 绑定到该次 RPC，不写进客户端默认头；令牌缺失抛 `AuthenticationError`，不发请求。只向 HTTPS 且在可信来源范围内的端点发送令牌：入口同源或 `AgentRuntime(trusted_origins=[...])` / `AGENTRUNTIME_TRUSTED_ORIGINS`（逗号分隔）列出的来源；`http` 还需 `allow_insecure=True`。
- 超时覆盖整段操作（握手 / 列表 60s、调用 120s，`timeout_ms` 可收紧），超时抛 `RequestTimeoutError`；HTTP 客户端同时关闭 `follow_redirects` 与 `max_redirects=0`，避免 MCP 传输自行重放工具调用。
- `headers` 里的 `Authorization` 会被忽略；`tools.allow` / `tools.deny` 同时约束目录与调用。
- `stdio` 仅启用白名单命令：`AgentRuntime(mcp_stdio_allowlist=[...])` 或 `AGENTRUNTIME_MCP_STDIO_ALLOWLIST`（`os.pathsep` 分隔）；默认拒绝。
- 连接只重试 1 次；`call_tool` 不自动重试；工具返回 `isError=true` 时以 `result.is_error=True` 返回而不是抛异常。
- `call_id` 可调用方传入（`call_tool(..., call_id=...)` 或 `session.call_tool(..., call_id=...)`），成功 / 失败 / 超时 / 本地拒绝复用同一个 ID，失败时挂在异常对象的 `call_id` 上。
- 配置 mtime 变化即增删 server 并使已打开会话在下次调用时报错；`managedBy != "platform"` 的同名条目不能覆盖已有 server；结构错误（未知传输、缺 url/command、非法 timeoutMs/enabled）整份拒绝并保留上一份可用配置。

### 9. Skills（平台注入的技能清单）

```python
for skill in runtime.skills.catalog():          # 按 name 排序，含 name / description / version
    print(skill.name, skill.description)

guide = runtime.skills.read("report-summary", "references/guide.md")
runtime.skills.run_script("report-summary", "python scripts/build.py", sandbox=code, timeout=30)
```

- 清单来自 `SKILL_CONFIG_PATH`（格式见 harness 接入规范 §4）；条目路径与最终 `SKILL.md` 都会校验并落在允许根目录与技能目录内（`skill_roots` 或 `AGENTRUNTIME_SKILL_ROOTS`，缺省为清单所在目录）；实际读取从根目录逐级 `O_NOFOLLOW` 打开，任何符号链接、`..` 或绝对路径都会被拒绝；配置损坏或缺字段时保留上一份可用清单并记录 `last_reload_error`。
- 加载时为 `SKILL.md` 记录 sha256 摘要：快照读取或 `run_script` 前若文件被原地改写会抛 `ConfigurationError`，不会静默混用新旧版本。
- 运行开始时用 `snapshot = runtime.skills.snapshot()` 绑定不可变有效集，`snapshot.catalog()` / `read()` / `run_script()` 共用同一份发布目录，热更新只影响新快照。
- 被禁用或不在有效集里的技能无法通过 `read` / `run_script` 读取（`PermissionDeniedError("skill_not_allowed")`）。
- `run_script` 只接受沙箱（`e2b.Sandbox.commands.run` 或 AgentScope `run_shell_command`）；不提供宿主进程执行路径。AgentScope 的 `run_shell_command` 无法强制执行超时，传入 `timeout=` 会抛 `NotSupportedError`。

### 10. 长程作业（checkpoint 与 `/scale-in-ready`）

```python
cp = runtime.state.checkpoint(user_id="u_1001", session_id="s-1", run_id="run-1")
record = cp.load()                       # None 或 CheckpointRecord(run_id, checkpoint_seq, checkpoint)
cp.commit(seq=2, state={"step": 2})      # <mount>/sessions/<user>/<session>/checkpoint.json，原子替换

probe = runtime.state.scale_in_ready(
    active_runs=lambda: len(runner.active),
    initializing=lambda: runner.initializing,     # 可选
)
status, body = probe.handle()
# (200, {"status": "idle", "active_runs": 0})            # 允许缩容
# (409, {"status": "busy", "active_runs": 2})            # 不缩容
# (503, {"status": "initializing", "active_runs": 0})    # 未就绪，不缩容
```

- 挂载盘来自 `AgentRuntime(mount_dir=...)` 或 `AGENTRUNTIME_SESSION_MOUNT`；缺失或不可写时抛 `ConfigurationError`，不会退回本地临时目录。
- `commit` 要求 `seq` 严格递增，写入走临时文件 + `fsync` + `os.replace` + 目录 `fsync`；读写从挂载根逐级以 `O_NOFOLLOW` 打开目录，符号链接无法把操作引到其他位置；落盘记录严格校验 `run_id` 与非负序号。
- 文件后端默认单写者：进程内按路径串行，跨进程/跨副本的写入顺序与租约交接由平台与 Harness 保证（多副本 `resume` 需平台提供条件提交或单写租约）。
- 会话级 checkpoint 文件只服务一个 run：旧 run 残留会让新 run 报 `belongs to another run`，需 Harness 先归档或清理，SDK 不自动覆盖。
- `scale_in_ready` 的读数必须严格类型（`bool` / 非负 `int`），异常或非法读数 fail-closed 返回 503。
- SDK 不启动 HTTP 服务：把 `probe.handle()` 返回的 `(status, body)` 挂到 `GET /scale-in-ready` 并做内部鉴权即可；探测无副作用、不切换 draining（如需排空语义，接单入口、活跃任务登记与探测要共享同一把锁）。
- 任务续跑（`resume`）是可选能力：SDK 只提供 checkpoint 读写；未提交结果的工具调用恢复后按幂等键重试或标记结果未知，租约 / 心跳 / 调度由平台与 Harness 约定。

## 端点发现

用户只配置 `url` 与 `api_key`，其余端点由 `GET /v1/sdk/config` 下发：

```json
{
  "sandbox": {
    "mode": "e2b",
    "domain": "agentruntime.com",
    "api_url": "https://agentruntime.com/_e2b/api",
    "sandbox_url": "https://agentruntime.com/_e2b/sandbox"
  },
  "browser": {
    "mode": "agentscope",
    "manager_url": "https://agentruntime.com/_agentscope",
    "templates": {"browser": "browser"}
  },
  "codeinter": {
    "mode": "agentscope",
    "manager_url": "https://agentruntime.com/_agentscope",
    "templates": {"python": "base"}
  },
  "otel": {"base_url": "https://agentruntime.com/v1/otel"},
  "identity": {"base_url": "https://agentruntime.com/v1/identity"},
  "gateway": {"base_url": "https://agentruntime.com/v1/gateways"},
  "memory": {"mode": "mem0", "host": "https://agentruntime.com/_mem0"}
}
```

模式不匹配时直接抛 `ConfigurationError`，不做静默回退。`runtime.refresh_config()` 重新拉取，只影响之后创建的句柄；已创建的沙箱仍绑定原端点与凭证。

Harness 工作负载还可以直接消费平台注入的文件与环境变量（注入文件优先于 bootstrap）：

| 注入项 | 消费方 | 说明 |
| --- | --- | --- |
| `MEM0_CONFIG_PATH` + `apiKeyFile` | `runtime.memory` | 端点、密钥文件、namespace、defaults |
| `MCP_CONFIG_PATH` | `runtime.mcp` | MCP server 配置，mtime 变更重载 |
| `SKILL_CONFIG_PATH` | `runtime.skills` | 技能清单 |
| `AGENT_IDENTITY_TOKEN` / `AGENT_IDENTITY_TOKEN_PATH` | `runtime.identity`、`runtime.mcp` | 身份 JWT，每次调用重读 |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SERVICE_NAME` / `OTEL_TRACES_SAMPLER` 等 | `runtime.otel.from_env()` | 平台注入的追踪变量 |
| `AGENTRUNTIME_SESSION_MOUNT` | `runtime.state` | 挂载盘根目录 |
| `AGENTRUNTIME_SKILL_ROOTS` / `AGENTRUNTIME_MCP_STDIO_ALLOWLIST` | `runtime.skills` / `runtime.mcp` | 允许目录与 stdio 命令白名单（`os.pathsep` 分隔） |

环境变量：`AGENTRUNTIME_URL`、`AGENTRUNTIME_API_KEY`、`AGENTRUNTIME_WORKSPACE_ID`、`AGENTRUNTIME_TIMEOUT`、`AGENTRUNTIME_MAX_RETRIES`、`AGENTRUNTIME_TRUSTED_ORIGINS`（逗号分隔，额外允许接收平台凭据/工作负载令牌的来源）、`AGENTRUNTIME_SESSION_MOUNT`、`AGENTRUNTIME_SKILL_ROOTS`、`AGENTRUNTIME_MCP_STDIO_ALLOWLIST`、`AGENTRUNTIME_ROUTING_SESSION_ID`、`MEM0_CONFIG_PATH`、`MCP_CONFIG_PATH`、`SKILL_CONFIG_PATH`、`AGENT_IDENTITY_TOKEN`、`AGENT_IDENTITY_TOKEN_PATH`、`OTEL_*`。

## 错误模型

```
AgentRuntimeError
├── ConfigurationError            本地配置或 bootstrap 不可用
├── TransportError
│   ├── ConnectionError
│   └── RequestTimeoutError
├── APIError                      平台返回错误状态
│   ├── ValidationError (400)     ├── AuthenticationError (401)
│   ├── QuotaExceededError (402)  ├── PermissionDeniedError (403)
│   ├── NotFoundError (404)       ├── ConflictError (409)
│   ├── RateLimitError (429)      └── InternalServerError (5xx)
├── NotSupportedError             后端或可选依赖不支持
└── UpstreamSDKError              上游 SDK 失败（只含异常类型，不回显原始错误正文；MCP 失败时 .call_id 可对上调用）
    └── SandboxReleaseError       沙箱释放未获确认
```

只有幂等请求（GET/HEAD/OPTIONS/PUT/DELETE）或带 `client_token` 的请求才会重试，重试状态码为 429/500/502/503/504，并遵循 `Retry-After`。平台原生接口只把 2xx 视为成功：3xx 直接抛 `APIError`，不会当成写操作完成；平台凭据只发往入口同源或 `trusted_origins` 列出的来源，URL 不允许内嵌账号密码，纯 http 仅 `allow_insecure=True` 放行。

## 本地开发

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -e . --no-deps
.venv/bin/python -m pip install httpx pydantic pytest
.venv/bin/python -m pytest
```

单测通过进程内假平台与假上游 SDK 运行，不依赖真实 E2B / AgentScope 服务；OpenTelemetry 相关用例在未安装 `otel` extra 时自动跳过。

## v0.1 范围

- 同步优先：E2B 提供异步入口，其余模块与平台原生接口目前只有同步接口
- OTel 仅接通 `traces` 信号；`metrics` / `logs` 需平台与 SDK 后续版本
- Identity / Gateway 仅在操作命名上对齐 AgentCore，不兼容 boto3 报文与 SigV4
- Memory 只承诺核心读写（add / search / get_all / get / update / delete / delete_all / history / users）；导出、画像、项目配置、批量、webhook 等按 mem0 原生错误透出
- Memory 的 `self_hosted` 模式暂不支持（配置会抛 `NotSupportedError`）；`runtime.mcp` 只消费平台注入配置，不调用 Gateway 控制面 API
