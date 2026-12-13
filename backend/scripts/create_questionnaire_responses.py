"""Idempotent additive migration: run before deploying the 前测问卷 import.

Creates only `questionnaire_responses`; touches no existing table.
Run from backend/:  PYTHONPATH=. ../.venv/bin/python scripts/create_questionnaire_responses.py
"""
import asyncio

from app.db import get_engine
from app.models import QuestionnaireResponse


async def main():
    engine = get_engine()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: QuestionnaireResponse.__table__.create(sync, checkfirst=True))
        print("questionnaire_responses table ready")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
