"""R4 前测 import: parsing, scoring, idempotent import, the coach's 用户档案 and the admin tab."""
import asyncio

import pytest
from sqlalchemy import select

from app.models import QuestionnaireResponse, UserAccount
from app.questionnaires import (
    R4_COLUMNS, R4_HEADER_CHECKS, _PA_PAIRS, import_responses, load_questionnaire_context,
    parse_answer, parse_r4, read_xlsx_rows, research_key,
)
from test_admin_accounts import admin_headers  # noqa: F401
from test_daily_measurement_1018 import account_id


def header():
    cells = [f"说明—第{i}题" for i in range(R4_COLUMNS)]
    for column, fragment in R4_HEADER_CHECKS.items():
        cells[column] = f"说明—{fragment}"
    for days, _ in _PA_PAIRS:
        cells[days] = f"{cells[days]}(一周几天)"
        cells[days + 1] = f"说明—{R4_HEADER_CHECKS[days]}(每天的时长(以分钟为单位))"
    cells[23] = "请回顾过去一周…—安心的"
    cells[62] = "请仔细阅读…—1.即使有事情要做，我还是在床上待了太久。"
    return cells


def row(number, rid, **override):
    cells = [None] * R4_COLUMNS
    cells[:10] = [number, "2026/11/10 16:08:38", "483秒", "微信", "N/A", "1.2.3.4(浙江)", "253",
                  "张三", "13800000000", rid]
    cells[10], cells[11] = "7", "较差"
    for column in range(12, 19):
        cells[column] = "2=超过一半或以上的天数"          # GAD-7 → 14
    cells[19:23] = ["3=经常", "1=偶尔", "1=偶尔", "3=经常"]  # PSS-4 → 3+3+3+3 = 12
    for column in range(23, 45):
        cells[column] = "4=有点符合"
    cells[45:51] = ["1=有时候", "2=少于一半的时间", "1=有时候", "2=少于一半的时间", "1=有时候", "3=超过一半的时间"]
    for column in range(51, 57):
        cells[column] = "3=有时"
    for column in range(57, 62):
        cells[column] = "3=有点不同意"                     # SWLS → 15
    for column in range(62, 87):
        cells[column] = "4=很大程度上符合"
    for column in range(87, 103):
        cells[column] = "4=有些同意"
    cells[100] = "5=非常同意"
    cells[103] = "否"
    for column in range(104, 110):
        cells[column] = "(跳过)"
    for column in range(110, 134):
        cells[column] = "2"
    cells[131:134] = ["6=同意"] * 3
    for column, value in override.items():
        cells[int(column.lstrip("c"))] = value
    return cells


def test_research_key_and_answer_cells():
    assert research_key("088") == research_key("88") == research_key(88) == research_key("88.0") == "88"
    assert research_key(" p001 ") == "P001" and research_key("000") == "0"
    assert parse_answer("2=有时") == (2, "有时")
    assert parse_answer("7") == (7, None) and parse_answer(7.0) == (7, None) and parse_answer("6.5") == (6.5, None)
    assert parse_answer("(跳过)") == (None, "跳过") and parse_answer("否") == (None, "否")
    assert parse_answer(None) == (None, None) and parse_answer("  ") == (None, None)


def test_parse_scores_and_drops_identity_columns():
    result = parse_r4([header(), row(1, "088")])
    assert result.problems == []
    [parsed] = result.responses
    assert parsed.research_id == "088" and parsed.research_key == "88"
    assert parsed.submitted_at.isoformat() == "2026-11-10T08:08:38+00:00"
    # WHO-5 skips the attention item at column 47: 1+2+2+1+3 = 9 → 36.
    assert parsed.scores == {"gad7": 14, "pss4": 12, "who5_percent": 36, "swls": 15,
                             "attention_checks_passed": True}
    flat = repr(parsed.answers)
    assert "张三" not in flat and "13800000000" not in flat and "1.2.3.4" not in flat
    items = {a["column"]: a for a in parsed.answers}
    assert items[23]["item"] == "安心的" and items[62]["item"] == "即使有事情要做，我还是在床上待了太久"
    assert items[104] == {"column": 104, "section": "pa", "item": "工作中重体力劳动（天/周）", "code": None, "label": "跳过"}
    assert items[47]["section"] == items[100]["section"] == "attention_check"


def test_incomplete_scale_has_no_total_and_failed_attention_is_flagged():
    [parsed] = parse_r4([header(), row(1, "120", c12=None, c47="0=从未有过")]).responses
    assert parsed.scores["gad7"] is None and parsed.scores["pss4"] == 12
    assert parsed.scores["attention_checks_passed"] is False


