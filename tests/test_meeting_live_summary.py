"""What the model is given to keep a live meeting's running summary."""

import uuid

from app.models.meeting_recording import MeetingRecordingLine
from app.services.meeting.live_summary import summary_instructions, summary_material

_RECORDING = uuid.uuid4()


def _line(seq: int, start_ms: int, text: str) -> MeetingRecordingLine:
    return MeetingRecordingLine(recording_id=_RECORDING, seq=seq, start_ms=start_ms, text=text)


def test_new_captions_come_in_the_order_spoken_with_when() -> None:
    # Stored out of order, as concurrent uploads store them.
    lines = [_line(7, 125_000, "後來"), _line(3, 61_000, "先說")]

    material = summary_material("上一版", lines)

    assert material == {
        "previous_summary": "上一版",
        "new_captions": [
            {"time": "01:01", "text": "先說"},
            {"time": "02:05", "text": "後來"},
        ],
    }


def test_the_first_version_has_nothing_before_it() -> None:
    assert summary_material(None, [])["previous_summary"] == ""


def test_the_summary_is_asked_for_in_its_language_with_its_sections() -> None:
    assert "Simplified Chinese" in summary_instructions("sc")
    assert "'## 要点', '## 目前的结论', '## 待办'" in summary_instructions("sc")
    assert "'- 暂无'" in summary_instructions("sc")
    assert "'## Key points'" in summary_instructions("en")
