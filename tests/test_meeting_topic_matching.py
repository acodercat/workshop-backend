"""A meeting's topics come from its own text, and are found in another
meeting by a line of its minutes that says enough of them."""

from app.schemas.meeting import Topic
from app.services.meeting.topic_matching import (
    MAX_TOPICS,
    TopicSeed,
    identify_topics,
    match_topics,
    topic_lines,
)


def _seed(title: str) -> TopicSeed:
    return TopicSeed(title=title, note=title)


def _topic(title: str) -> Topic:
    return Topic(title=title, status="open", summary=f"{title}的討論", points=[])


def test_analysed_topics_come_first() -> None:
    seeds = identify_topics([_topic("計費方案調整")], "- 發佈日期定於十月", "週會", [])
    assert [(seed.title, seed.note) for seed in seeds] == [("計費方案調整", "計費方案調整的討論")]


def test_without_analysis_the_minutes_lines_are_the_topics() -> None:
    minutes = (
        "## 一、會議概要\n1. 確認第三季發佈計劃。2. 預算維持不變\n**決議**\n- 王五準備演示環境"
    )
    titles = [seed.title for seed in identify_topics([], minutes, "週會", [])]
    # Headings name sections, not topics.
    assert titles == ["第三季發佈計劃", "預算維持不變", "王五準備演示環境"]


def test_a_topic_is_named_without_the_minutes_lead_in() -> None:
    [seed] = identify_topics([], "本次會議討論第三季產品發佈計劃。", "週會", [])
    assert (seed.title, seed.note) == ("第三季產品發佈計劃", "本次會議討論第三季產品發佈計劃")


def test_without_minutes_the_title_and_transcript_are_used() -> None:
    seeds = identify_topics([], "", "供應商評審", ["我們看一下供應商報價。"])
    assert [seed.title for seed in seeds] == ["供應商評審", "我們看一下供應商報價"]


def test_an_unnamed_title_is_not_a_topic() -> None:
    assert identify_topics([], "", "會議_20261207", []) == []


def test_topics_are_capped() -> None:
    minutes = "\n".join(f"- 第{i}項採購審批流程" for i in range(30))
    assert len(identify_topics([], minutes, "t", [])) == MAX_TOPICS


def test_a_topic_is_found_by_a_line_across_scripts_and_wording() -> None:
    [hit] = match_topics(
        [_seed("計費方案調整")], "產品週會", "- 發佈會\n- 下季度计费方案的调整计划已确认"
    )
    assert hit.note == "下季度计费方案的调整计划已确认"


def test_english_topics_match_by_word() -> None:
    assert match_topics([_seed("Pricing update")], "Weekly", "Q3 PRICING - update agreed.")


def test_a_topic_barely_touched_is_not_a_match() -> None:
    assert match_topics([_seed("計費方案調整")], "發佈會", "發佈日期與市場方案") == []


def test_a_long_topic_needs_only_some_of_its_words() -> None:
    [hit] = match_topics(
        [_seed("產品發佈日期定於十月十五日")], "市場部週會", "- 第三季产品发布定于十月中旬"
    )
    assert hit.note == "第三季产品发布定于十月中旬"


def test_minutes_boilerplate_alone_is_no_match() -> None:
    seeds = [_seed("本次會議討論招聘進度安排")]
    assert match_topics(seeds, "週會", "- 本次會議討論下週工作安排") == []


def test_a_short_topic_matches_a_line_that_says_it() -> None:
    seeds = identify_topics([_topic("定價")], "", "週會", [])
    [hit] = match_topics(seeds, "產品週會", "- 新版定价下周公布")
    assert hit.note == "新版定价下周公布"
    assert match_topics(seeds, "產品週會", "- 价格下周公布") == []


def test_another_round_of_a_matter_is_not_a_match() -> None:
    seeds = [_seed("第一批設備採購審批")]
    assert match_topics(seeds, "週會", "第二批设备采购审批已通过") == []
    assert match_topics(seeds, "週會", "第一批设备采购审批已通过")


def test_section_names_alone_match_nothing() -> None:
    assert match_topics([_seed("會議概要決議")], "週會", "## 會議概要\n## 決議") == []


def test_lines_split_at_numbering_and_sentences_without_markers() -> None:
    assert topic_lines("1. 甲事項；2、乙事項。\n- **丙事項**\n| 丁事項 | 完成 |\n|---|---|") == [
        "甲事項",
        "乙事項",
        "丙事項",
        "丁事項   完成",
    ]
