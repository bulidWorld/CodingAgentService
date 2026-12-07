"""按服务会话标识缓存已启动的 Codex SDK 客户端。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from openai_codex import AsyncCodex, CodexConfig

_instances: dict[str, tuple[Path, AsyncCodex]] = {}
_instances_lock = asyncio.Lock()


async def get_codex_instance(session_id: str, workdir: Path) -> AsyncCodex:
    """获取指定会话的 Codex 客户端；首次使用时创建并启动。

    参数：
        session_id: 服务侧 Codex 会话标识。
        workdir: Codex 客户端绑定的工作目录。
    返回值：已进入异步上下文并可复用的 Codex 客户端。
    """
    resolved_workdir = workdir.resolve()
    async with _instances_lock:
        cached = _instances.get(session_id)
        if cached is not None:
            cached_workdir, codex = cached
            if cached_workdir != resolved_workdir:
                raise ValueError("同一 Codex sessionId 不能绑定不同工作目录")
            return codex

        codex_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").resolve()
        codex_env = {
            "CODEX_HOME": str(codex_home),
            "FORGE_GIT_USERNAME": "",
            "FORGE_GIT_TOKEN": "",
        }
        codex = AsyncCodex(CodexConfig(cwd=str(resolved_workdir), env=codex_env))
        await codex.__aenter__()
        _instances[session_id] = (resolved_workdir, codex)
        return codex


async def close_codex_instances() -> None:
    """关闭服务进程内缓存的所有 Codex 客户端。

    参数：无。
    返回值：无。
    """
    async with _instances_lock:
        instances = list(_instances.values())
        _instances.clear()
    for _workdir, codex in instances:
        await codex.__aexit__(None, None, None)
