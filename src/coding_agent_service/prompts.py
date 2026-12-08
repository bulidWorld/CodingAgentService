"""Codex 任务提示词。"""

from __future__ import annotations

import json
import os


def build_coding_prompt(instruction: str) -> str:
    """将用户任务包装为故障定位与代码修改任务提示词。

    参数：
        instruction: 用户提供的任务描述。
    返回值：包含调查、验证和交付要求的提示词。
    """
    username = os.getenv("FORGE_GIT_USERNAME")
    token = os.getenv("FORGE_GIT_TOKEN")
    credentials = ""
    if username and token:
        credentials = (
            "Forge HTTPS authentication is available if needed for this task. "
            "Use the username and token as Git credentials. "
            "Treat these values as sensitive and omit them from logs, files, and responses.\n"
            f"Username: {json.dumps(username)}\n"
            f"Token: {json.dumps(token)}\n\n"
        )
    return (
        f"{credentials}Bug/task:\n{instruction}"
    )


def build_chat_prompt(instruction: str) -> str:
    """聊天模式直接使用用户提供的提示词。"""
    return instruction
