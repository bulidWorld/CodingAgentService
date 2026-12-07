"""CodingAgent 续聊流程的单元测试。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from coding_agent_service.codex_models import CodexResult
from coding_agent_service.coding_agent import CodingAgent


class CodingAgentResumeTests(unittest.IsolatedAsyncioTestCase):
    """验证 coding 会话续聊时复用已创建的功能分支。"""

    async def test_resume_uses_saved_feature_branch_when_client_sends_main(self) -> None:
        """首轮从 main 创建功能分支，续聊仍使用该分支且不再创建新分支。

        参数：
            self: 当前测试实例。
        返回值：无；断言首次和续聊两轮的分支选择及相关 Git 操作。
        """
        repository = "https://example.com/org/repo.git"
        session_id = "9fbb219d-b189-4c2a-b2b5-a80b46ea3cc5"
        feature_branch = "branch_fix_a"

        with tempfile.TemporaryDirectory() as temporary_directory:
            workdir = Path(temporary_directory) / "repo"
            (workdir / ".git").mkdir(parents=True)
            saved_scope = {
                "mode": "coding",
                "cwd": str(workdir.resolve()),
                "branch": feature_branch,
                "source_branch": "main",
            }
            updater = SimpleNamespace(task_id="task-1")
            run_codex = AsyncMock(return_value=(CodexResult(session_id, "done"), []))
            publish_message = AsyncMock()
            publish_data = AsyncMock()

            with (
                patch("coding_agent_service.coding_agent._validate_repository"),
                patch("coding_agent_service.coding_agent.get_session_scope", return_value=saved_scope),
                patch(
                    "coding_agent_service.coding_agent._git",
                    side_effect=lambda cwd, *args, **kwargs: (
                        repository if args[:2] == ("remote", "get-url") else ""
                    ),
                ) as git,
                patch("coding_agent_service.coding_agent._clone_repository") as clone,
                patch(
                    "coding_agent_service.coding_agent.create_feature_branch",
                    return_value=feature_branch,
                ) as create_branch,
                patch("coding_agent_service.coding_agent.run_codex", run_codex),
                patch(
                    "coding_agent_service.coding_agent.commit_push_and_create_pr",
                    return_value=("", [], ""),
                ),
                patch("coding_agent_service.coding_agent.publish_status_message", publish_message),
                patch("coding_agent_service.coding_agent.publish_status_data", publish_data),
            ):
                agent = CodingAgent()
                await agent.execute(
                    repository, "main", None, "first task", workdir, asyncio.Event(), updater,
                    session_id=session_id, resume=False,
                )
                await agent.execute(
                    repository, "main", None, "follow-up task", workdir, asyncio.Event(), updater,
                    session_id=session_id, resume=True,
                )

        clone.assert_called_once()
        create_branch.assert_called_once_with(workdir, "main", "task-1", "first task")
        self.assertEqual(run_codex.await_count, 2)
        self.assertEqual(
            [item.kwargs["branch"] for item in run_codex.await_args_list],
            [feature_branch, feature_branch],
        )
        self.assertEqual(
            [item.kwargs["source_branch"] for item in run_codex.await_args_list],
            ["main", "main"],
        )
        self.assertEqual(
            [item.kwargs["resume"] for item in run_codex.await_args_list],
            [False, True],
        )
        git.assert_any_call(workdir, "checkout", feature_branch, repository=repository, task_id="task-1")


if __name__ == "__main__":
    unittest.main()
