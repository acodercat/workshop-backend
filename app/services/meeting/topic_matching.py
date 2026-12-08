"""A meeting's topics, and finding them in other meetings — from text alone.

A meeting's topics are what its own text says it is about: the topics the
deployment's model analysed (:mod:`app.services.meeting.topics`), when the
user had that done; else the lines of its minutes; else its title and lines
sampled from its transcript. Nothing here waits on a model, so any meeting
can be matched the moment it is asked.

A topic is found in another meeting when one line of that meeting's minutes
says enough of it, with the meeting's title helping — or says it word for
word: that line is the evidence the user is shown. Text is compared as Chinese character pairs
(in one script) and Latin words, so wording and script may differ; a
numbered qualifier — 「第二批」, "phase B", a model code — must not
contradict the topic's, which tells apart rounds of one recurring matter.
"""

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.schemas.meeting import Topic
from app.services.meeting.chinese import has_han, to_script

# The most topics a meeting is matched by.
MAX_TOPICS = 12
# How much of a topic, and of the line evidencing it, is kept.
TOPIC_LENGTH = 120
NOTE_LENGTH = 320
# How many transcript lines a meeting without minutes is sampled from.
TRANSCRIPT_SAMPLES = 32
# The share of a topic's terms a meeting must say: at least two — one term
# is too little to tell — and, of a long topic, four are enough. A line that
# says the whole topic word for word matches whatever its length.
MATCH_THRESHOLD = 0.6
MIN_SHARED_TERMS = 2
ENOUGH_SHARED_TERMS = 4

# Words any meeting says, which tell nothing of what it is about —
# including the names of minutes' own sections.
# Taken out of the text before it is cut into terms, so the pairs either
# side of one (「次会」 of 「本次会议」) are not counted either.
_STOP_WORDS = tuple(
    "会议 讨论 问题 本次 我们 今天 相关 进行 工作 情况 关于 有关 方面 目前 需要 已经 可以"
    " 这个 一个 概要 摘要 总结 纪要 决议 待办 议题 背景 结论".split()
)
_STOP_LATIN = frozenset(
    "meeting meetings minutes the and for with this that about from into".split()
)
_HAN_RUN = re.compile(r"[\u3400-\u9fff]+")
_WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# A section's numbering at a line's start — 「1.」, 「2、」, 「(三)」.
_NUMBERING = re.compile(
    r"(?:^|(?<=[\s。！？；;!?]))[(（]?[0-9一二三四五六七八九十]{1,3}[)）]?[.、．)）](?!\d)\s*"
)
_SENTENCE_END = re.compile(r"[\n。！？；;!?]+|\.\s+(?=[A-Z])")
_MARKERS = re.compile(r"^\s*(?:[-*+>•|]\s*)+")
# How minutes open a statement — 「本次會議討論」, 「會議確認了」 — which
# would otherwise open the matter named after it.
_LEAD_IN = re.compile(
    r"^(?:本次|這次|这次|今天)?(?:會議|会议)?(?:主要)?"
    r"(?:討論|讨论|確認|确认|決定|决定|商討|商讨)了?(?:關於|关于)?[:：]?\s*"
)
# A title Meeting gives a meeting nobody named: 「會議_20261207」.
_UNNAMED = re.compile(r"^(?:會議|会议|meeting)[_\s-]*(?:hkgai[_\s-]*)?\d", re.IGNORECASE)
_QUALIFIER = re.compile(
    r"第[一二三四五六七八九十百\d]+[批期届轮]|(?:phase|batch)\s*[a-z\d]+"
    r"|(?:设备|机型|型号)\s*[a-z\d]+|\b[a-z]+-\d[a-z\d-]*\b"
)


@dataclass(frozen=True)
class TopicSeed:
    """One topic a meeting is matched by, and the text it came from."""

    title: str
    note: str


@dataclass(frozen=True)
class TopicHit:
    """A topic found in another meeting, and the line of it that says so."""

    topic: str
    note: str


