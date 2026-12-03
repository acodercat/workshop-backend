"""A finished turn as the message sent back to the chat."""

from app.models.session_turn import SessionTurnStatus, TerminationReason
from app.services.im.rendering import DeliveredFile, delivered_file_assets, render_turn

COMPLETE = SessionTurnStatus.COMPLETE


def _text(content: str) -> dict:
    return {"type": "text", "content": content}


def _call(tool: str, call_id: str, args: dict | None = None) -> dict:
    return {"type": "tool_use", "tool_use_id": call_id, "tool": tool, "args": args or {}}


def _result(tool: str, call_id: str, *, files: list | None = None, is_error: bool = False) -> dict:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "tool": tool,
        "output": "",
        "files": files or [],
        "is_error": is_error,
    }


def test_the_answer_is_the_text_after_the_last_tool_call() -> None:
    # What came between calls narrated work the chat did not watch.
    blocks = [
        _text("我先查一下。"),
        _call("web_search", "c1"),
        _result("web_search", "c1"),
        _text("结论是 42。"),
        _text("需要我展开吗？"),
    ]

    assert render_turn(COMPLETE, TerminationReason.COMPLETED, blocks, []) == (
        "结论是 42。\n\n需要我展开吗？"
    )


def test_thinking_is_not_said() -> None:
    blocks = [{"type": "thinking", "content": "嗯……"}, _text("好的。")]

    assert render_turn(COMPLETE, TerminationReason.COMPLETED, blocks, []) == "好的。"


def test_a_question_is_written_out_with_numbered_options() -> None:
    question = {
        "question": "用哪种格式？",
        "header": "格式",
        "options": [
            {"label": "PDF", "description": "便于打印"},
            {"label": "Word", "description": ""},
        ],
        "multi_select": False,
    }
    blocks = [_call("ask_user", "q1", {"questions": [question]}), _result("ask_user", "q1")]

    assert render_turn(COMPLETE, TerminationReason.COMPLETED, blocks, []) == (
        "用哪种格式？\n1. PDF：便于打印\n2. Word"
    )


def test_a_refused_question_is_not_asked() -> None:
    # The agent retried it or moved on; the turn did not end there.
    question = {"question": "？", "options": []}
    blocks = [
        _call("ask_user", "q1", {"questions": [question]}),
        _result("ask_user", "q1", is_error=True),
        _text("我直接做了。"),
    ]

    assert render_turn(COMPLETE, TerminationReason.COMPLETED, blocks, []) == "我直接做了。"


def test_delivered_files_follow_the_answer_as_links() -> None:
    files = [DeliveredFile("报告.pdf", "https://oss.example/r")]

    assert render_turn(COMPLETE, TerminationReason.COMPLETED, [_text("写好了。")], files) == (
        "写好了。\n\n[报告.pdf](https://oss.example/r)\n（链接 7 天内有效）"
    )


def test_only_successful_deliveries_are_delivered_files() -> None:
    asset = {"file_key": "k", "filename": "a.pdf"}
    blocks = [
        _result("deliver_file", "d1", files=[asset]),
        _result("deliver_file", "d2", files=[{"file_key": "x", "filename": "b"}], is_error=True),
        # A preview the agent looked at is not something it handed over.
        _result("read_image", "r1", files=[{"file_key": "y", "filename": "c.png"}]),
    ]

    assert delivered_file_assets(blocks) == [asset]


def test_a_completed_turn_with_nothing_to_say_still_answers() -> None:
    blocks = [_call("run_command", "c1"), _result("run_command", "c1")]

    assert render_turn(COMPLETE, TerminationReason.COMPLETED, blocks, []) == "任务已完成。"


def test_a_failed_turn_says_so_after_what_it_got_to() -> None:
    rendered = render_turn(
        SessionTurnStatus.FAILED, TerminationReason.MODEL_ERROR, [_text("做到一半。")], []
    )

    assert rendered == "做到一半。\n\n任务没能完成，请稍后再试。"


def test_a_turn_recovery_failed_wrote_nothing_and_still_says_so() -> None:
    assert render_turn(SessionTurnStatus.FAILED, TerminationReason.WORKER_LOST, [], []) == (
        "任务没能完成，请稍后再试。"
    )


def test_a_turn_stopped_for_credits_says_why() -> None:
    rendered = render_turn(
        SessionTurnStatus.CANCELLED, TerminationReason.INSUFFICIENT_CREDITS, [], []
    )

    assert rendered == "积分不足，任务已停止。"


def test_a_turn_its_user_stopped_owes_the_chat_nothing() -> None:
    assert (
        render_turn(SessionTurnStatus.CANCELLED, TerminationReason.USER_CANCELLED, [], []) is None
    )
