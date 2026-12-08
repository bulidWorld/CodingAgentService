"""Codex SDK 的会话、流式事件及工具配置。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import yaml
from a2a.server.tasks import TaskUpdater
from a2a.types import Message, Role, TaskState

from coding_agent_service.errors import TaskInputError
from coding_agent_service.codex_executor import execute_codex
from coding_agent_service.codex_models import CodexResult
from a2a.helpers import new_data_part

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 30
DEFAULT_REQUEST_TIMEOUT_SECONDS = 30 * 60


async def publish_status_message(updater: TaskUpdater, message: str) -> None:
    """将普通文本消息作为工作中状态更新发送。

    参数：
        updater: A2A 任务更新器。
        message: 要发送给客户端的文本内容。
    返回值：无。
    """
    await publish_status_data(updater, {"type": "MESSAGE", "text": message})


async def publish_status_data(
    updater: TaskUpdater, data: dict[str, object], *, state: TaskState = TaskState.TASK_STATE_WORKING,
) -> None:
    """将结构化响应 part 放入 statusUpdate.status.message.parts 发布。

    参数：
        updater: A2A 任务更新器。
        data: 符合 CodingAgentResponsePartData 的事件对象。
        state: 要发布的任务状态，默认为工作中。
    返回值：无。
    """
    await updater.update_status(
        state=state,
        message=Message(
            message_id=str(uuid.uuid4()),
            role=Role.ROLE_AGENT,
            parts=[new_data_part(data)],
            task_id=updater.task_id,
            context_id=updater.context_id,
        ),
    )

WAIT_MESSAGES = {
    "starting_sdk": "正在初始化 Codex SDK",
    "opening_thread": "正在建立 Codex 会话",
    "starting_turn": "正在启动 Codex 执行",
    "waiting_for_first_event": "正在等待 Codex 的首条事件",
    "streaming": "正在等待 Codex 的下一条进度",
}


async def _mcp_servers_with_guidance() -> tuple[dict[str, dict[str, object]], str]:
    """读取 MCP 服务配置及服务公开的工具使用说明。

    返回值：传入 Codex SDK 的服务配置，以及可加入提示词的工具目录说明。
    """
    config_path = Path(os.getenv("MCP_CONFIG_PATH", "/var/run/secrets/coding-agent/mcp-secret.yaml"))
    if not config_path.is_file():
        logger.warning(
            "MCP configuration file not found",
            extra={"log_type": "llm", "event": "mcp_configuration_missing", "detail": str(config_path)},
        )
        return {}, ""
    raw_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if raw_config is None:
        return {}, ""
    if not isinstance(raw_config, dict):
        raise ValueError("MCP configuration must be a mapping of server names to server settings")

    servers: dict[str, dict[str, object]] = {}
    tool_listing_servers: dict[str, dict[str, object]] = {}
    for name, settings in raw_config.items():
        # Secret 使用服务侧字段；这里转换成 Codex 远程 MCP 配置字段。
        headers = settings.get("headers", {}) if isinstance(settings, dict) else None
        if (not isinstance(name, str) or not isinstance(settings, dict)
                or not isinstance(settings.get("url"), str)
                or not isinstance(settings.get("transport"), str)
                or not isinstance(headers, dict)
                or not all(isinstance(key, str) and isinstance(value, str) for key, value in headers.items())):
            logger.warning(
                "Invalid MCP server configuration",
                extra={"log_type": "llm", "event": "mcp_configuration_invalid", "server": str(name)},
            )
            continue
        # Codex CLI 使用 http_headers，不能直接识别服务配置中的 headers/transport。
        codex_settings = {
            key: value for key, value in settings.items()
            if key not in {"transport", "headers"}
        }
        if headers:
            codex_settings["http_headers"] = headers
        servers[name] = codex_settings
        tool_listing_servers[name] = settings
        logger.info(
            "MCP server configured",
            extra={"log_type": "llm", "event": "mcp_configuration", "server": name, "status": "configured"},
        )
    guidance = await _log_mcp_tools(tool_listing_servers)
    return servers, guidance


async def _mcp_servers() -> dict[str, dict[str, object]]:
    """读取并返回传入 Codex SDK 的 MCP 服务配置。

    返回值：Codex SDK 使用的 MCP 服务配置。
    """
    servers, _ = await _mcp_servers_with_guidance()
    return servers


async def _log_mcp_tools(servers: dict[str, dict[str, object]]) -> str:
    """查询 MCP 工具目录，记录工具名称并整理工具说明。

    参数：
        servers: 已完成基础格式校验的 MCP 服务参数。
    返回值：供提示词使用的工具名称、用途和输入说明；查询失败时跳过对应服务。
    """
    guidance_lines: list[str] = []
    async with httpx.AsyncClient(timeout=10.0) as client:
        for server_name, config in servers.items():
            if config.get("transport") != "streamable_http":
                continue
            url = str(config["url"])
            configured_headers = config.get("headers", {})
            if not isinstance(configured_headers, dict):
                continue
            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                **{str(key): str(value) for key, value in configured_headers.items()},
            }
            try:
                initialize = await client.post(
                    url,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "coding-agent-service", "version": "0.1.0"},
                        },
                    },
                )
                initialize.raise_for_status()
                initialize_payload = _parse_mcp_jsonrpc_response(initialize, expected_id=1)
                negotiated_version = initialize_payload.get("result", {})
                if not isinstance(negotiated_version, dict) or not negotiated_version.get("protocolVersion"):
                    raise ValueError("MCP initialize response did not provide protocolVersion")
                session_id = initialize.headers.get("Mcp-Session-Id")
                if session_id:
                    headers["Mcp-Session-Id"] = session_id
                headers["MCP-Protocol-Version"] = str(negotiated_version["protocolVersion"])
                await client.post(
                    url,
                    headers=headers,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
                response = await client.post(
                    url,
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
                response.raise_for_status()
                payload = _parse_mcp_jsonrpc_response(response, expected_id=2)
                result = payload.get("result")
                tools = result.get("tools", []) if isinstance(result, dict) else []
                if not isinstance(tools, list):
                    raise ValueError("MCP tools/list result must contain a tools array")
                logger.info(
                    "MCP tools listed",
                    extra={"log_type": "llm", "event": "mcp_tools_listed", "server": server_name,
                           "tool_count": len(tools)},
                )
                for tool in tools:
                    if isinstance(tool, dict) and tool.get("name"):
                        description = tool.get("description")
                        input_schema = tool.get("inputSchema")
                        line = f"- {server_name}.{tool['name']}"
                        if isinstance(description, str) and description.strip():
                            line += f": {description.strip()}"
                        if isinstance(input_schema, dict) and input_schema:
                            line += f"\n  Input schema: {json.dumps(input_schema, ensure_ascii=False)}"
                        guidance_lines.append(line)
                        logger.info(
                            "MCP tool listed",
                            extra={"log_type": "llm", "event": "mcp_tool_listed", "server": server_name,
                                   "tool_name": tool["name"]},
                        )
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                logger.warning(
                    "Failed to list MCP tools",
                    extra={"log_type": "llm", "event": "mcp_tools_list_failed", "server": server_name,
                           "detail": str(exc)},
                )
    return "\n".join(guidance_lines)


def _parse_mcp_jsonrpc_response(
    response: httpx.Response,
    *,
    expected_id: int,
) -> dict[str, object]:
    """从 JSON 或 SSE 格式的 MCP HTTP 响应中提取 JSON-RPC 对象。

    参数：
        response: MCP 服务对 tools/list 的 HTTP 响应。
        expected_id: 此次 JSON-RPC 请求使用的 id。
    返回值：JSON-RPC 响应对象；无法解析时抛出 ValueError。
    """
    if "text/event-stream" not in response.headers.get("content-type", ""):
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("MCP JSON-RPC response must be an object")
    else:
        payload = None
        for line in response.text.splitlines():
            if line.startswith("data:"):
                event_payload = httpx.Response(200, content=line[5:].strip()).json()
                if isinstance(event_payload, dict) and event_payload.get("id") == expected_id:
                    payload = event_payload
                    break
    if not isinstance(payload, dict) or payload.get("id") != expected_id:
        raise ValueError("MCP response did not contain expected JSON-RPC result")
    if payload.get("error") is not None:
        raise ValueError(f"MCP JSON-RPC error: {payload['error']}")
    return payload


async def run_codex(
    working_path: Path,
    instruction: str,
    cancel_event: asyncio.Event,
    *,
    session_id: str,
    resume: bool,
    chat: bool = False,
    branch: str | None = None,
    source_branch: str | None = None,
    task_id: str | None = None,
    on_message: Callable[[str], Awaitable[None]] | None = None,
    updater: TaskUpdater | None = None,
) -> tuple[CodexResult, list[Path]]:
    """执行一轮 Codex 请求并发布结构化消息和工具事件。

    参数：
        working_path: Codex 工作目录。
        instruction: 用户输入的任务指令。
        cancel_event: 任务取消信号。
        session_id: 服务会话标识。
        resume: 是否续接已有 Codex 会话。
        chat: 是否按聊天模式执行。
        branch: coding 会话对应的 Git 分支。
        source_branch: coding 会话请求的原始目标分支。
        task_id: A2A 任务标识。
        on_message: 可选的纯文本进度回调。
        updater: 可选的 A2A 更新器，用于发送结构化响应事件。
    返回：
        Codex 最终文本结果和修改的 Markdown 文件路径。
    """
    workdir = working_path.resolve()
    mode = "chat" if chat else "coding"
    started = time.monotonic()
    try:
        request_timeout = float(os.getenv("CODEX_REQUEST_TIMEOUT_SECONDS", DEFAULT_REQUEST_TIMEOUT_SECONDS))
    except ValueError as error:
        raise TaskInputError("CODEX_REQUEST_TIMEOUT_SECONDS 必须是正数") from error
    if request_timeout <= 0:
        raise TaskInputError("CODEX_REQUEST_TIMEOUT_SECONDS 必须是正数")
    log_context = {
        "log_type": "llm", "provider": "codex", "session_id": session_id, "task_id": task_id, "mode": mode,
    }

    phase = "starting_sdk"
    last_event_method = None
    last_progress = started
    progress_lock = asyncio.Lock()

    async def publish_progress(
        message: str, *, idle: bool = False,
    ) -> None:
        nonlocal last_progress
        if on_message is None:
            return
        async with progress_lock:
            if idle and time.monotonic() - last_progress < HEARTBEAT_SECONDS:
                return
            await on_message(message)
            last_progress = time.monotonic()

    async def publish_response_data(data: dict[str, object]) -> None:
        """将结构化响应事件作为 statusUpdate 中的消息 part 发布。

        参数：
            data: 符合 CodingAgentResponsePartData 的事件对象。
        返回值：无。
        """
        if updater is None:
            return
        await publish_status_data(updater, data)

    async def set_phase(value: str) -> None:
        nonlocal phase
        phase = value
        logger.info(
            "Codex request phase changed",
            extra={**log_context, "event": "sdk_phase", "phase": phase,
                   "duration_ms": round((time.monotonic() - started) * 1000, 2)},
        )

        if phase in WAIT_MESSAGES and phase != "streaming":
            await publish_progress(WAIT_MESSAGES[phase])

    async def execute() -> tuple[CodexResult, list[Path]]:
        return await execute_codex(
            working_path, instruction, session_id=session_id, resume=resume, chat=chat,
            branch=branch, source_branch=source_branch, log_context=log_context, set_phase=set_phase,
            publish_progress=publish_progress, publish_response_data=publish_response_data,
            set_last_event_method=lambda value: _set_last_event_method(value),
            get_mcp_servers=_mcp_servers_with_guidance,
        )

    def _set_last_event_method(value: str) -> None:
        nonlocal last_event_method
        last_event_method = value

    if cancel_event.is_set():
        raise asyncio.CancelledError
    logger.info("Codex request started", extra={**log_context, "event": "request_started", "resume": resume})
    request = asyncio.create_task(execute())
    cancelled = asyncio.create_task(cancel_event.wait())
    try:
        while True:
            elapsed = time.monotonic() - started
            remaining = request_timeout - elapsed
            if remaining <= 0:
                logger.error(
                    "Codex request timed out",
                    extra={**log_context, "event": "request_timeout", "phase": phase,
                           "timeout_seconds": request_timeout,
                           "duration_ms": round(elapsed * 1000, 2)},
                )
                raise TimeoutError(f"Codex 请求超过 {int(request_timeout)} 秒仍未完成")
            done, _ = await asyncio.wait(
                {request, cancelled}, timeout=min(HEARTBEAT_SECONDS, remaining),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancelled in done:
                raise asyncio.CancelledError
            if request in done:
                result = request.result()
                logger.info(
                    "Codex request completed",
                    extra={**log_context, "event": "request_completed",
                           "duration_ms": round((time.monotonic() - started) * 1000, 2)},
                )
                return result
            elapsed = time.monotonic() - started
            if elapsed >= request_timeout:
                logger.error(
                    "Codex request timed out",
                    extra={**log_context, "event": "request_timeout", "phase": phase,
                           "timeout_seconds": request_timeout,
                           "duration_ms": round(elapsed * 1000, 2)},
                )
                raise TimeoutError(f"Codex 请求超过 {int(request_timeout)} 秒仍未完成")
            logger.info(
                "Codex SDK stream is still running",
                extra={**log_context, "event": "stream_wait_heartbeat", "phase": phase,
                       "message_type": last_event_method, "duration_ms": round(elapsed * 1000, 2)},
            )
            await publish_progress(f"{WAIT_MESSAGES[phase]}，本次请求已用时 {int(elapsed)} 秒", idle=True)
    except asyncio.CancelledError:
        logger.info("Codex request cancelled", extra={**log_context, "event": "request_cancelled"})
        raise
    except Exception:
        logger.exception("Codex request failed", extra={**log_context, "event": "request_failed"})
        raise
    finally:
        if not request.done():
            request.cancel()
        cancelled.cancel()
        await asyncio.gather(request, cancelled, return_exceptions=True)
