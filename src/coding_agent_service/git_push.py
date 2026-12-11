"""负责创建工作分支、提交推送代码并创建 Pull Request。"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import random
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


@contextmanager
def _logged_phase(task_id: str, phase: str, **fields: object) -> Iterator[None]:
    """记录 Git 流程单个阶段的开始、耗时和异常堆栈。

    参数：
        task_id: 关联日志的任务标识。
        phase: 当前执行阶段名称。
        **fields: 阶段相关的上下文日志字段。
    返回值：无；阶段异常会记录后继续向上抛出。
    """
    started = time.monotonic()
    logger.info("Git workflow phase started", extra={"log_type": "business", "event": "git_phase_started",
                "task_id": task_id, "phase": phase, **fields})
    status = "failed"
    try:
        yield
        status = "completed"
    except Exception:
        logger.exception("Git workflow phase failed", extra={"log_type": "exception",
            "event": "git_phase_failed", "task_id": task_id, "phase": phase, **fields})
        raise
    finally:
        logger.info("Git workflow phase ended", extra={"log_type": "business", "event": "git_phase_ended",
            "task_id": task_id, "phase": phase, "status_detail": status,
            "duration_ms": round((time.monotonic() - started) * 1000, 2), **fields})


def _git(cwd: Path | None, *args: str, task_id: str, timeout: int = 180, repository: str = "") -> str:
    """执行 Git 命令并记录操作耗时。

    参数：
        cwd: Git 命令工作目录。
        *args: Git 命令及其参数。
        task_id: 关联日志的任务标识。
        timeout: 命令超时秒数。
        repository: 远端仓库地址，用于限定凭证作用域。
    返回值：Git 标准输出。
    """
    command = "commit" if args[0] == "-c" else args[0]
    context = {"log_type": "business", "task_id": task_id, "git_command": command}
    started = time.monotonic()
    logger.info("Git command started", extra={**context, "event": "git_command_started",
                "workspace": str(cwd) if cwd else None})
    status = "failed"
    try:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        git_options: list[str] = []
        allowed_hosts = {host.strip().lower() for host in env.get("ALLOWED_GIT_HOSTS", "").split(",")}
        remote = urlsplit(repository) if repository else None
        if (remote and remote.scheme in {"http", "https"} and remote.hostname in allowed_hosts
                and env.get("FORGE_GIT_USERNAME") and env.get("FORGE_GIT_TOKEN")):
            helper = ('!f() { if [ "$1" = get ]; then '
                      'printf "username=%s\\npassword=%s\\n" "$FORGE_GIT_USERNAME" "$FORGE_GIT_TOKEN"; '
                      'fi; }; f')
            key = f"credential.{remote.scheme}://{remote.netloc}.helper"
            git_options.extend(("-c", f"{key}=", "-c", f"{key}={helper}"))
        result = subprocess.run(["git", *git_options, *args], cwd=cwd, check=False,
                                capture_output=True, text=True, timeout=timeout, env=env)
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            if token := env.get("FORGE_GIT_TOKEN"):
                detail = detail.replace(token, "[redacted]")
            raise RuntimeError(f"git {command} failed: {detail[-3000:]}")
        status = "completed"
        return result.stdout.strip()
    except Exception:
        logger.exception("Git command failed", extra={**context, "event": "git_command_failed",
                        "workspace": str(cwd) if cwd else None})
        raise
    finally:
        logger.info("Git command ended", extra={**context, "event": "git_command_ended", "status": status,
            "workspace": str(cwd) if cwd else None,
            "duration_ms": round((time.monotonic() - started) * 1000, 2)})


def _git_with_retry(cwd: Path | None, *args: str, task_id: str, timeout: int = 180,
                    repository: str = "", attempts: int = 3) -> str:
    """对 Git 网络瞬时错误进行有限重试。

    参数：
        cwd: Git 命令工作目录。
        *args: Git 命令及参数。
        task_id: 关联日志的任务标识。
        timeout: 单次命令超时秒数。
        repository: 远端仓库地址。
        attempts: 最大尝试次数。
    返回值：Git 标准输出。
    """
    for attempt in range(1, attempts + 1):
        try:
            return _git(cwd, *args, task_id=task_id, timeout=timeout, repository=repository)
        except RuntimeError as exc:
            detail = str(exc).lower()
            transient = any(marker in detail for marker in (
                "gnutls recv error", "connection reset", "connection timed out", "could not resolve host",
                "failed to connect", "remote end hung up", "the tls connection was non-properly terminated"))
            if not transient or attempt == attempts:
                raise
            delay = min(2 ** (attempt - 1) + random.random(), 8)
            logger.warning("Transient Git network error; retrying", extra={"log_type": "business",
                "task_id": task_id, "git_command": args[0], "attempt": attempt,
                "next_attempt": attempt + 1, "retry_delay_seconds": round(delay, 2)})
            time.sleep(delay)
    raise RuntimeError("Git retry exhausted")


def create_feature_branch(workdir: Path, source_branch: str, task_id: str, instruction: str) -> str:
    """从任务指定的起始分支创建任务独立分支。

    参数：
        workdir: 本地仓库目录。
        source_branch: 用于创建功能分支的起始分支。
        task_id: 任务标识，用于保证分支名唯一且可复现。
        instruction: 任务指令，用于生成分支名称。
    返回值：新建的功能分支名称。
    """
    slug = re.sub(r"[^a-z0-9]+", "-", instruction.lower()).strip("-")[:32] or "code-update"
    branch = f"feature/{slug}-{re.sub(r'[^a-zA-Z0-9]', '', task_id)[-8:]}"
    with _logged_phase(task_id, "create_feature_branch", branch=branch, ref=source_branch,
                       workspace=str(workdir)):
        _git(workdir, "checkout", "-B", branch, source_branch, task_id=task_id)
    return branch


def _pull_request_api(repository: str) -> tuple[str, str, str, str, str, tuple[str, str]]:
    """解析仓库对应的代码托管 API 和认证信息。

    参数：
        repository: 远端仓库地址。
    返回值：provider、API 根地址、项目路径、PR/MR endpoint、仓库主机和认证头。
    """
    remote = urlsplit(repository)
    if remote.scheme in {"http", "https", "ssh"} and remote.hostname:
        hostname = remote.hostname
        authority = hostname if remote.port is None else f"{hostname}:{remote.port}"
        path = remote.path.strip("/").removesuffix(".git")
        scheme = remote.scheme
    else:
        scp_match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):([^\s]+)", repository)
        if not scp_match:
            raise RuntimeError("无法从仓库地址解析代码托管项目")
        hostname, path = scp_match.group(1), scp_match.group(2).removesuffix(".git")
        authority = hostname
        scheme = "https"
    parts = path.split("/")
    if len(parts) != 2:
        raise RuntimeError("无法从仓库地址解析 owner/repository")
    provider = os.getenv("FORGE_PROVIDER", "github" if hostname.lower() == "github.com" else "forgejo").lower()
    token = os.getenv("FORGE_GIT_TOKEN") or os.getenv("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("创建 Pull Request 需要配置 FORGE_GIT_TOKEN 或 GITHUB_TOKEN")
    if provider == "github":
        default_api = "https://api.github.com" if hostname.lower() == "github.com" else f"{scheme}://{authority}/api/v3"
        api_root = os.getenv("GITHUB_API_URL", default_api).rstrip("/")
        endpoint = f"{api_root}/repos/{quote(parts[0])}/{quote(parts[1])}/pulls"
        auth_header = ("Authorization", f"Bearer {token}")
    elif provider == "gitlab":
        api_root = os.getenv("GITLAB_API_URL", f"{scheme}://{authority}/api/v4").rstrip("/")
        project = quote("/".join(parts), safe="")
        endpoint = f"{api_root}/projects/{project}/merge_requests"
        auth_header = ("PRIVATE-TOKEN", token)
    elif provider == "forgejo":
        api_root = os.getenv("FORGEJO_API_URL", f"{scheme}://{authority}/api/v1").rstrip("/")
        endpoint = f"{api_root}/repos/{quote(parts[0])}/{quote(parts[1])}/pulls"
        auth_header = ("Authorization", f"token {token}")
    else:
        raise RuntimeError("FORGE_PROVIDER 仅支持 github、gitlab 或 forgejo")
    return provider, api_root, "/".join(parts), endpoint, hostname, auth_header


def _find_existing_pull_request(
    repository: str, branch: str, base_branch: str, task_id: str,
) -> str | None:
    """查找同一来源分支和目标分支的开放 PR/MR。

    参数：
        repository: 远端仓库地址。
        branch: PR/MR 来源分支。
        base_branch: PR/MR 目标分支。
        task_id: 关联日志的任务标识。
    返回值：已存在 PR/MR 的网页地址；未找到时返回 None。
    """
    provider, _api_root, project, endpoint, _hostname, auth_header = _pull_request_api(repository)
    if provider == "gitlab":
        endpoint = endpoint + "?" + urlencode({"state": "opened", "source_branch": branch,
                                                "target_branch": base_branch})
    else:
        endpoint = endpoint + "?" + urlencode({"state": "open"})
    headers = {auth_header[0]: auth_header[1]}
    if provider == "github":
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    request = Request(endpoint, headers=headers, method="GET")
    started = time.monotonic()
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
            candidates = result if isinstance(result, list) else [result]
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                if provider == "gitlab":
                    matches = item.get("source_branch") == branch and item.get("target_branch") == base_branch
                    url = item.get("web_url")
                else:
                    head = item.get("head")
                    base = item.get("base")
                    matches = (isinstance(head, dict) and head.get("ref") == branch
                               and isinstance(base, dict) and base.get("ref") == base_branch)
                    url = item.get("html_url")
                if matches:
                    logger.info("Existing Pull Request found", extra={"log_type": "business",
                        "event": "pull_request_reused", "task_id": task_id, "provider": provider,
                        "branch": branch, "ref": base_branch,
                        "duration_ms": round((time.monotonic() - started) * 1000, 2)})
                    return str(url or "")
            return None
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        logger.error("Pull Request lookup failed", extra={"log_type": "http", "method": "GET",
            "path": urlsplit(endpoint).path, "status": exc.code,
            "duration_ms": round((time.monotonic() - started) * 1000, 2), "task_id": task_id})
        raise RuntimeError(f"{provider} Pull Request lookup failed: HTTP {exc.code}; response={detail}") from exc
    except URLError as exc:
        logger.error("Pull Request lookup failed", extra={"log_type": "http", "method": "GET",
            "path": urlsplit(endpoint).path, "status": 502,
            "duration_ms": round((time.monotonic() - started) * 1000, 2), "task_id": task_id})
        raise RuntimeError(f"{provider} Pull Request lookup failed: {exc}") from exc


def _create_pull_request(repository: str, branch: str, base_branch: str, title: str, task_id: str) -> str:
    """查找并按需创建 GitHub、GitLab 或 Forgejo 代码评审请求。

    参数：
        repository: GitHub 或 GitLab 仓库地址。
        branch: PR 来源分支。
        base_branch: 用户传入的 PR 目标分支。
        title: PR 标题。
        task_id: 关联日志的任务标识。
    返回值：新建 PR 的网页地址。
    """
    provider, _api_root, project, endpoint, _hostname, auth_header = _pull_request_api(repository)
    if provider == "forgejo":
        # Forgejo 仓库可能把旧 owner 路径重定向到新 owner；POST 重定向会被 urllib 改写为 GET。
        repo_endpoint = endpoint.rsplit("/pulls", 1)[0]
        repo_request = Request(repo_endpoint, headers={auth_header[0]: auth_header[1]}, method="GET")
        try:
            with urlopen(repo_request, timeout=30) as response:
                repo_info = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"无法解析 Forgejo 仓库规范路径: {exc}") from exc
        owner = repo_info.get("owner", {}).get("login") if isinstance(repo_info, dict) else None
        repo_name = repo_info.get("name") if isinstance(repo_info, dict) else None
        if not isinstance(owner, str) or not owner or not isinstance(repo_name, str) or not repo_name:
            raise RuntimeError("Forgejo 仓库信息未返回有效 owner/name")
        endpoint = f"{_api_root}/repos/{quote(owner)}/{quote(repo_name)}/pulls"
    existing_url = _find_existing_pull_request(repository, branch, base_branch, task_id)
    if existing_url is not None:
        return existing_url
    token = auth_header[1].split(" ", 1)[-1]
    if provider == "github":
        payload = {"title": title[:256], "head": branch, "base": base_branch,
                   "body": "由 Coding Agent 自动生成。"}
    elif provider == "gitlab":
        payload = {"title": title[:256], "source_branch": branch, "target_branch": base_branch,
                   "description": "由 Coding Agent 自动生成。"}
    else:
        payload = {"title": title[:256], "head": branch, "base": base_branch,
                   "body": "由 Coding Agent 自动生成。"}
    request_headers = {"Content-Type": "application/json", auth_header[0]: auth_header[1]}
    if provider == "github":
        request_headers["Accept"] = "application/vnd.github+json"
        request_headers["X-GitHub-Api-Version"] = "2022-11-28"
    request = Request(endpoint, data=json.dumps(payload).encode("utf-8"), method="POST", headers=request_headers)
    started = time.monotonic()
    status = 500
    try:
        with urlopen(request, timeout=30) as response:
            status = response.status
            result = json.loads(response.read().decode("utf-8"))
            if not isinstance(result, dict):
                # 成功响应应为 PR 对象；部分 Forgejo 实例可能返回列表或空正文。
                result = {}
            logger.info("Pull Request created", extra={"log_type": "http", "method": "POST",
                "path": urlsplit(endpoint).path, "status": response.status,
                "duration_ms": round((time.monotonic() - started) * 1000, 2), "task_id": task_id})
            pr_url = str(result.get("html_url") or result.get("web_url") or "").strip()
            if pr_url:
                return pr_url
            # 部分 Forgejo 部署在创建成功时返回空正文，重新查询取得网页地址。
            existing_url = _find_existing_pull_request(repository, branch, base_branch, task_id)
            if existing_url:
                return existing_url
            raise RuntimeError("Pull Request API succeeded but returned no web URL")
    except Exception as exc:
        status = exc.code if isinstance(exc, HTTPError) else (502 if isinstance(exc, URLError) else status)
        detail = ""
        if isinstance(exc, HTTPError):
            detail = exc.read().decode("utf-8", errors="replace")[:3000]
            if token:
                detail = detail.replace(token, "[redacted]")
        # POST 可能已在服务端成功但响应丢失；重新查询以避免把已创建的 PR 当作失败。
        try:
            existing_url = _find_existing_pull_request(repository, branch, base_branch, task_id)
        except Exception:
            existing_url = None
        if existing_url is not None:
            return existing_url
        request_log = {"method": "POST", "path": urlsplit(endpoint).path, "status": status,
                       "duration_ms": round((time.monotonic() - started) * 1000, 2), "task_id": task_id}
        logger.error("Pull Request API request failed", extra={"log_type": "http", **request_log})
        logger.exception("Pull Request creation failed", extra={"log_type": "exception",
            "event": "pull_request_failed", **request_log,
            "branch": branch, "ref": base_branch, "detail": detail})
        raise RuntimeError(f"{provider} Pull Request creation failed: {exc}; response={detail}") from exc


def commit_push_and_create_pr(workdir: Path, repository: str, branch: str, base_branch: str, title: str,
                              task_id: str, commit_message: str) -> tuple[str, list[str], str]:
    """提交未提交变更，并补齐已有提交的推送及 Pull Request。

    参数：
        workdir: 本地仓库目录。
        repository: 远端仓库地址。
        branch: 推送和 PR 来源分支。
        base_branch: 用户传入的 PR 目标分支。
        title: Pull Request 标题。
        task_id: 关联日志的任务标识。
        commit_message: 已生成的 Git 提交消息。
    返回值：提交 SHA、变更文件名列表和 PR 地址。
    """
    with _logged_phase(task_id, "stage_changes", branch=branch, workspace=str(workdir)):
        _git(workdir, "add", "--all", task_id=task_id)
        staged = _git(workdir, "diff", "--cached", "--name-only", task_id=task_id)
    if staged:
        author = os.getenv("GIT_AUTHOR_NAME", "Coding Agent")
        email = os.getenv("GIT_AUTHOR_EMAIL", "coding-agent@example.invalid")
        with _logged_phase(task_id, "commit_changes", branch=branch, file_count=len(staged.splitlines()),
                           workspace=str(workdir)):
            _git(workdir, "-c", f"user.name={author}", "-c", f"user.email={email}", "commit", "-m",
                 commit_message, task_id=task_id)
    else:
        logger.info("No uncommitted changes; checking for commits that still need publishing",
                    extra={"log_type": "business", "event": "commit_recovery_check",
                           "task_id": task_id, "branch": branch})

    with _logged_phase(task_id, "fetch_base_branch", branch=branch, ref=base_branch):
        _git_with_retry(workdir, "fetch", "--no-tags", "origin",
                        f"+refs/heads/{base_branch}:refs/remotes/origin/{base_branch}",
                        task_id=task_id, repository=repository)
    base_ref = f"refs/remotes/origin/{base_branch}"
    ahead = int(_git(workdir, "rev-list", "--count", f"{base_ref}..HEAD", task_id=task_id))
    if ahead == 0:
        logger.warning("No commits ahead of target branch to publish", extra={"log_type": "business",
                       "event": "nothing_to_publish", "task_id": task_id, "branch": branch,
                       "ref": base_branch})
        return "", [], ""
    commit_sha = _git(workdir, "rev-parse", "HEAD", task_id=task_id)
    # Git 默认会把非 ASCII 路径名转义，关闭 quotePath 以便任务结果直接显示中文文件名。
    changed_files = _git(workdir, "-c", "core.quotePath=false", "diff", "--name-only",
                         f"{base_ref}...HEAD", task_id=task_id).splitlines()
    with _logged_phase(task_id, "push_changes", branch=branch, commit_sha=commit_sha,
                       workspace=str(workdir)):
        _git_with_retry(workdir, "push", "-u", "origin", branch,
                        task_id=task_id, repository=repository)
    with _logged_phase(task_id, "create_pull_request", branch=branch, ref=base_branch):
        pr_url = _create_pull_request(repository, branch, base_branch, title, task_id)
    logger.info("Git changes published", extra={"log_type": "business", "event": "git_changes_published",
                "task_id": task_id, "branch": branch, "ref": base_branch, "commit_sha": commit_sha,
                "file_count": len(changed_files), "detail": pr_url})
    return commit_sha, changed_files, pr_url
