"""One-time backfill of the OFFICIAL skills' picker copy in every UI locale.

The skills page shows a name and a one-line description. Before this, only
the names were localized and only into zh-CN / en-US; the description was
the bundle's own trigger text — what the worker shows the model — half of it
English and written for the model rather than for a reader. This writes the
names (``display_name`` / ``display_name_i18n``) and short picker copy
(``description_i18n``) in zh-CN, zh-HK and en-US. ``description`` itself is
left alone.

Going forward, a bundle's ``SKILL.md`` ``metadata.display_name`` and
``metadata.description`` maps are the canonical path — adding a NEW skill's
copy here is the wrong place.

Reuses :mod:`app.services.localized_text`, so the stored values match what
an upload would produce. Idempotent: re-running sets the same values and
reports nothing to change. Dry-run by default; pass ``--apply`` to write.

    uv run python -m scripts.archive.backfill_official_skill_copy           # preview
    uv run python -m scripts.archive.backfill_official_skill_copy --apply   # commit
"""

from __future__ import annotations

import argparse
import asyncio
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.skill import Skill, SkillOrigin
from app.services import localized_text


class _Copy(NamedTuple):
    name: dict[str, str]
    description: dict[str, str]


def _copy(names: tuple[str, str, str], descriptions: tuple[str, str, str]) -> _Copy:
    """Both fields as ``(zh-CN, zh-HK, en-US)``."""
    locales = ("zh-CN", "zh-HK", "en-US")
    return _Copy(
        dict(zip(locales, names, strict=True)), dict(zip(locales, descriptions, strict=True))
    )


