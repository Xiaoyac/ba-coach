"""Import the R4 前测 questionnaire (问卷星 按文本 xlsx export) into questionnaire_responses.

Previews by default: parses the file, compares it with the database and
prints what would be inserted or updated, and which 研究编号 no account has
yet. Nothing is written without --write. Re-running is safe: rows are matched
on (instrument, 研究编号) and only changed ones are updated.

Name, phone and IP columns in the export are never read into the database,
and this script prints 研究编号 and counts only.

Run from backend/ against the database in the current settings:
    PYTHONPATH=. ../.venv/bin/python scripts/import_questionnaire_r4.py PATH.xlsx            # preview
    PYTHONPATH=. ../.venv/bin/python scripts/import_questionnaire_r4.py PATH.xlsx --write    # write
"""
import argparse
import asyncio
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import get_engine
from app.questionnaires import import_responses, parse_r4, read_xlsx_rows


def _ids(values, limit=80):
    shown = ", ".join(values[:limit])
    return shown + (f" …（另 {len(values) - limit} 个）" if len(values) > limit else "")


async def run(path: Path, write: bool) -> int:
    parsed = parse_r4(read_xlsx_rows(path))
    print(f"文件：{path.name}，有效答卷 {len(parsed.responses)} 份")
    for problem in parsed.problems:
        print(f"  跳过：{problem}")
    failed = [r.research_id for r in parsed.responses if r.scores.get("attention_checks_passed") is False]
    if failed:
        print(f"  注意力检查未通过（仍会导入，教练会被告知可信度较低）：{_ids(failed)}")

    engine = get_engine()
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            if not write and engine.dialect.name == "mysql":
                await db.execute(text("SET SESSION TRANSACTION READ ONLY"))
            report = await import_responses(db, parsed.responses, write=write)
            if write:
                await db.commit()
            else:
                await db.rollback()
    finally:
        await engine.dispose()

    verb = "已" if write else "将"
    print(f"{verb}新增 {len(report.inserted)} 份，{verb}更新 {len(report.updated)} 份，无变化 {len(report.unchanged)} 份")
    if report.updated:
        print(f"  更新的研究编号：{_ids(report.updated)}")
    print(f"已对应到账号 {len(report.linked)} 份；暂无账号使用的研究编号 {len(report.unlinked)} 个"
          "（导入后先保留，管理员给账号填上同一研究编号后自动对应）")
    if report.unlinked:
        print(f"  暂无账号：{_ids(report.unlinked)}")
    if not write:
        print("这是预览，没有写入任何数据。确认无误后加 --write 再运行一次。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", type=Path, help="问卷星「按文本」导出的 R4 前测 xlsx")
    parser.add_argument("--write", action="store_true", help="真正写入；不加时只预览")
    args = parser.parse_args()
    if not args.path.is_file():
        print(f"找不到文件：{args.path}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(run(args.path, args.write))
    except ValueError as error:
        print(f"无法导入：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
