"""Codex 客户端间共享的数据模型和配置。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class CodexResult:
    """Codex 一轮执行的结果。

    属性：
        session_id: 服务侧会话标识。
        text: Codex 最终回复文本。
    """

    session_id: str
    text: str
