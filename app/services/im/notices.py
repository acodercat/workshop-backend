"""The short lines the service itself says in a chat.

Not the agent's words: these answer for the service when a message did not
become a turn, or to confirm something the user asked of the service
itself. One language — the chat platforms offered are Chinese-language
apps, and a user record carries no locale to pick another by.
"""

from enum import StrEnum


class Notice(StrEnum):
    """What the service can say. The value is the text sent."""

    CLAIMED = "已连接。现在可以直接在这里给我发消息了。"
    UNCLAIMED = "这个机器人还没有完成连接。请发送连接页面上显示的认领码。"
    NEW_SESSION = "好的，下一条消息会开始一个新会话。"
    QUEUED = "上一个任务还在进行，这条消息已排队，会在它结束后处理。"
    QUEUE_FULL = "排队的消息太多了，请等前面的任务结束后再发。"
    TEXT_ONLY = "目前只支持文字消息。"
    INSUFFICIENT_CREDITS = "积分不足，无法开始这个任务。"
    TOO_MANY_TASKS = "同时进行的任务已达上限，请等其中一个结束后再发。"
    REFUSED = "这条消息没能开始处理，请稍后再试。"
