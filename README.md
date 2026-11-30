# Coding Agent Service

基于官方 Python `a2a-sdk` 的 A2A HTTP JSON-RPC 服务。服务支持两种任务：`coding` 接收仓库地址、分支和 bug 描述，克隆指定分支并调用 Codex SDK 修改代码、创建本地 Git commit；`chat` 不需要代码仓库，直接与模型对话。Agent Card 元数据维护在 [`agent-card.yaml`](api/agent-card.yaml)，服务启动时由 SDK 类型构建协议卡片。

## 启动

要求 Python 3.11+、Git、可用的 Codex 凭据。官方 Python SDK 随依赖安装 Codex 运行时。

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp ".env copy.example" .env
```

设置至少 24 个字符的 `A2A_API_TOKEN`，并配置 `CODEX_GATEWAY_API_KEY`。示例使用 `CODEX_GATEWAY_BASE_URL=http://192.168.100.133:8787/v1`、模型 `gpt-6.2-sol`、推理力度 `low` 和服务层级 `default`，通过 HTTP 调用网关的 Responses API。若直接连接 OpenAI，省略 `CODEX_GATEWAY_BASE_URL` 并提供 `OPENAI_API_KEY` 或已登录的 Codex 凭据。Kubernetes 部署时，将有效客户端密钥注入 `coding-agent-service-secret` 的 `CODEX_GATEWAY_API_KEY`。私有 Forge HTTP(S) 仓库可通过服务环境变量 `FORGE_GIT_USERNAME` 和 `FORGE_GIT_TOKEN` 认证，仓库主机须列入 `ALLOWED_GIT_HOSTS`。SSH 仓库使用服务运行环境中的 SSH key。

加载 `.env` 可使用 `python-dotenv`，或由 systemd、容器编排平台等注入环境变量。然后启动：

```bash
uvicorn coding_agent_service.server:app --app-dir src --host 0.0.0.0 --port 8000
```

卡片地址为 `GET /.well-known/agent-card.json`。所有 `POST` A2A JSON-RPC 请求都必须带 `A2A-Version: 1.0` 和 `Authorization: Bearer <A2A_API_TOKEN>`。服务支持 A2A streaming，长任务可通过 `SendStreamingMessage` 接收仓库同步、Codex 会话、计划与工具、结果收集、提交和推送等进度。连续等待时会收到当前 Codex 阶段和耗时。生产环境应通过 HTTPS 暴露服务。

## Agent 能力发现

| 接口 | 请求方式 | 作用 | 认证 |
| --- | --- | --- | --- |
| Agent Card | `GET /.well-known/agent-card.json` | 获取公开能力描述 | 不需要 |
| `GetExtendedAgentCard` | A2A JSON-RPC 2.0 | 获取扩展能力描述 | Bearer Token |

请求扩展卡片示例：

```bash
curl http://localhost:8000/ \
  -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' \
  -H "Authorization: Bearer $A2A_API_TOKEN" \
  -d '{"jsonrpc":"2.0","id":"capabilities-1","method":"GetExtendedAgentCard","params":{}}'
```

公开卡片声明支持 `extendedAgentCard`；扩展卡片额外描述了使用服务端 Git 凭据访问私有仓库的能力。能力描述来自 YAML 配置，并由 A2A SDK 提供的请求处理器通过 RPC 返回。

启动前设置 `PROJECTS_ROOT` 和 `WORKSPACE_ROOT`。Coding 请求按 `repository` 地址映射到 `PROJECTS_ROOT/<仓库名>-<地址哈希>`，这个目录既是下载后的仓库根目录，也是 Codex 工作空间；同一仓库的任务复用该目录，并在任务开始时同步请求的分支。`WORKSPACE_ROOT` 用于 chat 工作目录。`CODEX_HOME` 存放 Codex 会话历史及服务的 sessionId 映射，生产环境应挂载持久卷。Docker 镜像已设置这三个目录。其他常用配置包括 `PUBLIC_BASE_URL`、`MAX_CONCURRENT_TASKS`、`CODEX_MODEL`、`CODEX_REASONING_EFFORT`、`CODEX_SERVICE_TIER`、`GIT_AUTHOR_NAME`、`GIT_AUTHOR_EMAIL` 和 `ALLOWED_GIT_HOSTS`。