def identify_topics(
    analysis: Sequence[Topic], minutes: str, title: str, transcript: Sequence[str]
) -> list[TopicSeed]:
    """The meeting's topics, from the first of its texts that gives any:
    the analysed topics, the lines of its minutes, or its title and a sample
    of its transcript. At most :data:`MAX_TOPICS`, each saying something
    besides words any meeting says."""
    seeds: dict[str, TopicSeed] = {}

    def add(label: str, note: str) -> None:
        label = _LEAD_IN.sub("", label.strip())[:TOPIC_LENGTH]
        if label and label not in seeds and _terms(label):
            seeds[label] = TopicSeed(title=label, note=note.strip()[:NOTE_LENGTH])

    for topic in analysis:
        add(topic.title, topic.summary or topic.title)
    if not seeds:
        for line in topic_lines(minutes):
            add(line, line)
    if not seeds:
        if not _UNNAMED.match(title):
            add(title, title)
        step = max(1, -(-len(transcript) // TRANSCRIPT_SAMPLES))
        for text in transcript[::step]:
            for line in topic_lines(text):
                add(line, line)
    return list(seeds.values())[:MAX_TOPICS]


def match_topics(seeds: Iterable[TopicSeed], title: str, summary: str) -> list[TopicHit]:
    """The topics a meeting titled ``title`` with minutes ``summary`` is
    about, each with the line of it that says most of the topic."""
    lines = [*topic_lines(summary), title]
    title_terms = _terms(title)
    hits: list[TopicHit] = []
    for seed in seeds:
        wanted = _terms(seed.title)
        required = _qualifiers(seed.title)
        if not wanted or _contradicts(required, title):
            continue
        verbatim = _normalized(seed.title)
        best: tuple[float, str] | None = None
        for line in lines:
            if _contradicts(required, line) or not required <= _qualifiers(f"{title} {line}"):
                continue
            in_line = wanted & _terms(line)
            # The line itself must say some of it: a line that only sits
            # in a meeting whose title matches is no evidence.
            if not in_line:
                continue
            shared = in_line | (wanted & title_terms)
            says_it_all = verbatim in _normalized(line)
            if not says_it_all and len(shared) < _needed(len(wanted)):
                continue
            score = len(shared) / len(wanted) + len(in_line) / len(wanted) + says_it_all
            if best is None or score > best[0]:
                best = (score, line)
        if best is not None:
            hits.append(TopicHit(topic=seed.title, note=best[1][:NOTE_LENGTH]))
    return hits


def _needed(wanted: int) -> int:
    """How many of a topic's ``wanted`` terms a meeting must say, when no
    line says it word for word."""
    share = math.ceil(wanted * MATCH_THRESHOLD)
    return min(wanted, max(MIN_SHARED_TERMS, min(share, ENOUGH_SHARED_TERMS)))


def topic_lines(text: str) -> list[str]:
    """``text`` as the statements it makes: split at sentence ends and
    section numbering, without list markers or emphasis. Headings are left
    out — they name a section, not what the meeting said."""
    statements: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or _is_bold_label(line) or set(line) <= set("|-: "):
            continue
        for part in _SENTENCE_END.split(_NUMBERING.sub("\n", line)):
            statement = _MARKERS.sub("", part).replace("**", "").replace("|", " ").strip()
            if len(statement) >= 3:
                statements.append(statement)
    return statements


def _is_bold_label(line: str) -> bool:
    """A line that is a label in bold and nothing else: a heading in
    minutes written without Markdown ones."""
    return line.startswith("**") and line.rstrip("：: ").endswith("**")


def _normalized(text: str) -> str:
    """``text`` in one script and case, so wording in either matches."""
    return (to_script(text, "sc") if has_han(text) else text).casefold()


def _terms(text: str) -> set[str]:
    """What ``text`` says, as comparable terms: the pairs of adjacent
    Chinese characters and the Latin words, less what any meeting says."""
    normalized = _normalized(text)
    for word in _STOP_WORDS:
        normalized = normalized.replace(word, " ")
    terms = {run[i : i + 2] for run in _HAN_RUN.findall(normalized) for i in range(len(run) - 1)}
    terms.update(
        word
        for word in _WORD.findall(normalized)
        if len(word) > 1 and not word.isdigit() and word not in _STOP_LATIN
    )
    return terms


def _qualifiers(text: str) -> set[str]:
    return {re.sub(r"\s", "", match) for match in _QUALIFIER.findall(_normalized(text))}


def _qualifier_kind(qualifier: str) -> str:
    """What a qualifier counts — 批, 期, phase, a model code's prefix — so
    only those of one kind are compared."""
    if qualifier.startswith("第"):
        return qualifier[-1]
    kind = re.match(r"phase|batch|设备|机型|型号|[a-z]+-", qualifier)
    return kind.group() if kind else qualifier


def _contradicts(required: set[str], text: str) -> bool:
    """Whether ``text`` names another of a kind ``required`` names: the
    second batch where the topic is the first."""
    found = _qualifiers(text)
    for qualifier in required:
        same_kind = {
            other for other in found if _qualifier_kind(other) == _qualifier_kind(qualifier)
        }
        if same_kind and qualifier not in same_kind:
            return True
    return False
