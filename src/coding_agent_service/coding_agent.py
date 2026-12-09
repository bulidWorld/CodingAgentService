"""代码任务流程：校验远程仓库、克隆、调用模型、提交并推送工作区变更。"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import time
import uuid
from functools import partial
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from a2a.server.tasks import TaskUpdater
from a2a.types import Artifact, Part, TaskArtifactUpdateEvent, TaskState
from a2a.helpers import new_text_part

from coding_agent_service.codex_client import publish_status_data, publish_status_message, run_codex
from coding_agent_service.codex_executor import get_session_scope
from coding_agent_service.commit_message import generate_commit_message
from coding_agent_service.errors import TaskInputError
from coding_agent_service.git_push import _git, _git_with_retry, commit_push_and_create_pr, create_feature_branch

logger = logging.getLogger(__name__)


def _markdown_description(content: str, filename: str) -> str:
    """从 Markdown 正文提取简短描述，供 A2A artifact.description 使用。"""
    for paragraph in re.split(r"\n\s*\n", content.strip()):
        paragraph = re.sub(r"^#+\s*", "", paragraph.strip())
        paragraph = re.sub(r"[`*_>#]", "", paragraph).strip()
        if paragraph:
            return paragraph[:160]
    return f"Markdown 文件：{filename}"


async def _add_markdown_artifact(
    updater: TaskUpdater, path: Path, content: str
) -> None:
    """按 A2A 文件 part 格式返回 Markdown 原文。"""
    filename = path.name
    artifact = Artifact(
        artifact_id=str(uuid.uuid4()),
        name=filename,
        description=_markdown_description(content, filename),
        parts=[Part(text=content, filename=filename, media_type="text/markdown")],
    )
    await updater.event_queue.enqueue_event(
        TaskArtifactUpdateEvent(
            task_id=updater.task_id,
            context_id=updater.context_id,
            artifact=artifact,
            last_chunk=True,
        )
    )


async def _add_pr_artifact(updater: TaskUpdater, pr_url: str) -> None:
    """将 Pull Request 网页连接作为 A2A URL 附件发布。

    参数：
        updater: 当前 A2A 任务状态更新器。
        pr_url: 已创建 Pull Request 的网页地址。
    返回值：无。
    """
    artifact = Artifact(
        artifact_id=str(uuid.uuid4()),
        name="Pull Request",
        description="代码变更的 Pull Request 链接",
        parts=[Part(url=pr_url, media_type="text/uri-list")],
    )
    await updater.event_queue.enqueue_event(
        TaskArtifactUpdateEvent(
            task_id=updater.task_id,
            context_id=updater.context_id,
            artifact=artifact,
            last_chunk=True,
        )
    )
    logger.info(
        "Pull Request artifact published",
        extra={"log_type": "llm", "provider": "codex", "task_id": updater.task_id,
               "event": "pull_request_artifact_published", "artifact_url": pr_url},
    )


def _validate_repository(repository: str) -> None:
    """校验仓库地址和主机；仅显式列入白名单的私有 IP 可通过校验。

    参数：
        repository: Git 仓库的 HTTP(S)、SSH 或 SCP 风格地址。
    返回值：无；地址不符合规则时抛出 TaskInputError。
    """
    if "\n" in repository or "\r" in repository or repository.startswith("-"):
        raise TaskInputError("Invalid repository URL")

    parsed = urlparse(repository)
    if parsed.scheme not in {"https", "http", "ssh"} or not parsed.hostname:
        scp_match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):([^\s]+)", repository)
        if not scp_match:
            raise TaskInputError("Repository must be an HTTP(S), SSH, or SCP-style Git URL")
        hostname = scp_match.group(1)
    else:
        if parsed.username or parsed.password:
            raise TaskInputError("Do not put credentials in the repository URL; configure Git credentials on the service")
        hostname = parsed.hostname

    normalized_hostname = hostname.lower()
    if normalized_hostname in {"localhost", "localhost.localdomain"}:
        raise TaskInputError("Local repository URLs are not allowed")
    allowed_hosts = {
        host.strip().lower()
        for host in os.getenv("ALLOWED_GIT_HOSTS", "").split(",")
        if host.strip()
    }
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and (
        address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
    ) and normalized_hostname not in allowed_hosts:
        raise TaskInputError("Private and local IP addresses are not allowed as repository hosts")
    if allowed_hosts and normalized_hostname not in allowed_hosts:
        raise TaskInputError(f"Git host is not allowed: {hostname}")


def _clone_repository(repository: str, branch: str, tag: str, destination: Path, *, task_id: str) -> None:
    """检出远端指定分支的最新代码，并按出站请求规范记录耗时和状态。"""
    parsed = urlsplit(repository)
    remote_label = f"{parsed.hostname}{parsed.path}" if parsed.hostname else re.sub(r"^.*@", "", repository)
    started = time.monotonic()
    status = 500
    git = partial(_git, task_id=task_id)
    try:
        if destination.exists():
            if not (destination / ".git").exists():
                raise RuntimeError(f"Repository directory already exists and is not a Git repository: {destination}")
            existing_remote = git(destination, "remote", "get-url", "origin")
            if existing_remote.rstrip("/").removesuffix(".git") != repository.rstrip("/").removesuffix(".git"):
                raise RuntimeError(f"Repository directory belongs to a different remote: {destination}")
        remote = "origin" if destination.exists() else repository
        git_cwd = destination if destination.exists() else None
        found_branch = _git_with_retry(
            git_cwd, "ls-remote", "--heads", remote, f"refs/heads/{branch}",
            task_id=task_id, repository=repository,
        )
        if not found_branch:
            raise TaskInputError(f"Branch '{branch}' was not found in the remote repository")
        if destination.exists():
            # Reused single-branch clones may have a narrow fetch refspec for a different branch.
            branch_ref = f"refs/remotes/origin/{branch}"
            git(destination, "fetch", "--no-tags", "origin", f"+refs/heads/{branch}:{branch_ref}",
                repository=repository)
            git(destination, "checkout", "-B", branch, branch_ref)
            git(destination, "reset", "--hard", branch_ref)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            git(None, "clone", "--no-tags", "--single-branch", "--branch", branch, repository, str(destination),
                repository=repository)
        status = 200
    except Exception:
        logger.exception(
            "Git repository clone failed",
            extra={"log_type": "exception", "path": remote_label, "task_id": task_id,
                   "branch": branch, "tag": tag, "workspace": str(destination)},
        )
        raise
    finally:
        logger.info(
            "Git repository clone",
            extra={
                "log_type": "http",
                "method": "GIT",
                "path": remote_label,
                "status": status,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                "task_id": task_id,
                "branch": branch,
                "tag": tag,
            },
        )


class CodingAgent:
    """克隆指定分支、执行代码修改，并将提交推送到远端仓库。"""

    async def execute(
        self,
        repository: str,
        branch: str | None,
        tag: str | None,
        instruction: str,
        workdir: Path,
        cancel_event: asyncio.Event,
        updater: TaskUpdater,
        *,
        session_id: str,
        resume: bool,
    ) -> Path:
        """执行代码任务，有变更时提交并推送到请求的分支。

        参数：
            repository: 远端仓库地址。
            branch: 任务指定的分支。
            tag: 用于任务标识的标签。
            instruction: 用户任务描述。
            workdir: 本地仓库目录。
            cancel_event: 任务取消信号。
            updater: A2A 任务状态更新器。
            session_id: Codex 会话标识。
            resume: 是否续接已有会话。
        返回值：本地仓库目录。
        """
        context = {
            "log_type": "llm", "provider": "codex", "task_id": updater.task_id,
            "session_id": session_id, "workspace": str(workdir), "branch": branch, "tag": tag,
        }
        git = partial(_git, task_id=updater.task_id)

        async def forward_message(message: str) -> None:
            await publish_status_message(updater, message)

        async def report_phase(
            phase: str, message: str, *, notify: bool = True, **fields: object,
        ) -> None:
            """记录任务阶段；可选地向 A2A 客户端发送阶段状态。

            参数：
                phase: 阶段标识。
                message: 阶段描述。
                notify: 是否发送工作中状态事件。
                **fields: 附加日志字段。
            返回值：无。
            """
            logger.info(message, extra={**context, "event": "task_phase", "phase": phase, **fields})
            if notify:
                await forward_message(message)

        await report_phase("validate_repository", "正在验证仓库地址和分支")
        _validate_repository(repository)
        assert branch is not None
        if branch.startswith("-"):
            raise TaskInputError("Invalid branch name")
        await asyncio.to_thread(git, None, "check-ref-format", "--branch", branch)

        source_branch = branch
        await report_phase("prepare_repository", f"正在同步仓库分支 {source_branch}")
        saved_scope = get_session_scope(session_id) if resume else None
        if saved_scope is not None:
            # 续聊复用原工作树和功能分支，避免重新检出源分支覆盖未提交的会话改动。
            saved_branch = saved_scope.get("branch")
            saved_source_branch = saved_scope.get("source_branch")
            if (saved_scope.get("mode") != "coding"
                    or saved_scope.get("cwd") != str(workdir.resolve())
                    or (saved_source_branch is not None and saved_source_branch != source_branch)
                    or not isinstance(saved_branch, str)):
                raise TaskInputError("续聊必须使用原来的任务类型、仓库和分支")
            if not (workdir / ".git").exists():
                raise TaskInputError("续聊对应的仓库工作区不存在，请使用新的 sessionId")
            existing_remote = await asyncio.to_thread(
                git, workdir, "remote", "get-url", "origin", repository=repository,
            )
            if (existing_remote.rstrip("/").removesuffix(".git")
                    != repository.rstrip("/").removesuffix(".git")):
                raise TaskInputError("续聊必须使用原来的任务类型、仓库和分支")
            await asyncio.to_thread(git, workdir, "check-ref-format", "--branch", saved_branch)
            try:
                await asyncio.to_thread(git, workdir, "checkout", saved_branch, repository=repository)
            except RuntimeError as exc:
                raise TaskInputError("续聊对应的功能分支不存在，请使用新的 sessionId") from exc
            branch = saved_branch
        else:
            await asyncio.to_thread(
                _clone_repository, repository, source_branch, tag, workdir, task_id=updater.task_id,
            )
            branch = await asyncio.to_thread(
                create_feature_branch, workdir, source_branch, updater.task_id, instruction
            )
        context["branch"] = branch
        if cancel_event.is_set():
            raise asyncio.CancelledError
        await report_phase("codex_request", "仓库已就绪，开始执行 Codex 任务")

        result, markdown_paths = await run_codex(
            workdir, instruction, cancel_event,
            session_id=session_id, resume=resume, branch=branch, source_branch=source_branch,
            task_id=updater.task_id, on_message=forward_message, updater=updater,
        )
        if cancel_event.is_set():
            raise asyncio.CancelledError
        await report_phase(
            "collect_results", "Codex 执行结束，正在收集结果和 Markdown 附件",
            notify=False,
            file_count=len(markdown_paths),
        )
        markdown_contents: list[tuple[Path, str]] = []
        for path in markdown_paths:
            if path.is_file():
                content = await asyncio.to_thread(path.read_text, encoding="utf-8")
                markdown_contents.append((path, content))

        await report_phase("check_changes", "正在检查工作区变更", notify=False)
        status = await asyncio.to_thread(git, workdir, "status", "--porcelain")
        # 以 porcelain 格式判断工作区是否有变更，避免解析面向人的 Git 输出。
        if status:
            await report_phase("stage_changes", "正在暂存文件变更")
            await report_phase("commit_changes", "正在提交并推送功能分支")
            commit_message = await generate_commit_message(
                workdir, cancel_event, session_id=session_id,
            )
        else:
            # 续聊可能接手已提交或已推送但 PR 尚未创建的分支，因此仍执行发布恢复检查。
            await report_phase("recover_publish", "工作区干净，正在检查是否有待推送提交或待创建的 Pull Request")
            commit_message = ""
        commit_sha, changed_files, pr_url = await asyncio.to_thread(
            commit_push_and_create_pr, workdir, repository, branch, source_branch, commit_message,
            updater.task_id, commit_message,
        )
        if not commit_sha:
            await report_phase("publish_results", "正在发布任务结果", notify=False)
            summary = result.text or "Codex 未生成代码变更；仓库保持不变。"
            for path, content in markdown_contents:
                await _add_markdown_artifact(updater, path, content)
            await publish_status_data(
                updater,
                {"type": "MESSAGE", "text": f"{summary}\n\n任务完成，没有待提交的代码变更",
                 "sessionId": result.session_id},
                state=TaskState.TASK_STATE_COMPLETED,
            )
            return workdir

        await report_phase(
            "publish_results", "提交已推送并创建 Pull Request，正在发布任务结果",
            notify=False, commit_sha=commit_sha, pr_url=pr_url,
        )
        summary = result.text or "代码修改已完成，提交已推送并创建 Pull Request。"
        for path, content in markdown_contents:
            await _add_markdown_artifact(updater, path, content)
        await _add_pr_artifact(updater, pr_url)
        status_message = (
            f"{summary}\n\n分支：{branch}\nTag：{tag}\nCommit：{commit_sha}\n修改文件：\n"
            + "\n".join(f"- {name}" for name in changed_files)
        )
        await publish_status_data(
            updater,
            {"type": "MESSAGE", "text": status_message, "sessionId": result.session_id},
            state=TaskState.TASK_STATE_COMPLETED,
        )
        return workdir
