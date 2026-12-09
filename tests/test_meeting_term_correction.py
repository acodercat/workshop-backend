"""Text is corrected by the user's terms: each variant becomes its spelling,
unless correcting by it could be wrong."""

from app.schemas.meeting import CorrectedPart
from app.services.meeting.term_correction import Corrector


def test_a_chinese_variant_becomes_its_spelling() -> None:
    corrector = Corrector([("港科大", ["港可大", "钢科大"])])
    assert corrector.correct("我们在港可大和钢科大开会") == "我们在港科大和港科大开会"


def test_a_latin_variant_matches_whole_words_in_any_case() -> None:
    corrector = Corrector([("HKGAI", ["hk gi"]), ("AI", ["ay eye"])])
    assert corrector.correct("HK  GI and Ay Eye") == "HKGAI and AI"
    # Not inside another word.
    assert corrector.correct("thk gis") == "thk gis"


def test_a_latin_variant_next_to_chinese_is_a_whole_word() -> None:
    corrector = Corrector([("HKGAI", ["HK GI"])])
    assert corrector.correct("这是HK GI的模型") == "这是HKGAI的模型"


def test_the_longer_variant_wins_where_they_overlap() -> None:
    corrector = Corrector([("深度求索", ["深度球"]), ("深度球索", ["深度球所"])])
    assert corrector.correct("深度球所") == "深度球索"


def test_a_variant_that_only_fixes_case_corrects_the_case() -> None:
    corrector = Corrector([("HKGAI", ["hkgai"])])
    assert corrector.correct("hkgai, HKGAI") == "HKGAI, HKGAI"


def test_parts_say_what_was_heard() -> None:
    corrector = Corrector([("HKGAI", ["HK GI"])])
    assert corrector.parts("用 HK GI 写") == [
        CorrectedPart(text="用 "),
        CorrectedPart(text="HKGAI", original="HK GI"),
        CorrectedPart(text=" 写"),
    ]
    # Nothing to correct is one plain run.
    assert corrector.parts("没有") == [CorrectedPart(text="没有")]
    assert corrector.parts("") == []


def test_a_variant_two_terms_claim_corrects_to_neither() -> None:
    corrector = Corrector([("王伟", ["王威"]), ("汪威", ["王威"]), ("李娜", ["李那"])])
    assert corrector.correct("王威和李那") == "王威和李娜"


def test_another_terms_spelling_is_not_corrected() -> None:
    corrector = Corrector([("Java", ["JavaScript"]), ("JavaScript", [])])
    assert corrector.correct("JavaScript") == "JavaScript"


def test_text_already_spelled_right_is_left_alone() -> None:
    # A variant inside a spelling would otherwise correct it again.
    corrector = Corrector([("HKGAI Office", ["Office"]), ("备案表格", ["备案"])])
    assert corrector.correct("HKGAI Office 和 Office") == "HKGAI Office 和 HKGAI Office"
    assert corrector.correct("备案表格和备案") == "备案表格和备案表格"


def test_a_variant_inside_another_terms_spelling_is_left_alone() -> None:
    corrector = Corrector([("香港科大", []), ("科大讯飞", ["科大"])])
    assert corrector.correct("香港科大与科大") == "香港科大与科大讯飞"


def test_a_variant_is_used_as_the_user_wrote_it() -> None:
    # Words that look like meaning — numbers, 无, 未 — are a user's to map.
    corrector = Corrector([("无锡", ["乌西"]), ("未来", ["为来"]), ("第三季", ["第3季"])])
    assert corrector.correct("乌西的为来，第3季") == "无锡的未来，第三季"


def test_without_terms_text_is_unchanged() -> None:
    assert Corrector([]).correct("HK GI") == "HK GI"
