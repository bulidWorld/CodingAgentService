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
        "Investigate and resolve the reported issue in this repository.\n\n"

        "Mandatory diagnostic MCP workflow:\n"

        "If the user provides an automated-test task run ID (task_run_id, run ID, "
        "运行 ID, or equivalent), and the auto-test-service MCP server is available, "
        "you MUST call its get_task_run_status and get_task_run_steps tools before "
        "analyzing the failure or editing code. Pass the supplied numeric ID as "
        "task_run_id to both tools. Use the returned failing step, assertion, HTTP "
        "request/response, and status as evidence to decide whether the business "
        "code or test configuration is wrong. If the tools are unavailable or fail, "
        "state that explicitly and continue only with the evidence available; do "
        "not claim that the run was inspected. Never skip these calls merely because "
        "the user included a textual procedure or an HTTP 200 log line.\n\n"

        "Follow these requirements:\n"

        "1. Inspect the existing source code, execution paths, configuration, "
        "relevant tests, and available logs to identify the root cause.\n"

        "2. If the root cause can be identified with sufficient evidence, "
        "make the smallest complete code change that resolves the issue. "
        "Do not make speculative fixes or unrelated changes.\n"

        "3. If the root cause cannot be determined with the available evidence, "
        "identify what diagnostic information is missing. "
        "When existing logging is insufficient, modify the source code to add "
        "targeted diagnostic logs that will help isolate the issue during "
        "the next reproduction. Do not merely recommend adding logs; "
        "implement the necessary logging changes.\n"

        "4. Diagnostic logs should capture relevant execution context, "
        "input parameters, key state transitions, branch decisions, "
        "external service interactions, and exception details as appropriate. "
        "Reuse the existing logging framework and conventions. "
        "Avoid excessive logging, sensitive information, credentials, "
        "tokens, and unnecessary performance overhead.\n"

        "5. If neither a code fix nor additional diagnostic logging is justified, "
        "explain why and specify the external evidence or runtime information "
        "required to continue the investigation.\n"

        "6. Run focused tests or validation checks when appropriate. "
        "Do not claim that the issue is resolved unless supported by evidence.\n"

        "7. Leave only task-related changes in the working tree for delivery. "
        "After this turn, the service will commit the changes and push the commit "
        "to the requested branch. Leave Git staging, committing, and pushing to the service. "
        "Keep credentials out of source files, commands, logs, and responses.\n\n"

        "In your final response, clearly summarize:\n"
        "- Investigation findings and supporting evidence.\n"
        "- Whether the root cause has been confirmed.\n"
        "- Code fixes or diagnostic logging changes made.\n"
        "- Modified files and validation results.\n"
        "- Remaining uncertainties and required follow-up actions, if any.\n\n"

        f"{credentials}Bug/task:\n{instruction}"
    )


def build_chat_prompt(instruction: str) -> str:
    """聊天模式直接使用用户提供的提示词。"""
    return instruction
