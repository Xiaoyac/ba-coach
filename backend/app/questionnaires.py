"""Imported research questionnaires (the R4 前测) and how they reach the coach.

The 前测 was collected on 问卷星 before participants registered, so a response
is stored against its 研究编号 (`QuestionnaireResponse.research_key`) and joins
an account through `ResearchParticipant` whenever an administrator assigns that
研究编号. Nothing here stores the export's name, phone or IP columns.

Three consumers:
* `parse_r4` turns the 按文本 xlsx export into rows; `import_responses` previews
  or writes them (used by `scripts/import_questionnaire_r4.py`).
* `load_questionnaire_context` renders a linked account's responses into the
  coach's 用户档案 block on every turn (via `clinical_store.load_profile_context`).
* `admin_summary` / `admin_detail` feed the 前测问卷 admin tab.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import QuestionnaireResponse, ResearchParticipant, UserAccount

logger = logging.getLogger(__name__)

R4_INSTRUMENT = "R4-前测"
R4_COLUMNS = 134
BEIJING = ZoneInfo("Asia/Shanghai")
RESEARCH_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")

# (section key, title, first column, last column), in questionnaire order.
R4_SECTIONS: tuple[tuple[str, str, int, int], ...] = (
    ("sleep", "睡眠（过去7天）", 10, 11),
    ("gad7", "焦虑（最近两周，GAD-7）", 12, 18),
    ("pss4", "压力感（过去一个月，PSS-4）", 19, 22),
    ("affect", "过去一周的总体感受", 23, 44),
    ("who5", "幸福感（过去两周，WHO-5）", 45, 50),
    ("loneliness", "孤独感（通常）", 51, 56),
    ("swls", "生活满意度（SWLS）", 57, 61),
    ("ba", "过去一周的行为与回避", 62, 86),
    ("ai", "对人工智能的态度", 87, 102),
    ("pa", "过去7天的身体活动", 103, 130),
    ("pa_intent", "接下来两周的身体活动打算", 131, 133),
)
SECTION_TITLES = {key: title for key, title, _, _ in R4_SECTIONS}
ATTENTION_SECTION = "attention_check"
# Column → the code an attentive respondent must pick ("此题请选择…").
R4_ATTENTION = {47: 1, 100: 5}

# Short labels where the export's own header is a paragraph of instructions.
_PA_PAIRS = (
    (104, "工作中重体力劳动"), (106, "工作中中等强度体力劳动"), (108, "工作中步行至少10分钟"),
    (110, "乘坐交通工具"), (112, "骑自行车至少10分钟"), (114, "出行步行至少10分钟"),
    (116, "重家务劳动"), (118, "中等强度家务劳动"),
    (120, "休闲时重体力活动"), (122, "休闲时中等强度活动"), (124, "休闲时步行至少10分钟"),
)
R4_ITEM_LABELS: dict[int, str] = {
    10: "平均每晚实际睡眠（小时）", 11: "睡眠质量",
    103: "目前在实习或工作",
    **{days: f"{name}（天/周）" for days, name in _PA_PAIRS},
    **{days + 1: f"{name}（分钟/天）" for days, name in _PA_PAIRS},
    126: "工作日非工作时间静坐（小时/天）", 127: "非工作日静坐（小时/天）",
    128: "休闲剧烈运动，每次超过15分钟（次/周）", 129: "休闲中等强度运动（次/周）",
    130: "休闲轻度运动（次/周）",
}

# Header fragments that pin the layout: a re-exported or edited questionnaire
# fails loudly here instead of silently filing answers under the wrong items.
R4_HEADER_CHECKS: dict[int, str] = {
    0: "序号", 1: "提交答卷时间", 7: "姓名", 8: "联系方式", 9: "研究编号",
    10: "睡眠大约多少小时", 11: "睡眠质量", 12: "①感觉紧张", 18: "⑦感觉害怕",
    19: "①感到无法掌控", 22: "④觉得困难堆积如山", 23: "安心的", 44: "感觉肌肉紧张",
    45: "我感觉快乐", 47: "此题请选择", 50: "有趣的事情", 51: "缺少伙伴", 56: "没人关心你",
    57: "接近我的理想", 61: "不会改变", 62: "在床上待了太久", 86: "跟着感觉很糟",
    87: "人工智能", 100: "此题请选择", 102: "监视", 103: "是否在实习或工作",
    **{days: f"({section}.{n})" for section, start in ((1, 104), (2, 110), (3, 116), (4, 120))
       for n, days in enumerate(range(start, start + 6, 2), start=1)
       if not (section == 3 and n == 3)},
    126: "(5.1)", 127: "(5.2)", 128: "a)", 129: "b)", 130: "c)",
    131: "我打算进行", 133: "融入日常生活",
}

# Scale totals computed at import. Only scales whose scoring is standard and
# fully determined by these items; the others keep their raw answers only.
SCORE_LABELS: dict[str, tuple[str, str]] = {
    "gad7": ("焦虑 GAD-7 合计", "0–21，越高越焦虑"),
    "pss4": ("压力感 PSS-4 合计", "0–16，越高压力越大"),
    "who5_percent": ("幸福感 WHO-5 百分制", "0–100，越高越好"),
    "swls": ("生活满意度 SWLS 合计", "5–35，越高越满意"),
}


def research_key(value: object) -> str:
    """The 研究编号 as matched: trimmed, upper-cased, leading zeros ignored."""
    text = str(value if value is not None else "").strip().upper()
    if text.endswith(".0") and text[:-2].isdigit():  # a numeric cell read as float
        text = text[:-2]
    if text.isdigit():
        return text.lstrip("0") or "0"
    return text


def parse_answer(raw: object) -> tuple[int | float | None, str | None]:
    """'2=有时' → (2, '有时'); '7' → (7, None); '(跳过)' → (None, '跳过'); '否' → (None, '否')."""
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, str(raw)
    if isinstance(raw, (int, float)):
        return _number(str(raw)), None
    text = str(raw).strip()
    if not text:
        return None, None
    if text in {"(跳过)", "（跳过）"}:
        return None, "跳过"
    coded = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*=\s*(.+)", text)
    if coded:
        return _number(coded.group(1)), coded.group(2).strip()
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return _number(text), None
    return None, text


def _number(text: str) -> int | float:
    value = float(text)
    return int(value) if value.is_integer() else value


def _item_text(column: int, header: object) -> str:
    if column in R4_ITEM_LABELS:
        return R4_ITEM_LABELS[column]
    text = str(header or "").split("—")[-1].strip()
    return (re.sub(r"^\s*(?:[①-⑳]|[a-z]\)|\d+\s*[\.、．]?)\s*", "", text) or text).rstrip("。")


def _section_for(column: int) -> str | None:
    if column in R4_ATTENTION:
        return ATTENTION_SECTION
    for key, _, first, last in R4_SECTIONS:
        if first <= column <= last:
            return key
    return None


def check_r4_header(header: Sequence[object]) -> None:
    if len(header) != R4_COLUMNS:
        raise ValueError(f"表头应有 {R4_COLUMNS} 列，实际 {len(header)} 列：不是 R4 前测的按文本导出。")
    wrong = [f"第 {i + 1} 列应包含「{fragment}」" for i, fragment in R4_HEADER_CHECKS.items()
             if fragment not in str(header[i] or "")]
    for days, _ in _PA_PAIRS:
        if "一周几天" not in str(header[days] or "") or "分钟" not in str(header[days + 1] or ""):
            wrong.append(f"第 {days + 1}–{days + 2} 列应是「一周几天 / 每天分钟」")
    if wrong:
        raise ValueError("表头与 R4 前测不一致：" + "；".join(wrong[:8]))


def _submitted_at(raw: object) -> datetime | None:
    if isinstance(raw, datetime):
        moment = raw
    else:
        text = str(raw or "").strip()
        moment = None
        for pattern in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M"):
            try:
                moment = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
        if moment is None:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=BEIJING)
    return moment.astimezone(timezone.utc)


def _total(codes: dict[int, Any], columns: Iterable[int], low: int, high: int,
           reverse: Iterable[int] = ()) -> int | None:
    reverse = set(reverse)
    total = 0
    for column in columns:
        code = codes.get(column)
        if not isinstance(code, int) or not low <= code <= high:
            return None
        total += (low + high - code) if column in reverse else code
    return total


def r4_scores(codes: dict[int, Any]) -> dict[str, Any]:
    who5 = _total(codes, (45, 46, 48, 49, 50), 0, 5)
    return {
        "gad7": _total(codes, range(12, 19), 0, 3),
        # PSS-4 items 2 and 3 are positively worded and reverse-scored.
        "pss4": _total(codes, range(19, 23), 0, 4, reverse=(20, 21)),
        "who5_percent": who5 * 4 if who5 is not None else None,
        "swls": _total(codes, range(57, 62), 1, 7),
        "attention_checks_passed": all(codes.get(c) == want for c, want in R4_ATTENTION.items()),
    }


@dataclass
class ParsedResponse:
    row_number: int  # 序号 in the export
    research_id: str
    research_key: str
    submitted_at: datetime | None
    answers: list[dict[str, Any]]
    scores: dict[str, Any]


@dataclass
class ParseResult:
    responses: list[ParsedResponse] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def parse_r4(rows: Sequence[Sequence[object]]) -> ParseResult:
    """The header row first, then one row per respondent, as openpyxl yields them."""
    if not rows:
        raise ValueError("表格是空的。")
    header = list(rows[0])
    check_r4_header(header)
    result = ParseResult()
    seen: dict[str, int] = {}
    for raw in rows[1:]:
        row = list(raw) + [None] * (R4_COLUMNS - len(raw))
        if all(cell in (None, "") for cell in row):
            continue
        number = row[0]
        rid = "" if row[9] is None else str(row[9]).strip()
        if rid.endswith(".0") and rid[:-2].isdigit():
            rid = rid[:-2]
        if not rid or not RESEARCH_ID.fullmatch(rid):
            result.problems.append(f"序号 {number}：研究编号「{rid}」无效，已跳过")
            continue
        key = research_key(rid)
        if key in seen:
            result.problems.append(f"序号 {number}：研究编号 {rid} 与序号 {seen[key]} 重复，已跳过")
            continue
        seen[key] = number
        answers, codes = [], {}
        for column in range(10, R4_COLUMNS):
            code, label = parse_answer(row[column])
            codes[column] = code
            answers.append({"column": column, "section": _section_for(column),
                            "item": _item_text(column, header[column]), "code": code, "label": label})
        result.responses.append(ParsedResponse(
            row_number=number, research_id=rid, research_key=key,
            submitted_at=_submitted_at(row[1]), answers=answers, scores=r4_scores(codes)))
    return result


def read_xlsx_rows(path) -> list[tuple]:
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return list(workbook.worksheets[0].iter_rows(values_only=True))
    finally:
        workbook.close()


@dataclass
class ImportReport:
    inserted: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    linked: list[str] = field(default_factory=list)
    unlinked: list[str] = field(default_factory=list)


async def import_responses(db: AsyncSession, parsed: Sequence[ParsedResponse], *,
                           instrument: str = R4_INSTRUMENT, write: bool) -> ImportReport:
    """Compare with what is stored; when `write`, insert/update (the caller commits)."""
    existing = {row.research_key: row for row in (await db.scalars(
        select(QuestionnaireResponse).where(QuestionnaireResponse.instrument == instrument))).all()}
    assigned = {research_key(rid) for rid in (await db.scalars(select(ResearchParticipant.research_id))).all()}
    report = ImportReport()
    for item in parsed:
        (report.linked if item.research_key in assigned else report.unlinked).append(item.research_id)
        row = existing.get(item.research_key)
        values = {"research_id": item.research_id, "submitted_at": item.submitted_at,
                  "answers": item.answers, "scores": item.scores}
        if row is None:
            report.inserted.append(item.research_id)
            if write:
                db.add(QuestionnaireResponse(instrument=instrument, research_key=item.research_key, **values))
        elif any(getattr(row, name) != value for name, value in values.items()):
            report.updated.append(item.research_id)
            if write:
                for name, value in values.items():
                    setattr(row, name, value)
        else:
            report.unchanged.append(item.research_id)
    if write:
        await db.flush()
    return report


def _shown(answer: dict[str, Any]) -> str:
    if answer.get("label") is not None:
        return str(answer["label"])
    return "未作答" if answer.get("code") is None else str(answer["code"])


def _local_date(moment: datetime | None) -> str:
    if moment is None:
        return "日期未知"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(BEIJING).date().isoformat()


def coach_lines(response: QuestionnaireResponse) -> list[str]:
    """One response as lines of the coach's 用户档案 block."""
    scores = response.scores or {}
    totals = "；".join(f"{SCORE_LABELS[key][0]} {scores[key]}（{SCORE_LABELS[key][1]}）"
                      for key in SCORE_LABELS if scores.get(key) is not None)
    lines = [f"入组前测问卷（{response.instrument}，{_local_date(response.submitted_at)} 本人填写；"
             "是当时的自评，不代表现在的状态，只用于理解背景。不要向用户复述题目、分数或据此下诊断）"
             + (f"：{totals}" if totals else "")]
    if scores.get("attention_checks_passed") is False:
        lines.append("前测问卷的注意力检查题没有答对，这份问卷的答案可信度较低")
    for key, title, _, _ in R4_SECTIONS:
        items = [a for a in response.answers if a.get("section") == key]
        if items:
            lines.append(f"前测·{title}：" + "；".join(f"{a['item']}={_shown(a)}" for a in items))
    return lines


