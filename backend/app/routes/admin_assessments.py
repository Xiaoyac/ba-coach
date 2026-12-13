"""Read-only administrator access to daily records; explicit scales and missingness."""
import csv
import io
import logging
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db import get_db
from ..identity import CallerIdentity, require_admin
from ..models import (
    MEASURE_FIELDS, AccountSettings, ActivityLog, AssessmentEntry, DailyMeasurement, QuestionnaireResponse,
    ResearchParticipant, STATUS_COMPLETED, UserAccount,
)
from ..models_business import UserProfile
from ..questionnaires import admin_detail, admin_summary, research_key
from .assessment import _to_out, revision_history
from .daily_measurement import to_out as measurement_out

router = APIRouter(prefix='/admin/assessments', tags=['admin-assessments'], dependencies=[Depends(require_admin)])
logger = logging.getLogger(__name__)
EXPORT_LIMIT = 1000
ADMIN_RECORD_TIME_ZONE = 'Asia/Shanghai'


def _today() -> date:
    """Use the server's Beijing calendar, independently of the browser clock."""
    return datetime.now(ZoneInfo(ADMIN_RECORD_TIME_ZONE)).date()


def _ordinary_users(statement):
    """Accounts without settings have the same ordinary role as auth defaults."""
    return (statement.select_from(UserAccount)
            .outerjoin(AccountSettings, AccountSettings.account_id == UserAccount.id)
            .where(func.coalesce(AccountSettings.role, 'user') == 'user'))


async def _require_record_user(db: AsyncSession, subject_id: str) -> None:
    account_id = await db.scalar(_ordinary_users(select(UserAccount.id)).where(
        UserAccount.profile_uuid == subject_id))
    if account_id is None:
        raise HTTPException(404, '用户不存在或不在普通用户记录列表中。',
                            headers={'Cache-Control': 'no-store'})


def filters(query: str = Query('', max_length=64), start: date | None = None,
            end: date | None = None, scale_version: int | None = Query(None, ge=1, le=2)):
    if start and end and start > end:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    clauses = [AssessmentEntry.status == STATUS_COMPLETED]
    if query.strip():
        needle = query.strip()
        clauses.append(or_(UserAccount.username.contains(needle, autoescape=True),
            UserProfile.nickname.contains(needle, autoescape=True),
            AssessmentEntry.subject_id.contains(needle, autoescape=True)))
    if start:
        clauses.append(AssessmentEntry.recorded_on >= start)
    if end:
        clauses.append(AssessmentEntry.recorded_on <= end)
    if scale_version:
        clauses.append(AssessmentEntry.scale_version == scale_version)
    return clauses


def joined(statement):
    return (statement.select_from(AssessmentEntry)
            .outerjoin(UserAccount, UserAccount.profile_uuid == AssessmentEntry.subject_id)
            .outerjoin(UserProfile, UserProfile.uuid == UserAccount.profile_uuid)
            .outerjoin(ResearchParticipant, ResearchParticipant.account_id == UserAccount.id))


def records(clauses):
    return joined(select(AssessmentEntry, UserAccount.username, UserProfile.nickname,
                         ResearchParticipant.research_id)).where(*clauses).options(selectinload(AssessmentEntry.activities)).order_by(AssessmentEntry.recorded_on.desc(), AssessmentEntry.id.desc())


def item(row):
    entry, username, nickname, research_id = row
    return {'subject_id': entry.subject_id, 'username': username,
            'nickname': nickname, 'research_id': research_id,
            'record': _to_out(entry)}


