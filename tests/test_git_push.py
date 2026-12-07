"""验证 Git 推送流程中的 Pull Request 响应处理。"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from coding_agent_service.git_push import _create_pull_request


class PullRequestResponseTests(unittest.TestCase):
    """覆盖 Pull Request API 的成功响应格式。"""

    def _response(self, body: object) -> object:
        """构造模拟 HTTP 响应。

        参数：
            body: 将编码为 JSON 的响应内容。
        返回值：支持上下文管理器的模拟 HTTP 响应。
        """
        class Response:
            status = 200

            def __enter__(self) -> "Response":
                """返回响应自身供 with 语句使用。

                参数：
                    self: 当前响应。
                返回值：当前响应实例。
                """
                return self

            def __exit__(self, *args: object) -> None:
                """结束模拟响应上下文。

                参数：
                    *args: 上下文管理器异常信息。
                返回值：无。
                """
                return None

            def read(self) -> bytes:
                """返回 JSON 编码后的响应正文。

                参数：
                    self: 当前响应。
                返回值：UTF-8 JSON 字节。
                """
                return json.dumps(body).encode("utf-8")

        return Response()

    def test_forgejo_list_response_does_not_fail(self) -> None:
        """Forgejo 返回列表时不应因字典访问而抛出 AttributeError。

        参数：
            self: 当前测试实例。
        返回值：无；断言请求成功并返回空 PR 地址。
        """
        with (
            patch.dict("os.environ", {"FORGE_PROVIDER": "forgejo", "FORGE_GIT_TOKEN": "token"}),
            patch("coding_agent_service.git_push.urlopen", return_value=self._response([])),
        ):
            result = _create_pull_request(
                "https://forge.example/owner/repo.git", "feature/test", "main", "title", "task-1"
            )
        self.assertEqual(result, "")

    def test_object_response_returns_html_url(self) -> None:
        """对象响应优先返回网页地址。

        参数：
            self: 当前测试实例。
        返回值：无；断言返回 API 响应中的 html_url。
        """
        with (
            patch.dict("os.environ", {"FORGE_PROVIDER": "forgejo", "FORGE_GIT_TOKEN": "token"}),
            patch("coding_agent_service.git_push.urlopen", return_value=self._response({"html_url": "https://forge.example/pr/1"})),
        ):
            result = _create_pull_request(
                "https://forge.example/owner/repo.git", "feature/test", "main", "title", "task-1"
            )
        self.assertEqual(result, "https://forge.example/pr/1")

    def test_existing_pull_request_is_reused_without_post(self) -> None:
        """来源分支和目标分支相同的开放 PR 应复用且不重复创建。

        参数：
            self: 当前测试实例。
        返回值：无；断言已有 PR 地址被返回且只发起查询请求。
        """
        with (
            patch.dict("os.environ", {"FORGE_PROVIDER": "forgejo", "FORGE_GIT_TOKEN": "token"}),
            patch("coding_agent_service.git_push.urlopen", return_value=self._response([
                {"head": {"ref": "feature/test"}, "base": {"ref": "main"},
                 "html_url": "https://forge.example/pr/42"},
            ])) as urlopen,
        ):
            result = _create_pull_request(
                "https://forge.example/owner/repo.git", "feature/test", "main", "title", "task-1"
            )

        self.assertEqual(result, "https://forge.example/pr/42")
        urlopen.assert_called_once()
