"""验证提交、推送和 Pull Request 流程的续聊恢复能力。"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch

from coding_agent_service.git_push import _create_pull_request, commit_push_and_create_pr


class GitPublishRecoveryTests(unittest.TestCase):
    """覆盖本地提交及远端 PR 阶段中断后的恢复场景。"""

    def setUp(self) -> None:
        """创建带 main 分支的临时 bare remote 和工作仓库。

        参数：
            self: 当前测试实例。
        返回值：无；初始化供各场景使用的临时 Git 仓库。
        """
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.remote = root / "origin.git"
        self.workdir = root / "repo"
        self._run_git(root, "init", "--bare", str(self.remote))
        self._run_git(root, "clone", str(self.remote), str(self.workdir))
        self._run_git(self.workdir, "config", "user.name", "Recovery Test")
        self._run_git(self.workdir, "config", "user.email", "recovery@example.invalid")
        (self.workdir / "README.md").write_text("base\n", encoding="utf-8")
        self._run_git(self.workdir, "add", "README.md")
        self._run_git(self.workdir, "commit", "-m", "initial")
        self._run_git(self.workdir, "branch", "-M", "main")
        self._run_git(self.workdir, "push", "-u", "origin", "main")
        self._run_git(self.workdir, "checkout", "-b", "feature/recovery")
        (self.workdir / "README.md").write_text("feature change\n", encoding="utf-8")
        self._run_git(self.workdir, "commit", "-am", "feature change")

    def tearDown(self) -> None:
        """清理临时 Git 仓库。

        参数：
            self: 当前测试实例。
        返回值：无；删除测试创建的临时目录。
        """
        self.tempdir.cleanup()

    def _run_git(self, cwd: Path, *args: str) -> str:
        """在测试仓库中运行 Git 子进程。

        参数：
            self: 当前测试实例。
            cwd: Git 命令工作目录。
            *args: Git 参数。
        返回值：Git 命令标准输出。
        """
        result = subprocess.run(["git", *args], cwd=cwd, check=True,
                                capture_output=True, text=True)
        return result.stdout.strip()

    def _recover(self, message: str = "recovered") -> tuple[str, list[str], str]:
        """运行服务的提交、推送和 PR 恢复流程。

        参数：
            self: 当前测试实例。
            message: 有新改动时使用的提交说明。
        返回值：commit SHA、修改文件名列表和 PR 地址。
        """
        return commit_push_and_create_pr(
            self.workdir,
            "https://forge.example/owner/repo.git",
            "feature/recovery",
            "main",
            "Recovery PR",
            "task-recovery",
            message,
        )

    @staticmethod
    def _response(body: object) -> object:
        """构造模拟 JSON HTTP 响应。

        参数：
            body: 要编码为 JSON 的响应正文。
        返回值：支持上下文管理器的 HTTP 响应替身。
        """
        class Response:
            status = 200

            def __enter__(self) -> "Response":
                """返回响应替身。

                参数：
                    self: 当前响应实例。
                返回值：当前响应实例。
                """
                return self

            def __exit__(self, *args: object) -> None:
                """结束模拟响应上下文。

                参数：
                    *args: 上下文管理器异常参数。
                返回值：无。
                """
                return None

            def read(self) -> bytes:
                """读取 JSON 响应正文。

                参数：
                    self: 当前响应实例。
                返回值：JSON 编码后的响应字节。
                """
                return json.dumps(body).encode("utf-8")

        return Response()

    def _repo_response(self) -> object:
        """构造 Forgejo 仓库规范 owner/name 的响应。

        参数：
            self: 当前测试实例。
        返回值：包含仓库规范路径的模拟响应。
        """
        return self._response({"owner": {"login": "owner"}, "name": "repo"})

    def _api_env(self) -> object:
        """返回测试用 Forgejo 环境变量补丁上下文。

        参数：
            self: 当前测试实例。
        返回值：环境变量 patch 上下文管理器。
        """
        return patch.dict("os.environ", {"FORGE_PROVIDER": "forgejo", "FORGE_GIT_TOKEN": "test-token"})

    def test_local_commit_not_yet_pushed_is_published(self) -> None:
        """恢复流程应推送已提交但远端尚无的功能分支。

        参数：
            self: 当前测试实例。
        返回值：无；检查远端分支 commit 与本地 HEAD 一致。
        """
        with self._api_env(), patch(
            "coding_agent_service.git_push.urlopen",
            side_effect=[self._repo_response(), self._response([]),
                         self._response({"html_url": "https://forge.example/pulls/1"})],
        ):
            commit_sha, files, pr_url = self._recover()

        remote_sha = self._run_git(self.remote, "rev-parse", "refs/heads/feature/recovery")
        self.assertEqual(remote_sha, commit_sha)
        self.assertEqual(files, ["README.md"])
        self.assertEqual(pr_url, "https://forge.example/pulls/1")

    def test_uncommitted_changes_are_committed_and_published(self) -> None:
        """工作区有未提交改动时应创建 commit、推送并创建 PR。

        参数：
            self: 当前测试实例。
        返回值：无；检查新 commit 已存在于远端且变更文件被返回。
        """
        (self.workdir / "README.md").write_text("new follow-up change\n", encoding="utf-8")
        with self._api_env(), patch(
            "coding_agent_service.git_push.urlopen",
            side_effect=[self._repo_response(), self._response([]),
                         self._response({"html_url": "https://forge.example/pulls/5"})],
        ):
            commit_sha, files, pr_url = self._recover("follow-up commit")

        remote_sha = self._run_git(self.remote, "rev-parse", "refs/heads/feature/recovery")
        self.assertEqual(remote_sha, commit_sha)
        self.assertEqual(files, ["README.md"])
        self.assertEqual(pr_url, "https://forge.example/pulls/5")

    def test_pushed_commit_without_pr_completes_pr_creation(self) -> None:
        """远端已有提交但缺少 PR 时应继续创建 PR。

        参数：
            self: 当前测试实例。
        返回值：无；检查提交未重复且 PR 阶段成功。
        """
        self._run_git(self.workdir, "push", "-u", "origin", "feature/recovery")
        head_before = self._run_git(self.workdir, "rev-parse", "HEAD")
        with self._api_env(), patch(
            "coding_agent_service.git_push.urlopen",
            side_effect=[self._repo_response(), self._response([]),
                         self._response({"html_url": "https://forge.example/pulls/2"})],
        ) as urlopen:
            commit_sha, files, pr_url = self._recover()

        self.assertEqual(commit_sha, head_before)
        self.assertEqual(files, ["README.md"])
        self.assertEqual(pr_url, "https://forge.example/pulls/2")
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(self._run_git(self.workdir, "rev-list", "--count", "main..HEAD"), "1")

    def test_existing_pull_request_is_reused_during_recovery(self) -> None:
        """同一分支已有开放 PR 时应复用 URL，不再 POST 创建。

        参数：
            self: 当前测试实例。
        返回值：无；断言恢复流程只调用 PR 查询接口。
        """
        existing = self._response([{
            "head": {"ref": "feature/recovery"},
            "base": {"ref": "main"},
            "html_url": "https://forge.example/pulls/3",
        }])
        with self._api_env(), patch(
            "coding_agent_service.git_push.urlopen", side_effect=[self._repo_response(), existing],
        ) as urlopen:
            _commit_sha, _files, pr_url = self._recover()

        self.assertEqual(pr_url, "https://forge.example/pulls/3")
        self.assertEqual(urlopen.call_count, 2)
        self.assertTrue(all(call.args[0].get_method() == "GET" for call in urlopen.call_args_list))

    def test_lost_create_response_is_reconciled_by_lookup(self) -> None:
        """POST 已在服务端生效但响应丢失时应查询并返回已创建 PR。

        参数：
            self: 当前测试实例。
        返回值：无；断言 GET、失败 POST、再次 GET 后得到已有 PR URL。
        """
        existing = self._response([{
            "head": {"ref": "feature/recovery"},
            "base": {"ref": "main"},
            "html_url": "https://forge.example/pulls/4",
        }])
        with self._api_env(), patch(
            "coding_agent_service.git_push.urlopen",
            side_effect=[self._repo_response(), self._response([]), URLError("response lost"), existing],
        ) as urlopen:
            pr_url = _create_pull_request(
                "https://forge.example/owner/repo.git", "feature/recovery", "main",
                "Recovery PR", "task-recovery",
            )

        self.assertEqual(pr_url, "https://forge.example/pulls/4")
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual([call.args[0].get_method() for call in urlopen.call_args_list],
                         ["GET", "GET", "POST", "GET"])


if __name__ == "__main__":
    unittest.main()