async def load_questionnaire_context(
    sessionmaker: async_sessionmaker[AsyncSession], *, user_id: str
) -> list[str]:
    """The linked account's questionnaire responses for the coach, or [] on any failure.

    Errors are swallowed on purpose: this runs inside the per-turn profile load,
    and a missing table (code deployed before its migration) must cost the coach
    this block only, never the rest of the 用户档案.
    """
    try:
        async with sessionmaker() as db:
            rid = await db.scalar(
                select(ResearchParticipant.research_id)
                .join(UserAccount, UserAccount.id == ResearchParticipant.account_id)
                .where(UserAccount.profile_uuid == user_id))
            if not rid:
                return []
            rows = (await db.scalars(
                select(QuestionnaireResponse)
                .where(QuestionnaireResponse.research_key == research_key(rid))
                .order_by(QuestionnaireResponse.submitted_at.desc(), QuestionnaireResponse.id.desc()))).all()
    except Exception:  # noqa: BLE001
        logger.exception("loading questionnaire context failed for %s", user_id[:8])
        return []
    return [line for row in rows for line in coach_lines(row)]


def admin_summary(response: QuestionnaireResponse, account: dict[str, Any] | None) -> dict[str, Any]:
    return {"id": response.id, "instrument": response.instrument, "research_id": response.research_id,
            "submitted_at": response.submitted_at, "scores": response.scores, "account": account}


def admin_detail(response: QuestionnaireResponse, account: dict[str, Any] | None) -> dict[str, Any]:
    sections = []
    for key, title, _, _ in R4_SECTIONS:
        items = [{"item": a["item"], "code": a.get("code"), "label": a.get("label")}
                 for a in response.answers if a.get("section") == key]
        if items:
            sections.append({"key": key, "title": title, "items": items})
    attention = [{"item": a["item"], "code": a.get("code"), "label": a.get("label"),
                  "passed": a.get("code") == R4_ATTENTION.get(a.get("column"))}
                 for a in response.answers if a.get("section") == ATTENTION_SECTION]
    scores = [{"key": key, "label": label, "range": scale, "value": (response.scores or {}).get(key)}
              for key, (label, scale) in SCORE_LABELS.items()]
    return {**admin_summary(response, account), "sections": sections,
            "attention_checks": attention, "score_items": scores}