# Keyed by the skill's ``name`` (slug).
OFFICIAL_SKILL_COPY: dict[str, _Copy] = {
    "ad-copywriter": _copy(
        ("广告创意文案", "廣告創意文案", "Ad Copywriter"),
        (
            "为广告投放写标题、正文与完整方案，并按平台规范迭代优化。",
            "為廣告投放撰寫標題、正文與完整方案，並按平台規範反覆優化。",
            "Headlines, body copy and full ad plans, refined to each platform's rules.",
        ),
    ),
    "briefing": _copy(
        ("简报", "簡報", "Briefing"),
        (
            "把多份材料压缩成一页简报，突出结论、变化、风险与待决事项。",
            "把多份資料濃縮成一頁簡報，突出結論、變化、風險與待決事項。",
            "Condense many sources into a one-page brief: conclusions, changes, risks, decisions.",
        ),
    ),
    "business-email": _copy(
        ("商务邮件", "商務電郵", "Business Email"),
        (
            "起草、回复或润色商务邮件，讲清目的、行动、负责人与期限。",
            "起草、回覆或潤飾商務電郵，講清目的、行動、負責人與期限。",
            "Draft, reply to or polish business emails with a clear ask, owner and deadline.",
        ),
    ),
    "business-reporting": _copy(
        ("经营数据报告", "營運數據報告", "Business Reporting"),
        (
            "把 Excel、CSV 明细整理成口径清楚的经营报告，标出趋势与异常。",
            "把 Excel、CSV 明細整理成口徑清晰的營運報告，標出趨勢與異常。",
            "Turn Excel or CSV detail into business reports with clear metrics, trends and anomalies.",
        ),
    ),
    "cad-modeling": _copy(
        ("参数化 CAD 建模", "參數化 CAD 建模", "Parametric CAD Modeling"),
        (
            "按尺寸与约束生成可修改的参数化 3D 模型。",
            "按尺寸與約束生成可修改的參數化 3D 模型。",
            "Editable parametric 3D models built from your dimensions and constraints.",
        ),
    ),
    "canvas-design": _copy(
        ("画布设计", "畫布設計", "Canvas Design"),
        (
            "按设计理念创作海报与视觉作品，输出 PNG 或 PDF。",
            "按設計理念創作海報與視覺作品，輸出 PNG 或 PDF。",
            "Posters and visual pieces from a design concept, as PNG or PDF.",
        ),
    ),
    "contract-review": _copy(
        ("合同审查（香港法）", "合約審閱（香港法）", "Contract Review (Hong Kong Law)"),
        (
            "以香港法律为框架逐条审查合同，标出风险、遗漏与修改建议。",
            "以香港法律為框架逐條審閱合約，標出風險、遺漏與修改建議。",
            "Clause-by-clause contract review under Hong Kong law: risks, gaps and redlines.",
        ),
    ),
    "copy-editor": _copy(
        ("文案编辑", "文案編輯", "Copy Editor"),
        (
            "从清晰度、语气、证据等七个方面逐轮打磨营销文案。",
            "從清晰度、語氣、證據等七個方面逐輪打磨營銷文案。",
            "Seven editing passes — clarity, tone, proof and more — to sharpen marketing copy.",
        ),
    ),
    "data-analysis": _copy(
        ("数据分析", "數據分析", "Data Analysis"),
        (
            "上传表格即做数据画像、清洗诊断与统计分析，生成图表与结论。",
            "上載表格即做數據概覽、清理診斷與統計分析，生成圖表與結論。",
            "Upload a spreadsheet for profiling, cleaning checks, statistics, charts and findings.",
        ),
    ),
    "deep-research": _copy(
        ("深度研究", "深度研究", "Deep Research"),
        (
            "拆解复杂问题，多方检索、交叉核验，写成带引用的研究报告。",
            "拆解複雜問題，多方搜尋、交叉核實，寫成附引用的研究報告。",
            "Break down a hard question, search widely, cross-check, and write a cited report.",
        ),
    ),
    "doc-coauthoring": _copy(
        ("文档协作撰写", "文件協作撰寫", "Doc Co-authoring"),
        (
            "分阶段陪你写 PRD、提案、技术方案等正式文档。",
            "分階段陪你撰寫 PRD、建議書、技術方案等正式文件。",
            "Co-write PRDs, proposals and technical specs with you, stage by stage.",
        ),
    ),
    "eia-report-assessment": _copy(
        ("环评报告审查", "環評報告審查", "EIA Report Review"),
        (
            "审查环境影响评估报告的完整性、方法与结论，列出问题与修改建议。",
            "審查環境影響評估報告的完整性、方法與結論，列出問題與修改建議。",
            "Review an environmental impact assessment's completeness, methods and conclusions.",
        ),
    ),
    "figure-style": _copy(
        ("科研绘图", "科研繪圖", "Scientific Figures"),
        (
            "让科研图表达到发表标准：配色、字号、标注与可读性。",
            "令科研圖表達到發表水平：配色、字號、標註與可讀性。",
            "Publication-grade scientific figures: colour, type sizes, labels and legibility.",
        ),
    ),
    "fireworks-tech-graph": _copy(
        ("技术图示", "技術圖示", "Technical Diagram"),
        (
            "绘制架构图、流程图、时序图等技术图示。",
            "繪製架構圖、流程圖、時序圖等技術圖示。",
            "Architecture, flow, sequence and other technical diagrams.",
        ),
    ),
    "humanizer": _copy(
        ("去 AI 味（英文）", "去 AI 味（英文）", "Humanizer (English)"),
        (
            "去除英文文本里的 AI 写作痕迹，读起来更自然。",
            "去除英文文本中的 AI 寫作痕跡，讀起來更自然。",
            "Remove the tells of AI writing from English text.",
        ),
    ),
    "humanizer-zh": _copy(
        ("去 AI 味（中文）", "去 AI 味（中文）", "Humanizer (Chinese)"),
        (
            "去除中文文本里的 AI 写作痕迹，读起来更自然。",
            "去除中文文本中的 AI 寫作痕跡，讀起來更自然。",
            "Remove the tells of AI writing from Chinese text.",
        ),
    ),
    "indication-dossier": _copy(
        ("适应症研究档案", "適應症研究檔案", "Indication Dossier"),
        (
            "整理一个适应症的疾病背景、治疗现状与在研进展，形成研究档案。",
            "整理一個適應症的疾病背景、治療現況與研發進展，形成研究檔案。",
            "A research dossier on one indication: disease background, care today, pipeline.",
        ),
    ),
    "invoice-organizer": _copy(
        ("票据整理", "單據整理", "Invoice Organizer"),
        (
            "批量识别发票、收据与账单，整理成可对账、可报销的档案。",
            "批量識別發票、收據與賬單，整理成可對賬、可報銷的檔案。",
            "Sort invoices, receipts and bills into records ready for reconciliation and claims.",
        ),
    ),
    "lead-research": _copy(
        ("销售线索研究", "銷售線索研究", "Lead Research"),
        (
            "先厘清理想客户画像，再联网找出目标公司与关键决策人。",
            "先釐清理想客戶畫像，再上網找出目標公司與關鍵決策人。",
            "Define your ideal customer, then find target companies and decision-makers online.",
        ),
    ),
    "legal-risk-assessment": _copy(
        ("法律风险评估", "法律風險評估", "Legal Risk Assessment"),
        (
            "按严重程度与可能性评估并分级法律风险，给出应对建议。",
            "按嚴重程度與可能性評估並分級法律風險，提出應對建議。",
            "Assess and grade legal risks by severity and likelihood, with mitigations.",
        ),
    ),
    "literature-review": _copy(
        ("文献综述", "文獻綜述", "Literature Review"),
        (
            "检索、核实并综合学术文献，写成带引用的综述。",
            "搜尋、核實並綜合學術文獻，寫成附引用的綜述。",
            "Find, verify and synthesise scholarly literature into a cited review.",
        ),
    ),
    "market-research": _copy(
        ("市场调研", "市場調研", "Market Research"),
        (
            "研究市场规模、竞争格局、客户需求与行业趋势，结论有据可查。",
            "研究市場規模、競爭格局、客戶需求與行業趨勢，結論有據可查。",
            "Market size, competition, customer needs and trends, with a source for every claim.",
        ),
    ),
    "mcp-builder": _copy(
        ("构建 MCP", "構建 MCP", "MCP Builder"),
        (
            "设计并实现 MCP 服务器，让智能体接入外部服务。",
            "設計並實現 MCP 伺服器，讓智能體接入外部服務。",
            "Design and build MCP servers that connect agents to outside services.",
        ),
    ),
    "meeting-analyzer": _copy(
        ("会议分析", "會議分析", "Meeting Analyzer"),
        (
            "从会议记录中提炼决议、待办与负责人，输出结构化纪要。",
            "從會議記錄中提煉決議、待辦與負責人，輸出結構化紀要。",
            "Pull decisions, action items and owners out of meeting notes.",
        ),
    ),
    "product-marketing-copywriter": _copy(
        ("产品营销文案", "產品營銷文案", "Product Marketing Copywriter"),
        (
            "撰写高转化的产品页、落地页与发布文案。",
            "撰寫高轉化的產品頁、登陸頁與發佈文案。",
            "High-converting product pages, landing pages and launch copy.",
        ),
    ),
    "research-writer": _copy(
        ("研究写作", "研究寫作", "Research Writer"),
        (
            "从查资料、补引用到搭大纲、逐节打磨，支持研究写作。",
            "從搜集資料、補引用到搭大綱、逐節打磨，支援研究寫作。",
            "Research writing support: sources, citations, outline and section-by-section feedback.",
        ),
    ),
    "seo-analyzer": _copy(
        ("SEO 审计", "SEO 審核", "SEO Audit"),
        (
            "诊断网站 SEO，覆盖技术审计与页面内容，给出可执行建议。",
            "診斷網站 SEO，涵蓋技術審核與頁面內容，提出可執行建議。",
            "Technical and on-page SEO audits with fixes you can act on.",
        ),
    ),
    "sop-writer": _copy(
        ("SOP 文档撰写", "SOP 文件撰寫", "SOP Writer"),
        (
            "把业务流程写成 SOP：流程图、RACI 分工、操作步骤与异常处理。",
            "把業務流程寫成 SOP：流程圖、RACI 分工、操作步驟與異常處理。",
            "Turn a process into an SOP: flowchart, RACI, steps and exception handling.",
        ),
    ),
    "tailored-resume-generator": _copy(
        ("简历定制", "履歷定制", "Tailored Resume"),
        (
            "对照职位描述，生成有针对性的简历。",
            "對照職位描述，生成有針對性的履歷。",
            "A resume tailored to a specific job description.",
        ),
    ),
    "task-alignment": _copy(
        ("任务对齐", "任務對齊", "Task Alignment"),
        (
            "把模糊需求整理成任务契约：目标、范围、交付物、负责人与验收标准。",
            "把模糊需求整理成任務契約：目標、範圍、交付物、負責人與驗收標準。",
            "Turn a vague ask into a clear brief: goal, scope, deliverables, owner, acceptance.",
        ),
    ),
    "tencent-meeting": _copy(
        ("腾讯会议", "騰訊會議", "Tencent Meeting"),
        (
            "通过腾讯会议官方命令行查看、创建与管理会议。",
            "透過騰訊會議官方命令列查看、建立與管理會議。",
            "View, create and manage meetings through Tencent Meeting's official CLI.",
        ),
    ),
    "weekly-report": _copy(
        ("周报与工作总结", "週報與工作總結", "Weekly Reports"),
        (
            "把零散进展整理成面向团队或管理者的周报、月报与工作总结。",
            "把零散進展整理成面向團隊或管理層的週報、月報與工作總結。",
            "Turn scattered progress into weekly, monthly or project reports.",
        ),
    ),
}


