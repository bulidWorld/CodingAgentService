"""代码任务流程：校验远程仓库、克隆、调用模型、提交并推送工作区变更。"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import subprocess
import time
import random
import uuid
from functools import partial
from pathlib import Path
from urllib.parse import unquote, urlparse, urlsplit

from a2a.server.tasks import TaskUpdater
from a2a.types import Artifact, Part, TaskArtifactUpdateEvent, TaskState
from a2a.helpers import new_text_part

from coding_agent_service.codex_client import publish_status_data, publish_status_message, run_codex
from coding_agent_service.errors import TaskInputError

logger = logging.getLogger(__name__)


def _git_with_retry(
    cwd: Path | None, *args: str, task_id: str, attempts: int = 3, timeout: int = 180,
    repository: str = "",
) -> str:
    """对 Git 远端瞬时网络错误做有限重试。

    参数：
        cwd: Git 命令的工作目录。
        *args: 传给 Git 的命令和参数。
        task_id: 用于关联日志的任务标识。
        attempts: 最大尝试次数。
        timeout: 单次命令超时秒数。
        repository: 用于限定凭证作用域的仓库地址。
    返回值：成功时的 Git 标准输出。
    """
    for attempt in range(1, attempts + 1):
        try:
            return _git(cwd, *args, task_id=task_id, timeout=timeout, repository=repository)
        except RuntimeError as exc:
            detail = str(exc).lower()
            transient = any(
                marker in detail
                for marker in (
                    "gnutls recv error", "connection reset", "connection timed out",
                    "could not resolve host", "failed to connect", "remote end hung up",
                    "the tls connection was non-properly terminated",
                )
            )
            if not transient or attempt == attempts:
                raise
            delay = min(2 ** (attempt - 1) + random.random(), 8)
            logger.warning(
                "Transient Git network error; retrying",
                extra={"log_type": "business", "task_id": task_id,
                       "git_command": args[0], "attempt": attempt,
                       "next_attempt": attempt + 1, "retry_delay_seconds": round(delay, 2)},
            )
            time.sleep(delay)
    raise RuntimeError("Git retry exhausted")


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
    logger.info(
        "Markdown artifact published",
        extra={"log_type": "llm", "provider": "codex", "task_id": updater.task_id,
               "event": "markdown_artifact_published", "artifact_filename": filename},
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


def _git(
    cwd: Path | None, *args: str, task_id: str, timeout: int = 180, repository: str = "",
) -> str:
    """运行非交互 Git 命令并记录步骤耗时。

    参数：
        cwd: Git 命令的工作目录。
        *args: 传给 Git 的命令和参数。
        task_id: 用于关联日志的任务标识。
        timeout: 命令超时秒数。
        repository: 用于限定凭证作用域的仓库地址。
    返回值：Git 标准输出，去除首尾空白。
    """
    command = "commit" if args[0] == "-c" else args[0]
    context = {"log_type": "business", "task_id": task_id, "git_command": command}
    started = time.monotonic()
    logger.info("Git command started", extra={**context, "event": "git_command_started"})
    status = "failed"
    try:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        git_options = []
        allowed_hosts = {host.strip().lower() for host in env.get("ALLOWED_GIT_HOSTS", "").split(",")}
        remote = urlsplit(repository) if repository else None
        if (
            remote and remote.scheme in {"http", "https"} and remote.hostname in allowed_hosts
            and env.get("FORGE_GIT_USERNAME") and env.get("FORGE_GIT_TOKEN")
        ):
            # 凭证仅提供给允许的仓库主机，辅助程序只响应读取请求。
            helper = (
                '!f() { if [ "$1" = get ]; then '
                'printf "username=%s\\npassword=%s\\n" "$FORGE_GIT_USERNAME" "$FORGE_GIT_TOKEN"; '
                'fi; }; f'
            )
            key = f"credential.{remote.scheme}://{remote.netloc}.helper"
            git_options.extend(("-c", f"{key}=", "-c", f"{key}={helper}"))
        result = subprocess.run(
            ["git", *git_options, *args],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            if token := env.get("FORGE_GIT_TOKEN"):
                detail = detail.replace(token, "[redacted]")
            raise RuntimeError(f"git {command} failed: {detail[-3000:]}")
        status = "completed"
        return result.stdout.strip()
    finally:
        logger.info(
            "Git command ended",
            extra={**context, "event": "git_command_ended", "status": status,
                   "duration_ms": round((time.monotonic() - started) * 1000, 2)},
        )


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
        assert branch is not None and tag is not None
        if branch.startswith("-"):
            raise TaskInputError("Invalid branch name")
        await asyncio.to_thread(git, None, "check-ref-format", "--branch", branch)

        await report_phase("prepare_repository", f"正在同步仓库分支 {branch}")
        await asyncio.to_thread(_clone_repository, repository, branch, tag, workdir, task_id=updater.task_id)
        if cancel_event.is_set():
            raise asyncio.CancelledError
        await report_phase("codex_request", "仓库已就绪，开始执行 Codex 任务")

        result, markdown_paths = await run_codex(
            workdir, instruction, cancel_event,
            session_id=session_id, resume=resume, branch=branch,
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
        if not status:
            await report_phase("publish_results", "正在发布任务结果", notify=False)
            summary = result.text or "Codex 未生成代码变更；仓库保持不变。"
            for path, content in markdown_contents:
                await _add_markdown_artifact(updater, path, content)
            await publish_status_data(
                updater,
                {
                    "type": "MESSAGE",
                    "text": f"{summary}\n\n任务完成，没有需要提交的代码变更",
                    "sessionId": result.session_id,
                },
                state=TaskState.TASK_STATE_COMPLETED,
            )
            return workdir

        await report_phase("stage_changes", "正在暂存文件变更")
        await asyncio.to_thread(git, workdir, "add", "--all")
        staged = await asyncio.to_thread(git, workdir, "diff", "--cached", "--name-only")
        if not staged:
            await publish_status_data(
                updater,
                {"type": "MESSAGE", "text": "工作区存在变更，但没有可提交的暂存内容"},
                state=TaskState.TASK_STATE_FAILED,
            )
            return workdir

        # 通过单次 git -c 设置提交身份，不修改工作区的持久配置。
        author = os.getenv("GIT_AUTHOR_NAME", "Coding Agent")
        email = os.getenv("GIT_AUTHOR_EMAIL", "coding-agent@example.invalid")
        prefix = os.getenv("GIT_COMMIT_PREFIX", "fix")
        commit_title = re.sub(r"\s+", " ", instruction).strip()[:65] or "fix bug"
        changed_files = staged.splitlines()
        await report_phase(
            "commit_changes", f"正在本地提交 {len(changed_files)} 个变更文件",
            file_count=len(changed_files),
        )
        await asyncio.to_thread(
            git,
            workdir,
            "-c",
            f"user.name={author}",
            "-c",
            f"user.email={email}",
            "commit",
            "-m",
            f"{prefix}: {commit_title}",
        )
        commit_sha = await asyncio.to_thread(git, workdir, "rev-parse", "HEAD")
        # 使用已校验的仓库地址和完整分支引用，避免推送其他引用。
        await report_phase("push_changes", f"正在推送提交到分支 {branch}", commit_sha=commit_sha)
        await asyncio.to_thread(
            _git_with_retry, workdir, "push", repository, f"{commit_sha}:refs/heads/{branch}",
            task_id=updater.task_id, repository=repository,
        )
        await report_phase(
            "publish_results", "提交已推送，正在发布任务结果",
            notify=False, commit_sha=commit_sha,
        )
        summary = result.text or "代码修改已完成，提交已推送。"
        for path, content in markdown_contents:
            await _add_markdown_artifact(updater, path, content)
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
