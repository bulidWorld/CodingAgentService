"""Codex 执行器流事件处理测试。"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from openai_codex.generated.v2_all import (
    CommandExecutionThreadItem, Turn, TurnCompletedNotification, TurnStatus,
)

from coding_agent_service.codex_executor import CodexEventHandler, CodexTurnInterruptedError


class CodexTurnCompletionTests(unittest.IsolatedAsyncioTestCase):
    """验证 Codex turn 的最终状态映射。"""

    def make_handler(self) -> CodexEventHandler:
        """创建使用测试替身的事件处理器。

        参数：
            self: 当前测试实例。
        返回值：带有模拟回调的 Codex 事件处理器。
        """
        return CodexEventHandler(
            turn_context={"thread_id": "thread-1", "turn": "turn-1"},
            workdir=Path("/tmp"),
            markdown_files=set(),
            tool_started={},
            publish_progress=AsyncMock(),
            publish_response_data=AsyncMock(),
            set_phase=AsyncMock(),
        )

    def make_payload(self, status: TurnStatus) -> TurnCompletedNotification:
        """构造指定状态的 turn 完成事件。

        参数：
            self: 当前测试实例。
            status: 要写入事件的 Codex turn 状态。
        返回值：包含指定 turn 状态的 SDK 通知。
        """
        turn = Turn(id="turn-1", items=[], status=status, durationMs=123)
        return TurnCompletedNotification(threadId="thread-1", turn=turn)

    async def test_interrupted_turn_raises_specific_error(self) -> None:
        """中断 turn 应产生可辨识异常且不得标记完成。

        参数：
            self: 当前测试实例。
        返回值：无；通过异常和处理器状态断言结果。
        """
        handler = self.make_handler()

        with self.assertRaisesRegex(CodexTurnInterruptedError, "被中断"):
            await handler._handle_turn_completed(self.make_payload(TurnStatus.interrupted))

        self.assertFalse(handler.completed)

    async def test_completed_turn_is_marked_complete(self) -> None:
        """正常完成的 turn 应更新处理器完成状态。

        参数：
            self: 当前测试实例。
        返回值：无；通过处理器状态断言结果。
        """
        handler = self.make_handler()
        await handler._handle_turn_completed(self.make_payload(TurnStatus.completed))

        self.assertTrue(handler.completed)

    async def test_exec_event_includes_command_and_cwd(self) -> None:
        """内置 exec 工具事件应向 A2A 发布命令原文和工作目录。

        参数：
            self: 当前测试实例。
        返回值：无；通过结构化事件断言工具名称和输入参数。
        """
        handler = self.make_handler()
        item = CommandExecutionThreadItem(
            command="const names = ALL_TOOLS.filter(x => /get_task_run/ .test(x.name))",
            commandActions=[], cwd="/tmp", id="exec-1", status="inProgress",
            type="commandExecution",
        )

        await handler._handle_tool(item, "started")

        handler.publish_response_data.assert_awaited_once_with({
            "type": "TOOL_EXECUTION_START",
            "toolCallId": "exec-1",
            "toolName": "exec",
            "arguments": {
                "command": item.command,
                "cwd": "/tmp",
            },
        })


if __name__ == "__main__":
    unittest.main()