`ALLOWED_GIT_HOSTS` 使用逗号分隔的主机名或 IP 地址，不包含协议和端口。私有 IP 仓库只有在该变量中显式列出主机 IP 才允许访问；例如 `http://192.168.100.147:3000/owner/repo.git` 对应配置 `ALLOWED_GIT_HOSTS=192.168.100.147`。

## 提交任务

使用 A2A 1.0 `SendMessage` JSON-RPC 方法。消息 `data` part 中的 `type` 为 `coding` 或 `chat`。`coding` 必须提供 `repository`、`branch`、`tag` 和 `instruction`；服务检出分支的远端最新代码，`tag` 仅作为任务信息记录，不影响检出的版本。`chat` 可只提供 `message`，不需要仓库地址。两类任务示例见 [`curl.example`](curl.example)。

在同一个 data part 中传入可选的 `sessionId`。省略或传空值会新建 Codex 会话，传入响应 artifact 的 `data.sessionId` 会续聊。旧版 Claude 会话需要省略 sessionId 开始新的 Codex 会话。普通和流式响应的字段位置见[会话示例](api/data_model_example/README.md#延续-codex-会话)。

```bash
curl http://localhost:8000/ \
  -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' \
  -H "Authorization: Bearer $A2A_API_TOKEN" \
  -d '{
    "jsonrpc":"2.0",
    "id":"bug-001",
    "method":"SendMessage",
    "params":{
      "message":{
        "messageId":"bug-001",
        "role":"ROLE_USER",
        "parts":[
          {"data":{"type":"coding","repository":"https://github.com/example/project.git","branch":"main","tag":"v1.0.0","instruction":"修复解析空配置时的空指针异常，并补充回归测试。"}}
        ]
      }
    }
  }'
```

SDK 负责 A2A 任务状态和 JSON-RPC 格式。任务完成后响应 artifact 会包含 Codex 摘要、commit SHA 和修改文件。日志以 JSON 输出到控制台，区分 access、http、business 和 exception 类型。当前使用 SDK 的 `InMemoryTaskStore`；服务进程重启后任务状态不保留，水平扩容前需要换成持久化 TaskStore。服务只在本地创建 commit，不会自动 push 到远端。

## 开发

依赖由 `pyproject.toml` 管理，也可以使用 `uv sync`。Agent Card 将服务声明为 A2A 1.0 JSON-RPC 接口。

## Codex kubectl 工具

`coding` 和 `chat` 任务在设置 `CODEX_KUBECTL_ENABLED=true` 且服务的 `PATH` 包含 `kubectl` 时可使用 `kubectl` MCP。工具包含：

| 工具 | 用途 |
| --- | --- |
| `api_resources` | 发现内置及自定义资源类型 |
| `get` | 读取指定资源。省略名称和命名空间可跨命名空间列出指定类型 |
| `describe` | 查看资源详情及相关事件 |
| `logs` | 查看 Pod 或 Job 的容器日志，默认读取最近 100 行 |

例如，可在 `coding.instruction` 中要求「列出所有命名空间的 Deployment，再查看 demo 命名空间中 web Deployment 的详情和相关事件」，也可在 `chat.message` 中直接询问「查看 demo 命名空间的 nightly Job 所有 Pod 最近 50 行日志」。`logs` 需要提供 `name` 和 `namespace`，可通过 `container` 指定容器、`previous: true` 查看上一次退出的容器日志，或通过 `kind: job` 和 `all_pods: true` 查看 Job 的所有 Pod，并标明日志来源。

Kubernetes 部署清单启用该工具，并由 [0030-rbac.yaml](deploy/0030-rbac.yaml) 配置专用 ServiceAccount。应用更新后的清单前，构建并推送包含 kubectl 的镜像，将 Deployment 的服务镜像指向新版本。镜像默认使用 kubectl v1.35.0，可用构建参数 `KUBECTL_VERSION` 选择与 API Server 相差最多一个次版本的客户端。

部署时由管理员应用 RBAC 清单。预先定义的 ClusterRole 通过 ClusterRoleBinding 绑定到专用 ServiceAccount，授予所有 API 组资源的 `get`、`list` 和 `watch` 权限，涵盖所有命名空间、集群级资源、CRD 和 Secret。部署使用共享的服务身份，应仅向受信任的调用者发放该部署的 `A2A_API_TOKEN`。