def test_bad_and_duplicate_ids_are_skipped_and_reported():
    result = parse_r4([header(), row(1, "118"), row(2, "0118"), row(3, "1 18"), row(4, None)])
    assert [r.research_id for r in result.responses] == ["118"]
    assert len(result.problems) == 3 and "与序号 1 重复" in result.problems[0]


def test_a_different_questionnaire_layout_is_refused():
    with pytest.raises(ValueError, match="134 列"):
        parse_r4([header()[:-1]])
    wrong = header()
    wrong[12] = "别的题目"
    with pytest.raises(ValueError, match="第 13 列"):
        parse_r4([wrong])


def test_reads_an_xlsx_export(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    for cells in (header(), row(1, "200")):
        workbook.active.append(cells)
    path = tmp_path / "r4.xlsx"
    workbook.save(path)
    assert [r.research_id for r in parse_r4(read_xlsx_rows(path)).responses] == ["200"]


def link(client, admin_headers, username, rid):  # noqa: F811
    url = f"/api/admin/accounts/{account_id(client, admin_headers, username)}/research-id"
    assert client.put(url, headers=admin_headers, json={"research_id": rid}).status_code == 200


def subject_of(db_sessionmaker, username):
    async def find():
        async with db_sessionmaker() as db:
            return await db.scalar(select(UserAccount.profile_uuid).where(UserAccount.username == username))
    return asyncio.run(find())


def run_import(db_sessionmaker, rows, write):
    async def go():
        async with db_sessionmaker() as db:
            report = await import_responses(db, parse_r4(rows).responses, write=write)
            await (db.commit() if write else db.rollback())
            return report
    return asyncio.run(go())


def stored(db_sessionmaker):
    async def go():
        async with db_sessionmaker() as db:
            return (await db.scalars(select(QuestionnaireResponse))).all()
    return asyncio.run(go())


def test_preview_writes_nothing_and_import_is_idempotent(client, register, admin_headers, db_sessionmaker):  # noqa: F811
    register("pretest118")
    link(client, admin_headers, "pretest118", "118")
    rows = [header(), row(1, "118"), row(2, "300")]

    preview = run_import(db_sessionmaker, rows, write=False)
    assert preview.inserted == ["118", "300"] and preview.linked == ["118"] and preview.unlinked == ["300"]
    assert stored(db_sessionmaker) == []

    assert run_import(db_sessionmaker, rows, write=True).inserted == ["118", "300"]
    again = run_import(db_sessionmaker, rows, write=True)
    assert again.inserted == [] and again.updated == [] and again.unchanged == ["118", "300"]

    changed = run_import(db_sessionmaker, [header(), row(1, "118", c10="5"), row(2, "300")], write=True)
    assert changed.updated == ["118"] and len(stored(db_sessionmaker)) == 2


def test_missing_table_costs_only_the_questionnaire_block(register, db_sessionmaker):
    register("pretestnotable")
    subject = subject_of(db_sessionmaker, "pretestnotable")

    async def drop():
        async with db_sessionmaker() as db:
            await db.run_sync(lambda session: QuestionnaireResponse.__table__.drop(session.connection()))
            await db.commit()
    asyncio.run(drop())
    assert asyncio.run(load_questionnaire_context(db_sessionmaker, user_id=subject)) == []


def test_admin_tab_lists_and_shows_answers(client, register, admin_headers, db_sessionmaker):  # noqa: F811
    user = register("pretestadmin")
    link(client, admin_headers, "pretestadmin", "005")
    run_import(db_sessionmaker, [header(), row(1, "300"), row(2, "5"), row(3, "40")], write=True)

    assert client.get("/api/admin/assessments/questionnaires", headers=user).status_code == 403
    page = client.get("/api/admin/assessments/questionnaires", headers=admin_headers).json()
    assert [item["research_id"] for item in page["items"]] == ["5", "40", "300"]
    assert page["total"] == 3 and page["linked"] == 1
    assert page["items"][0]["account"]["username"] == "pretestadmin" and page["items"][1]["account"] is None
    found = client.get("/api/admin/assessments/questionnaires?query=pretestadmin", headers=admin_headers).json()
    assert [item["research_id"] for item in found["items"]] == ["5"]

    detail = client.get(f"/api/admin/assessments/questionnaires/{page['items'][0]['id']}", headers=admin_headers).json()
    assert [s["key"] for s in detail["sections"]][:3] == ["sleep", "gad7", "pss4"]
    assert {s["key"]: s["value"] for s in detail["score_items"]}["swls"] == 15
    assert all(check["passed"] for check in detail["attention_checks"]) and len(detail["attention_checks"]) == 2
    assert client.get("/api/admin/assessments/questionnaires/999999", headers=admin_headers).status_code == 404
