"""通过当前 Codex 会话生成 Git 提交消息。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import aclosing
from pathlib import Path

from openai_codex import ApprovalMode, Sandbox
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    ItemCompletedNotification,
    MessagePhase,
    ReasoningEffort,
    TurnCompletedNotification,
    TurnStatus,
)

from coding_agent_service.codex_instances import get_codex_instance
from coding_agent_service.codex_client import _mcp_servers


async def generate_commit_message(
    workdir: Path,
    cancel_event: asyncio.Event,
    *,
    session_id: str,
) -> str:
    """复用当前 Codex 客户端和 thread，根据代码差异生成提交消息。

    参数：
        workdir: 发生代码修改的仓库目录。
        cancel_event: 当前任务的取消信号。
        session_id: 当前任务使用的 Codex 会话标识。
    返回值：带配置前缀的单行 Git 提交消息。
    """
    codex_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").resolve()
    session_file = codex_home / "coding-agent-service" / f"{session_id}.json"
    saved = json.loads(session_file.read_text(encoding="utf-8"))
    thread_id = saved["thread_id"]
    codex = await get_codex_instance(session_id, workdir)
    gateway_url = os.getenv("CODEX_GATEWAY_BASE_URL")
    config: dict[str, object] = {"mcp_servers": await _mcp_servers()}
    if gateway_url:
        if not os.getenv("CODEX_GATEWAY_API_KEY"):
            raise RuntimeError("已配置 Codex 网关，请设置 CODEX_GATEWAY_API_KEY")
        config["model_providers"] = {
            "personal_gateway": {
                "name": "Personal Codex Gateway", "base_url": gateway_url, "wire_api": "responses",
                "requires_openai_auth": False, "supports_websockets": False,
                "env_key": "CODEX_GATEWAY_API_KEY",
            },
        }
    options = {
        "cwd": str(workdir.resolve()),
        "model": os.getenv("CODEX_MODEL") or None,
        "model_provider": "personal_gateway" if gateway_url else None,
        "service_tier": os.getenv("CODEX_SERVICE_TIER") or None,
        "sandbox": Sandbox.full_access,
        "approval_mode": ApprovalMode.auto_review,
        "config": config,
    }
    thread = await codex.thread_resume(thread_id, **options)
    prompt = (
        "请检查当前仓库本次尚未提交的代码差异（包括工作区和暂存区），用中文概括本次修改，"
        "生成一个简洁的 Git commit 标题。只返回标题正文，不要前缀、引号、Markdown 或解释；"
        "最多 65 个字符。此任务只允许读取和总结差异，禁止修改任何文件或执行 Git 写操作。"
    )
    if cancel_event.is_set():
        raise asyncio.CancelledError
    effort = os.getenv("CODEX_REASONING_EFFORT")
    turn = await thread.turn(prompt, effort=ReasoningEffort(effort) if effort else None)
    title_text = ""
    async with aclosing(turn.stream()) as stream:
        async for event in stream:
            if cancel_event.is_set():
                await turn.interrupt()
                raise asyncio.CancelledError
            payload = event.payload
            if isinstance(payload, ItemCompletedNotification):
                item = payload.item.root
                if isinstance(item, AgentMessageThreadItem) and item.phase != MessagePhase.commentary:
                    title_text = item.text
            elif isinstance(payload, TurnCompletedNotification):
                if payload.turn.status != TurnStatus.completed:
                    detail = payload.turn.error.message if payload.turn.error else payload.turn.status.value
                    raise RuntimeError(f"Codex 提交简述生成失败：{detail}")
    title = re.sub(r"\s+", " ", title_text).strip().strip("\"'`")[:65]
    if not title:
        title = "代码修改"
    prefix = os.getenv("GIT_COMMIT_PREFIX", "fix")
    return f"{prefix}: {title}"
