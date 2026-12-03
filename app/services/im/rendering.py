"""A finished turn as the message sent back to the chat.

The page shows a turn as it happened — thinking, each tool call, the files
as cards. A chat gets what the turn came to: the answer, the question it
ended on if it asked one, links to the files it delivered, and a line
saying so if it did not finish.

Pure functions over the turn's row and its assistant message's blocks, as
the worker wrote them (``agent_worker/domain/blocks.py``). Signing the
files' links is I/O and happens in the outbox; the links arrive here made.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.models.session_turn import SessionTurnStatus, TerminationReason

# The tools whose blocks mean something to a chat. Their names are axon's
# and the worker's; nothing else here knows a tool.
_ASK_USER_TOOL = "ask_user"
_DELIVER_FILE_TOOL = "deliver_file"

# What ended a turn that did not complete, as the user is told. A reason
# missing here ended a turn the user needs no line about.
_ENDINGS = {
    TerminationReason.INSUFFICIENT_CREDITS: "积分不足，任务已停止。",
    TerminationReason.WORKER_SHUTDOWN: "服务正在重启，任务被中断了，请重新发送。",
    TerminationReason.TIMEOUT: "任务运行超时，已停止。",
}
# How long a file link sent to a chat works. A chat keeps its messages, so
# far longer than a link the page fetches when it is clicked.
FILE_LINK_LIFETIME = timedelta(days=7)

_FAILED = "任务没能完成，请稍后再试。"
_DONE = "任务已完成。"


@dataclass(frozen=True)
class DeliveredFile:
    """A file the turn delivered, and where the user can fetch it."""

    filename: str
    url: str


def delivered_file_assets(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The files the turn handed to the user, as the worker recorded them
    on its successful ``deliver_file`` results."""
    return [
        asset
        for block in blocks
        if block.get("type") == "tool_result"
        and block.get("tool") == _DELIVER_FILE_TOOL
        and not block.get("is_error")
        for asset in block.get("files") or []
    ]


def render_turn(
    status: SessionTurnStatus,
    reason: TerminationReason | None,
    blocks: list[dict[str, Any]],
    files: list[DeliveredFile],
) -> str | None:
    """The Markdown to send for a turn that ended, or ``None`` when the
    chat is owed nothing — a turn its user stopped, having said nothing.

    ``blocks`` is the turn's assistant message; empty when it wrote none.
    """
    parts = [_answer(blocks), _questions(blocks), _file_links(files), _ending(status, reason)]
    said = [part for part in parts if part]
    if said:
        return "\n\n".join(said)
    return _DONE if status is SessionTurnStatus.COMPLETE else None


def _answer(blocks: list[dict[str, Any]]) -> str:
    """What the agent said last: the text after its final tool call. The
    text between calls is narration of work the chat did not watch."""
    closing: list[str] = []
    for block in blocks:
        kind = block.get("type")
        if kind in ("tool_use", "tool_result"):
            closing = []
        elif kind == "text" and (content := (block.get("content") or "").strip()):
            closing.append(content)
    return "\n\n".join(closing)


def _questions(blocks: list[dict[str, Any]]) -> str:
    """The question the turn ended on, written out: the chat has no card
    to pick an option on, so the options are numbered for a reply in
    words. Only a call that succeeded — a refused one was retried or
    abandoned."""
    answered = {
        block.get("tool_use_id")
        for block in blocks
        if block.get("type") == "tool_result" and not block.get("is_error")
    }
    asked = [
        question
        for block in blocks
        if block.get("type") == "tool_use"
        and block.get("tool") == _ASK_USER_TOOL
        and block.get("tool_use_id") in answered
        for question in (block.get("args") or {}).get("questions") or []
    ]
    return "\n\n".join(_question(question) for question in asked)


def _question(question: dict[str, Any]) -> str:
    lines = [str(question.get("question") or "").strip()]
    for number, option in enumerate(question.get("options") or [], start=1):
        label = str(option.get("label") or "").strip()
        description = str(option.get("description") or "").strip()
        lines.append(f"{number}. {label}：{description}" if description else f"{number}. {label}")
    return "\n".join(line for line in lines if line)


def _file_links(files: list[DeliveredFile]) -> str:
    if not files:
        return ""
    links = "\n".join(f"[{file.filename}]({file.url})" for file in files)
    return f"{links}\n（链接 {FILE_LINK_LIFETIME.days} 天内有效）"


def _ending(status: SessionTurnStatus, reason: TerminationReason | None) -> str:
    if status is SessionTurnStatus.COMPLETE:
        return ""
    if reason in _ENDINGS:
        return _ENDINGS[reason]
    return _FAILED if status is SessionTurnStatus.FAILED else ""
