# apasara-agentruntime

面向 Agent Runtime 平台的统一 Python SDK：一个客户端，七个能力命名空间。

- `sandbox`：直接透传官方 `e2b` SDK，返回原生 `e2b.Sandbox`
- `browser` / `codeinter`：直接复用官方 `agentscope-runtime` 沙箱类，返回原生 `BrowserSandbox` / `BaseSandbox` 子类
- `otel`：封装 OpenTelemetry，导出平台下发的 OTLP 端点与凭证
- `identity` / `gateway`：命名参考 Amazon Bedrock AgentCore，报文为平台原生
- `memory`：直接透传官方 `mem0` SDK，`getClient()` 返回原生 `mem0.MemoryClient`

SDK 不自造数据面协议：E2B、AgentScope 与 mem0 的控制面、数据面都由各自官方 SDK 直连平台端点，本包只负责端点发现、凭证注入与错误收敛。

## 安装

```bash
pip install apasara-agentruntime                 # 含 e2b、agentscope-runtime
pip install 'apasara-agentruntime[otel]'          # OpenTelemetry 导出
pip install 'apasara-agentruntime[mcp]'           # Gateway MCP 会话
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

`cluster.exporter()` 返回的导出器会在平台凭证轮换后自动重建底层 OTLP exporter。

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

入站鉴权必须显式给出：开放网关写 `auth=runtime.gateway.auth.none()`，省略会直接报错，不会静默创建公网端点。

### 7. 记忆（mem0 原生）

```python
memory = runtime.memory.getClient()          # 原生 mem0.MemoryClient

memory.add([{"role": "user", "content": "我偏好深色模式"}], user_id="u_1001")
hits = memory.search("界面偏好", filters={"user_id": "u_1001"})
page = memory.get_all(filters={"user_id": "u_1001"})
memory.update(hits["results"][0]["id"], text="偏好深色模式与紧凑布局")
memory.history(hits["results"][0]["id"])
memory.delete_all(filters={"user_id": "u_1001"})
```

作用域沿用 mem0 规则：`add` 用顶层 `user_id` / `agent_id` / `app_id` / `run_id`，`search` 与 `get_all` 必须写进 `filters`，写成顶层参数 mem0 会直接抛 `ValueError`。

平台 host 来自 bootstrap，不会回退到 mem0 官方服务；未安装 `mem0ai` 时抛带安装提示的 `NotSupportedError`。首次导入 mem0 前 SDK 会把 `MEM0_TELEMETRY` 设为 `false`（用户已显式设置则保留），关闭默认开启的 PostHog 上报。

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

环境变量：`AGENTRUNTIME_URL`、`AGENTRUNTIME_API_KEY`、`AGENTRUNTIME_WORKSPACE_ID`、`AGENTRUNTIME_TIMEOUT`、`AGENTRUNTIME_MAX_RETRIES`。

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
└── UpstreamSDKError              上游 SDK 失败或返回错误载荷
    └── SandboxReleaseError       沙箱释放未获确认
```

只有幂等请求（GET/HEAD/OPTIONS/PUT/DELETE）或带 `client_token` 的请求才会重试，重试状态码为 429/500/502/503/504，并遵循 `Retry-After`。

## 本地开发

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -e . --no-deps
.venv/bin/python -m pip install httpx pydantic pytest
.venv/bin/python -m pytest
```

单测通过进程内假平台与假上游 SDK 运行，不依赖真实 E2B / AgentScope 服务；OpenTelemetry 相关用例在未安装 `otel` extra 时自动跳过。

## v0.1 范围

- 同步优先：E2B 提供异步入口，AgentScope 沙箱与平台原生模块目前只有同步接口
- OTel 仅接通 `traces` 信号；`metrics` / `logs` 需平台与 SDK 后续版本
- Identity / Gateway 仅在操作命名上对齐 AgentCore，不兼容 boto3 报文与 SigV4
- Memory 只承诺核心读写（add / search / get_all / get / update / delete / delete_all / history / users）；导出、画像、项目配置、批量、webhook 等按 mem0 原生错误透出
