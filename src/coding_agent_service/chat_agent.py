"""无仓库聊天任务的执行流程。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState
from coding_agent_service.codex_client import publish_status_data, publish_status_message, run_codex


class ChatAgent:
    """在会话对应的临时目录中运行聊天请求。"""

    async def execute(
        self,
        instruction: str,
        workdir: Path,
        cancel_event: asyncio.Event,
        updater: TaskUpdater,
        *,
        session_id: str,
        resume: bool,
    ) -> Path:
        """调用 Codex 并通过 A2A 完成事件发送最终回复。

        参数：
            instruction: 用户输入的聊天指令。
            workdir: 当前聊天任务的工作目录。
            cancel_event: 任务取消信号。
            updater: A2A 任务更新器。
            session_id: 服务会话标识。
            resume: 是否续接已有会话。
        返回：
            当前聊天任务的工作目录。
        """
        workdir.mkdir(parents=True, exist_ok=False)
        await publish_status_message(updater, "Codex 正在回复")
        async def forward_message(message: str) -> None:
            await publish_status_message(updater, message)

        result, _markdown_paths = await run_codex(
            workdir, instruction, cancel_event,
            session_id=session_id, resume=resume, chat=True,
            task_id=updater.task_id, on_message=forward_message, updater=updater,
        )
        if cancel_event.is_set():
            raise asyncio.CancelledError
        await publish_status_data(
            updater,
            {
                "type": "MESSAGE",
                "text": result.text or "模型没有返回文本内容。",
                "sessionId": result.session_id,
            },
            state=TaskState.TASK_STATE_COMPLETED,
        )
        return workdir