async def _backfill(db: AsyncSession, *, apply: bool) -> None:
    rows = {
        skill.name: skill
        for skill in (
            await db.scalars(select(Skill).where(Skill.origin == SkillOrigin.OFFICIAL))
        ).all()
    }

    changed = 0
    for slug, copy in OFFICIAL_SKILL_COPY.items():
        skill = rows.get(slug)
        if skill is None:
            print(f"  skip  {slug!r} — no OFFICIAL skill with this name")
            continue
        # 128 / 1024: the bundle parser's caps on the same fields.
        display_name, display_name_i18n = localized_text.parse(copy.name, slug, max_chars=128)
        description_i18n = localized_text.clean_map(copy.description, max_chars=1024)
        target = (display_name, display_name_i18n, description_i18n)
        if (skill.display_name, skill.display_name_i18n, skill.description_i18n) == target:
            continue
        print(f"  set   {slug!r} → {display_name_i18n}")
        print(f"        {description_i18n}")
        skill.display_name, skill.display_name_i18n, skill.description_i18n = target
        changed += 1

    if apply:
        await db.commit()
        print(f"\n✅ committed {changed} skill(s)")
    else:
        await db.rollback()
        print(f"\n(dry-run) {changed} skill(s) would change — pass --apply to write")


async def main(args: argparse.Namespace) -> int:
    async with AsyncSessionLocal() as db:
        await _backfill(db, apply=args.apply)
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the changes (default: dry-run preview only).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(_parse_args())))
