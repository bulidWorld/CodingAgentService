# A2A JSON-RPC 请求与响应示例

请求示例可作为 `curl -d` 的内容。HTTP 调用还需要设置：

```text
Content-Type: application/json
A2A-Version: 1.0
Authorization: Bearer <A2A_API_TOKEN>
```

请求结构基于 [`../a2a.json`](../a2a.json) 的 A2A `SendMessageRequest` 和 `Message`，并使用 [`../a2a_extend.json`](../a2a_extend.json) 中的 `CodingAgentSendMessageRequest`、`CodingAgentRequestMessagePart` 和 `CodingAgentTaskPayload` 扩展模型。响应中的结构化事件使用 `CodingAgentResponseMessagePart` 和 `CodingAgentResponsePartData`。

## `CodingAgentMessagePart` 的含义

`CodingAgentRequestMessagePart` 的 `allOf` 要求一个 part 同时符合：

1. A2A 标准 `Part` 的结构。
2. 服务扩展对 `data` 字段的约束：`data` 是包含任务字段的对象。

因此，标准 part 字段仍然可用，例如 `text`；当 part 使用 `data` 时，该对象应包含服务识别的任务类型和任务字段。`allOf` 不会把 A2A 模型改写成另一种模型，而是要求同一个数据同时通过两组 schema 约束。

Schema 的请求/响应边界通过模型名和 `description` 标注：`CodingAgentSendMessageRequest`、`CodingAgentRequestMessagePart`、`CodingAgentTaskPayload` 是请求模型；`CodingAgentMessage`、`CodingAgentResponseMessagePart`、`CodingAgentResponsePartData` 是响应模型。`CodingAgentMessagePart` 是旧的请求 part 别名，仅为兼容保留。

## 响应中的结构化 part

响应消息使用 `CodingAgentResponseMessagePart`，其 `data` 符合 `CodingAgentResponsePartData`。流式响应中的 `MESSAGE`、`TOOL_EXECUTION_START` 和 `TOOL_EXECUTION_END` 放在 `statusUpdate.status.message.parts[].data`；`artifactUpdate.artifact.parts[]` 只承载附件内容。`data.type` 用于区分三类事件。工具事件可带 `toolCallId`、`toolName`、`arguments`、`result`、`status`、`exitCode` 或 `error`；Codex SDK 未提供的字段可以省略。同一次工具调用的开始和结束事件使用 Codex item 的同一个 ID 作为 `toolCallId`。会话 ID 通过完成状态的 `MESSAGE` 事件中的 `sessionId` 返回。普通文本响应仍可使用 A2A 的 `text` part。

MCP 工具事件的 `toolName` 使用 SDK 提供的具体工具名称，例如 `Read`；`mcpToolCall` 是事件类型，不应作为 MCP 工具名称返回。非 MCP 工具则使用对应的工具类型名称，例如 `commandExecution`。

内置终端执行事件使用 `toolName: "exec"`，`arguments` 返回 Codex SDK 提供的命令和工作目录，例如 `{"command":"...","cwd":"/..."}`。

例如，工具开始执行时可以这样表示：

```json
{
  "data": {
    "type": "TOOL_EXECUTION_START",
    "toolCallId": "call-001",
    "toolName": "Read",
    "arguments": {
      "file_path": "deploy/0010-langfuse-secrets.yaml"
    }
  }
}
```

## 示例

- [`coding-file-response.json`](coding-file-response.json)：coding 任务完成响应示例；响应放在 `result.task`，代码修改结果和 Git 信息放在 `status.message`，每个生成或修改的 `.md` 文件单独作为 artifact 返回。artifact 的 `name` 和 part 的 `filename` 使用文件名，`mediaType` 为 `text/markdown`，`text` 是不含代码围栏的原始文件内容。
- [`chat-data-part.json`](chat-data-part.json)：chat，通过 `data.message` 传入问题，不需要仓库。
- [`chat-text-part.json`](chat-text-part.json)：任务类型放在 DataPart，问题放在另一个 text part。
- [`chat-json-text-part.json`](chat-json-text-part.json)：把 JSON 对象编码为 text part。
- [`coding-data-part.json`](coding-data-part.json)：coding，通过 `repository`、`branch`、`tag` 和 `instruction` 提交任务。
- [`coding-repo-url-alias.json`](coding-repo-url-alias.json)：coding 使用 `repo_url` 和 `task` 字段别名。
- [`coding-streaming.json`](coding-streaming.json)：通过 `SendStreamingMessage` 提交 coding 任务。

服务接受 `instruction`、`task`、`prompt`、`message` 作为提示字段，按此顺序取第一个非空值；没有这些字段时使用 text part 的文本。`repository` 也可写成 `repo_url`。未提供 `type` 时服务默认为 `coding`；coding 必须提供仓库地址、`branch` 和 `tag`。检出版本由 `branch` 决定，取该分支远端最新提交；`tag` 仅作为任务信息记录。

## 延续 Codex 会话

1. Chat 使用 [新建请求](chat-data-part.json) 发起会话，读取 [普通响应](chat-response.json) 中的 `sessionId`，再填入 [续聊请求](chat-resume.json)。
2. Coding 从 [普通响应](coding-file-response.json) 读取 `sessionId`，再填入 [流式续聊请求](coding-streaming-resume.json)。[流式会话事件](coding-streaming-session-event.json) 展示收到的一条 SSE 事件的 `data` 内容。

示例中的 UUID 用于展示字段格式。实际续聊时，请使用服务上一次返回的值，并为每条新消息生成新的 `messageId`。

在 `params.message.parts[].data` 中传入可选的 `sessionId`。省略、传 `null` 或传空白字符串都会新建会话。下一次请求传入返回的 UUID 即可续聊，也可在 JSON text part 中传入该字段。

响应在完成状态消息的 `parts[].data.sessionId` 返回会话 ID；流式响应位于 `statusUpdate.status.message.parts[].data.sessionId`。服务将该 UUID 同时用作 A2A `contextId` 和 Codex `session_id`；`taskId` 仍为每个任务单独生成。

续聊时使用相同的任务类型，coding 任务还需传入相同的仓库和目标分支。续聊会恢复 Codex 对话历史，并复用原来的功能分支和工作区，保留该会话尚未提交的修改。跨服务重启续聊需要持久化 `CODEX_HOME` 中的会话记录和会话映射，并保持工作目录路径一致。
