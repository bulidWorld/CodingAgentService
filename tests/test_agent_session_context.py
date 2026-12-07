"""验证 A2A contextId 与客户端 sessionId 各自保持稳定。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from coding_agent_service.agent import AgentRouter


class AgentSessionContextTests(unittest.IsolatedAsyncioTestCase):
    """覆盖带指定 sessionId 的首次 coding 请求。"""

    async def test_first_request_keeps_task_manager_context_id(self) -> None:
        """首次请求传入 sessionId 时仍使用 TaskManager 的 contextId。

        参数：
            self: 当前测试实例。
        返回值：无；断言 A2A contextId 未被 sessionId 替换。
        """
        session_id = "5323af26-363d-46bf-938a-6130ad978ccf"
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            task = SimpleNamespace(id="task-1", context_id="manager-context")
            context = SimpleNamespace(current_task=None, message=SimpleNamespace())
            event_queue = SimpleNamespace(enqueue_event=AsyncMock())
            updater = SimpleNamespace()

            with (
                patch.dict("os.environ", {
                    "PROJECTS_ROOT": str(root / "projects"),
                    "WORKSPACE_ROOT": str(root / "workspace"),
                }),
                patch("coding_agent_service.agent.new_task_from_user_message", return_value=task),
                patch("coding_agent_service.agent._task_fields", return_value=(
                    "coding", "http://git.example/repo", "main", None, "inspect", session_id,
                )),
                patch("coding_agent_service.agent.TaskUpdater", return_value=updater) as make_updater,
                patch("coding_agent_service.agent.publish_status_message", new=AsyncMock()),
                patch("coding_agent_service.agent.publish_status_data", new=AsyncMock()),
            ):
                router = AgentRouter()
                router.coding_agent.execute = AsyncMock()
                await router.execute(context, event_queue)

        self.assertEqual(task.context_id, "manager-context")
        make_updater.assert_called_once_with(event_queue, "task-1", "manager-context")
        self.assertEqual(event_queue.enqueue_event.await_count, 1)
        self.assertTrue(router.coding_agent.execute.await_args.kwargs["resume"])
        self.assertEqual(router.coding_agent.execute.await_args.kwargs["session_id"], session_id)


if __name__ == "__main__":
    unittest.main()
