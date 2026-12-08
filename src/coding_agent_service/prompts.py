"""Codex 任务提示词。"""

from __future__ import annotations

import json
import os


def _format_mcp_tool_guidance(tool_guidance: str) -> str:
    """将发现的 MCP 工具说明追加为可读的使用指引。

    参数：
        tool_guidance: MCP 服务发现的工具说明文本。
    返回值：格式化后的提示词片段；内容为空时返回空字符串。
    """
    if not tool_guidance.strip():
        return ""
    return (
        "\n\nAvailable MCP tools:\n"
        "Use the tools below when they help complete the user's task. Follow each tool's "
        "description and required arguments. Do not claim a tool action succeeded unless "
        "the tool result confirms it.\n"
        f"{tool_guidance.strip()}\n"
    )


def build_coding_prompt(instruction: str, tool_guidance: str = "") -> str:
    """将用户任务包装为故障定位与代码修改任务提示词。

    参数：
        instruction: 用户提供的任务描述。
        tool_guidance: MCP 服务发现的工具说明。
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
        f"{credentials}Bug/task:\n{instruction}{_format_mcp_tool_guidance(tool_guidance)}"
    )


def build_chat_prompt(instruction: str, tool_guidance: str = "") -> str:
    """组合聊天模式的用户提示词和 MCP 工具使用说明。

    参数：
        instruction: 用户提供的聊天提示词。
        tool_guidance: MCP 服务发现的工具说明。
    返回值：包含可选 MCP 工具说明的提示词。
    """
    return f"{instruction}{_format_mcp_tool_guidance(tool_guidance)}"