@router.get('')
async def list_records(response: Response, clauses=Depends(filters), limit: int = Query(20, ge=1, le=50),
                       offset: int = Query(0, ge=0), db: AsyncSession = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    stats = (await db.execute(joined(select(func.count(AssessmentEntry.id), func.count(func.distinct(AssessmentEntry.subject_id)))).where(*clauses))).one()
    versions = (await db.execute(joined(select(AssessmentEntry.scale_version, func.count(AssessmentEntry.id))).where(*clauses).group_by(AssessmentEntry.scale_version))).all()
    rows = (await db.execute(records(clauses).offset(offset).limit(limit))).all()
    return {'items': [item(row) for row in rows], 'total': stats[0], 'users': stats[1],
            'versions': {str(version): count for version, count in versions},
            'has_more': offset + len(rows) < stats[0]}


@router.get('/users')
async def list_record_users(response: Response, query: str = Query('', max_length=64),
                            limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0),
                            db: AsyncSession = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    today = _today()
    # Aggregate records before joining the account directory: zero-record users
    # remain visible, and activity rows cannot multiply the record counts.
    totals = (select(
        AssessmentEntry.subject_id.label('subject_id'),
        func.count(AssessmentEntry.id).label('record_count'),
        func.count(func.distinct(AssessmentEntry.recorded_on)).label('date_count'),
        func.max(AssessmentEntry.recorded_on).label('last_record_date'),
        func.max(case((AssessmentEntry.recorded_on == today, 1), else_=0)).label('today_completed'),
    ).where(AssessmentEntry.status == STATUS_COMPLETED)
        .group_by(AssessmentEntry.subject_id).subquery())
    directory = (_ordinary_users(select(
        UserAccount.id, UserAccount.profile_uuid, UserAccount.username,
        UserProfile.nickname,
    )).outerjoin(UserProfile, UserProfile.uuid == UserAccount.profile_uuid))
    if query.strip():
        needle = query.strip()
        directory = directory.where(or_(
            UserAccount.username.contains(needle, autoescape=True),
            UserProfile.nickname.contains(needle, autoescape=True),
            UserAccount.profile_uuid.contains(needle, autoescape=True),
        ))
    total = await db.scalar(select(func.count()).select_from(directory.subquery()))
    statement = (directory.add_columns(totals.c.record_count, totals.c.date_count,
        totals.c.last_record_date, totals.c.today_completed)
        .outerjoin(totals, totals.c.subject_id == UserAccount.profile_uuid)
        .order_by(UserAccount.id.desc()).offset(offset).limit(limit))
    rows = (await db.execute(statement)).all()
    items = [{
        'subject_id': row.profile_uuid, 'username': row.username,
        'nickname': row.nickname,
        'today_completed': bool(row.today_completed),
        'record_count': row.record_count or 0, 'date_count': row.date_count or 0,
        'last_record_date': row.last_record_date,
    } for row in rows]
    return {'items': items, 'total': total, 'has_more': offset + len(items) < total,
            'today': today, 'time_zone': ADMIN_RECORD_TIME_ZONE}


@router.get('/users/{subject_id}/dates')
async def list_record_dates(subject_id: str, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    await _require_record_user(db, subject_id)
    rows = (await db.execute(select(
        AssessmentEntry.recorded_on.label('local_date'),
        func.count(func.distinct(AssessmentEntry.id)).label('record_count'),
        func.count(ActivityLog.id).label('activity_count'),
    ).select_from(AssessmentEntry)
        .outerjoin(ActivityLog, ActivityLog.entry_id == AssessmentEntry.id)
        .where(AssessmentEntry.subject_id == subject_id, AssessmentEntry.status == STATUS_COMPLETED)
        .group_by(AssessmentEntry.recorded_on)
        .order_by(AssessmentEntry.recorded_on.desc()))).all()
    # No pagination here: expanding a person shows their entire date directory.
    return {'subject_id': subject_id, 'items': [dict(row._mapping) for row in rows],
            'total_dates': len(rows)}


@router.get('/users/{subject_id}/days/{local_date}')
async def records_for_day(subject_id: str, local_date: date, response: Response,
                          db: AsyncSession = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    await _require_record_user(db, subject_id)
    rows = (await db.execute(records([
        AssessmentEntry.subject_id == subject_id,
        AssessmentEntry.recorded_on == local_date,
        AssessmentEntry.status == STATUS_COMPLETED,
    ]))).all()
    return {'subject_id': subject_id, 'local_date': local_date,
            'items': [item(row) for row in rows], 'total': len(rows)}


@router.get('/measurements/users')
async def list_measurement_users(response: Response, query: str = Query('', max_length=64),
                                 limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0),
                                 db: AsyncSession = Depends(get_db)):
    """每日测量 status per ordinary user, mirroring the 每日记录 user list."""
    response.headers['Cache-Control'] = 'no-store'
    today = _today()
    totals = (select(
        DailyMeasurement.subject_id.label('subject_id'),
        func.count(DailyMeasurement.id).label('day_count'),
        func.max(DailyMeasurement.recorded_on).label('last_date'),
        func.max(case((DailyMeasurement.recorded_on == today, 1), else_=0)).label('today_completed'),
    ).group_by(DailyMeasurement.subject_id).subquery())
    directory = (_ordinary_users(select(
        UserAccount.id, UserAccount.profile_uuid, UserAccount.username,
        UserProfile.nickname, ResearchParticipant.research_id,
    )).outerjoin(UserProfile, UserProfile.uuid == UserAccount.profile_uuid)
        .outerjoin(ResearchParticipant, ResearchParticipant.account_id == UserAccount.id))
    if query.strip():
        needle = query.strip()
        directory = directory.where(or_(
            UserAccount.username.contains(needle, autoescape=True),
            UserProfile.nickname.contains(needle, autoescape=True),
            ResearchParticipant.research_id.contains(needle, autoescape=True),
            UserAccount.profile_uuid.contains(needle, autoescape=True),
        ))
    total = await db.scalar(select(func.count()).select_from(directory.subquery()))
    today_count = await db.scalar(select(func.count()).select_from(
        directory.join(DailyMeasurement, (DailyMeasurement.subject_id == UserAccount.profile_uuid)
                       & (DailyMeasurement.recorded_on == today)).subquery()))
    rows = (await db.execute(directory.add_columns(totals.c.day_count, totals.c.last_date, totals.c.today_completed)
        .outerjoin(totals, totals.c.subject_id == UserAccount.profile_uuid)
        .order_by(UserAccount.id.desc()).offset(offset).limit(limit))).all()
    items = [{
        'subject_id': row.profile_uuid, 'username': row.username, 'nickname': row.nickname,
        'research_id': row.research_id, 'today_completed': bool(row.today_completed),
        'day_count': row.day_count or 0, 'last_date': row.last_date,
    } for row in rows]
    return {'items': items, 'total': total, 'today_count': today_count or 0,
            'has_more': offset + len(items) < total, 'today': today, 'time_zone': ADMIN_RECORD_TIME_ZONE}


@router.get('/measurements/users/{subject_id}')
async def list_user_measurements(subject_id: str, response: Response, db: AsyncSession = Depends(get_db)):
    """Every 每日测量 of one ordinary user, newest day first; one per day, so unpaged."""
    response.headers['Cache-Control'] = 'no-store'
    await _require_record_user(db, subject_id)
    rows = (await db.scalars(select(DailyMeasurement).where(DailyMeasurement.subject_id == subject_id)
        .order_by(DailyMeasurement.recorded_on.desc(), DailyMeasurement.id.desc()))).all()
    return {'subject_id': subject_id, 'items': [measurement_out(row) for row in rows], 'total': len(rows)}


async def _accounts_by_research_key(db: AsyncSession) -> dict[str, dict]:
    rows = (await db.execute(
        select(ResearchParticipant.research_id, UserAccount.profile_uuid, UserAccount.username, UserProfile.nickname)
        .join(UserAccount, UserAccount.id == ResearchParticipant.account_id)
        .outerjoin(UserProfile, UserProfile.uuid == UserAccount.profile_uuid))).all()
    return {research_key(row.research_id): {'subject_id': row.profile_uuid, 'username': row.username,
                                           'nickname': row.nickname, 'research_id': row.research_id}
            for row in rows}


@router.get('/questionnaires')
async def list_questionnaires(response: Response, query: str = Query('', max_length=64),
                              db: AsyncSession = Depends(get_db)):
    """Every imported questionnaire response (tens of rows per cohort, so unpaged)."""
    response.headers['Cache-Control'] = 'no-store'
    accounts = await _accounts_by_research_key(db)
    rows = (await db.scalars(select(QuestionnaireResponse))).all()
    needle = query.strip().lower()

    def searchable(row):
        account = accounts.get(row.research_key) or {}
        return [row.research_id, account.get('username') or '', account.get('nickname') or '']

    def order(row):  # numeric 研究编号 in numeric order, then anything else
        key = row.research_key
        return (row.instrument, not key.isdigit(), int(key) if key.isdigit() else 0, key)

    items = [admin_summary(row, accounts.get(row.research_key)) for row in sorted(rows, key=order)
             if not needle or any(needle in text.lower() for text in searchable(row))]
    return {'items': items, 'total': len(items), 'linked': sum(1 for item in items if item['account'])}


@router.get('/questionnaires/{response_id}')
async def questionnaire_detail(response_id: int, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    row = await db.get(QuestionnaireResponse, response_id)
    if row is None:
        raise HTTPException(404, '问卷不存在。', headers={'Cache-Control': 'no-store'})
    return admin_detail(row, (await _accounts_by_research_key(db)).get(row.research_key))


def safe_cell(value):
    """Prevent formula execution when untrusted free text is opened in Excel."""
    if value is None:
        return ''
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@', '\t', '\r', '\n')):
        return "'" + value
    return value


@router.get('/export.csv')
async def export_records(kind: Literal['daily', 'activities'] = 'daily', clauses=Depends(filters),
                         caller: CallerIdentity = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    total = await db.scalar(joined(select(func.count(AssessmentEntry.id))).where(*clauses))
    if total > EXPORT_LIMIT:
        raise HTTPException(422, f'单次最多导出 {EXPORT_LIMIT} 份每日记录，请缩小日期或用户范围')
    rows = (await db.execute(records(clauses).limit(EXPORT_LIMIT + 1))).all()
    if len(rows) > EXPORT_LIMIT:
        raise HTTPException(422, '记录增加超过导出上限，请缩小筛选范围')
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    common = ['record_id', 'subject_id', 'username', 'nickname', 'local_date', 'timezone', 'scale_version', 'summary_scale_max',
              'social_connection_legacy', 'approach_vs_avoidance_legacy', 'reflection_note']
    extra = ['activity_position', 'time_slot', 'activity', 'emotion', 'achievement', 'connection', 'enjoyment', 'importance', 'activity_note', 'activity_scale_max']
    writer.writerow(common + (extra if kind == 'activities' else ['activity_count']))
    for row in rows:
        data = item(row)
        record = data['record']
        values = [record.id, data['subject_id'], data['username'], data['nickname'], record.local_date, record.timezone,
                  record.scale_version, 5 if record.scale_version == 2 else 10,
                  record.social_connection, record.approach_vs_avoidance, record.reflection_note]
        if kind == 'daily':
            writer.writerow([safe_cell(v) for v in values + [len(record.activities)]])
        else:
            for activity in record.activities:
                writer.writerow([safe_cell(v) for v in values + [activity.position, activity.time_slot, activity.activity, activity.emotion,
                    activity.achievement, activity.connection, activity.enjoyment, activity.importance, activity.note, 5]])
    return _csv_response(output, kind, caller, len(rows))


def _csv_response(output, kind, caller, count):
    logger.info('admin_daily_export actor=%s kind=%s records=%s', caller.account.id, kind, count)
    return Response('\ufeff' + output.getvalue(), media_type='text/csv; charset=utf-8', headers={
        'Content-Disposition': f'attachment; filename="daily-records-{kind}.csv"', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/{entry_id}/revisions')
async def assessment_revision_history(entry_id: int, response: Response, db: AsyncSession = Depends(get_db)):
    if await db.get(AssessmentEntry, entry_id) is None:
        raise HTTPException(404, '记录不存在。')
    response.headers["Cache-Control"] = "private, no-store"
    return await revision_history(db, entry_id)


# 每日测量 research export: one row per saved day, items in form order. Every
# item is required, so there are no blank or "not applicable" codes. Column
# names carry both the item code and its meaning.
MEASURE_ITEMS = [
    'Q05_sleep_hours', 'Q06_sleep_quality',
    'D01_completion', 'D02_activity_level', 'D03_overall_mood',
    'D04_energetic', 'D05_peaceful', 'D06_secure', 'D07_low_mood', 'D08_worthless',
    'D09_irritable', 'D10_tired', 'D11_stressed', 'D12_lonely',
    'D13_vigorous_count', 'D14_vigorous_minutes', 'D15_moderate_count', 'D16_moderate_minutes',
    'D17_light_count', 'D18_light_minutes',
]
assert [name.split('_', 1)[1] for name in MEASURE_ITEMS] == list(MEASURE_FIELDS)
MEASURE_HEADER = ['research_id', 'subject_id', 'measurement_id', 'record_date', 'timezone', 'submitted_at',
                  'updated_at', 'revision_no', 'revision_count', 'questionnaire_version', *MEASURE_ITEMS]


@router.get('/measurements.csv')
async def export_measurements(query: str = Query('', max_length=64), start: date | None = None,
                              end: date | None = None, caller: CallerIdentity = Depends(require_admin),
                              db: AsyncSession = Depends(get_db)):
    if start and end and start > end:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    clauses = []
    if query.strip():
        needle = query.strip()
        clauses.append(or_(UserAccount.username.contains(needle, autoescape=True),
            UserProfile.nickname.contains(needle, autoescape=True),
            ResearchParticipant.research_id.contains(needle, autoescape=True),
            DailyMeasurement.subject_id.contains(needle, autoescape=True)))
    if start:
        clauses.append(DailyMeasurement.recorded_on >= start)
    if end:
        clauses.append(DailyMeasurement.recorded_on <= end)
    statement = (select(DailyMeasurement, ResearchParticipant.research_id).select_from(DailyMeasurement)
                 .outerjoin(UserAccount, UserAccount.profile_uuid == DailyMeasurement.subject_id)
                 .outerjoin(UserProfile, UserProfile.uuid == UserAccount.profile_uuid)
                 .outerjoin(ResearchParticipant, ResearchParticipant.account_id == UserAccount.id)
                 .where(*clauses)
                 .order_by(DailyMeasurement.recorded_on.desc(), DailyMeasurement.id.desc())
                 .limit(EXPORT_LIMIT + 1))
    rows = (await db.execute(statement)).all()
    if len(rows) > EXPORT_LIMIT:
        raise HTTPException(422, f'单次最多导出 {EXPORT_LIMIT} 份每日测量，请缩小日期或用户范围')
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(MEASURE_HEADER)
    for row, research_id in rows:
        values = [research_id, row.subject_id, row.id, row.recorded_on, row.timezone, row.submitted_at,
                  row.updated_at, row.revision_no, row.revision_no - 1, row.questionnaire_version,
                  *[getattr(row, name) for name in MEASURE_FIELDS]]
        writer.writerow([safe_cell(v) for v in values])
    return _csv_response(output, 'measurements', caller, len(rows))
