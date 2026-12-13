"""Read-only administrator access to daily records; explicit scales and missingness."""
import asyncio
import csv
import io
import logging
from datetime import date, datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db import get_db
from ..identity import CallerIdentity, require_admin
from ..models import (
    MEASURE_FIELDS, AccountSettings, ActivityLog, AssessmentEntry, DailyMeasurement,
    QuestionnaireResponse, ResearchParticipant, STATUS_COMPLETED, UserAccount,
)
from ..models_business import UserProfile
from ..questionnaires import admin_detail, admin_summary, research_key
from ..schemas import ProfileOut
from .assessment import _to_out, revision_history
from .daily_measurement import to_out as measurement_out
from .profile import load_profile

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


# 被试总表: 我的档案 and every 每日测量 of each ordinary account that has a
# 被试编号 (accounts without one are left out of both sheets), one sheet each,
# downloaded with one button and no filters. Rows are ordered by 被试编号 so
# the two sheets line up; times are Beijing wall-clock, as the admin pages show.
PARTICIPANT_EXPORT_LIMIT = 50_000
XLSX_MEDIA_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
# Chinese headers for supervisors, worded as on 我的档案 and the 每日测量 form.
PROFILE_HEADER = [
    '被试编号', '用户编号', '账号', '昵称', '注册时间（北京时间）',
    '出生年份', '年龄', '居住状况',
    '身体状况', '做不了的事', '不想聊的话题',
    '活动环境', '一个人还是有人陪', '活动氛围',
    '提醒频率', '提醒时段', '支持者人数',
]  # then 支持者N·关系 / ·称呼 / ·影响, for as many supporters as anyone listed
SUPPORTER_PARTS = ('关系', '称呼', '影响')
# Measurement items keep their CSV item number, so both exports line up.
WORKBOOK_MEASURE_LABELS = {
    'research_id': '被试编号', 'subject_id': '用户编号', 'measurement_id': '测量记录编号',
    'record_date': '测量日期', 'timezone': '时区',
    'submitted_at': '首次提交时间（北京时间）', 'updated_at': '最后修改时间（北京时间）',
    'revision_no': '版本号', 'revision_count': '修改次数', 'questionnaire_version': '问卷版本',
    'Q05_sleep_hours': 'Q05 昨晚睡眠时长（小时）',
    'Q06_sleep_quality': 'Q06 昨晚睡眠质量（1很好–4很差）',
    'D01_completion': 'D01 完成程度（1完全没有完成–5全部完成）',
    'D02_activity_level': 'D02 身体活动程度（1几乎没有–5非常多）',
    'D03_overall_mood': 'D03 整体心情（1非常糟糕–5非常愉悦）',
    'D04_energetic': 'D04 有活力的（符合程度1–5）',
    'D05_peaceful': 'D05 安宁的（符合程度1–5）',
    'D06_secure': 'D06 有安全感的（符合程度1–5）',
    'D07_low_mood': 'D07 低落或沮丧的（符合程度1–5）',
    'D08_worthless': 'D08 感觉自己没有价值（符合程度1–5）',
    'D09_irritable': 'D09 烦躁的（符合程度1–5）',
    'D10_tired': 'D10 疲倦的（符合程度1–5）',
    'D11_stressed': 'D11 感觉有压力的（符合程度1–5）',
    'D12_lonely': 'D12 孤独的（符合程度1–5）',
    'D13_vigorous_count': 'D13 剧烈运动次数', 'D14_vigorous_minutes': 'D14 剧烈运动累计分钟',
    'D15_moderate_count': 'D15 中等强度运动次数', 'D16_moderate_minutes': 'D16 中等强度运动累计分钟',
    'D17_light_count': 'D17 轻度运动次数', 'D18_light_minutes': 'D18 轻度运动累计分钟',
}
WORKBOOK_MEASURE_HEADER = [WORKBOOK_MEASURE_LABELS[name] for name in MEASURE_HEADER]


def _beijing(value: datetime | None) -> datetime | None:
    """Excel cells hold no time zone, so store the Beijing wall-clock time."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo(ADMIN_RECORD_TIME_ZONE)).replace(tzinfo=None)


def _research_order(research_id: str, account_id: int):
    """Numeric 被试编号 in numeric order, then any other IDs."""
    return (not research_id.isdigit(), int(research_id) if research_id.isdigit() else 0, research_id, account_id)


async def _participant_profile(db: AsyncSession, subject_id: str) -> ProfileOut | None:
    """The participant's own 我的档案, or None when the account has no profile row."""
    try:
        return await load_profile(db, subject_id)
    except HTTPException:
        return None


def _profile_row(account, profile: ProfileOut | None, width: int) -> list:
    if profile is None:  # the account's own columns only
        return [account.research_id, account.profile_uuid, account.username, None, _beijing(account.created_at)] + [
            None] * (len(PROFILE_HEADER) - 6) + [0] + [None] * (width * len(SUPPORTER_PARTS))
    window = profile.reminder_window
    supporters = profile.supporters
    values = [
        account.research_id, account.profile_uuid, account.username, profile.nickname,
        _beijing(account.created_at), profile.birth_year, profile.age, profile.living_status,
        *('、'.join(getattr(profile, name)) for name in ('physical_condition', 'behavior_taboo', 'content_taboo')),
        *(getattr(profile, name) for name in ('activity_environment', 'activity_social', 'activity_intensity', 'reminder_frequency')),
        (f'{window.start_minute // 60:02d}:{window.start_minute % 60:02d}-'
         f'{window.end_minute // 60:02d}:{window.end_minute % 60:02d}') if window else profile.reminder_time_slot,
        len(supporters),
    ]
    for index in range(width):
        person = supporters[index] if index < len(supporters) else None
        values += [person.relation, person.nickname, person.influence] if person else [None, None, None]
    return values


def _fill_sheet(sheet, header: list[str], rows: list[list]) -> None:
    sheet.append(header)
    for row in rows:
        sheet.append([ILLEGAL_CHARACTERS_RE.sub('', value) if isinstance(value, str) else value for value in row])
        for cell in sheet[sheet.max_row]:
            if cell.data_type == 'f':  # free text such as "=1+1" stays text, never a formula
                cell.data_type = 's'
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:  # a CJK character is about two columns wide
        width = sum(2 if ord(char) > 0x2E80 else 1 for char in cell.value) + 2
        sheet.column_dimensions[cell.column_letter].width = max(10, min(width, 40))


def _participant_workbook(profile_header, profile_rows, measure_rows) -> bytes:
    workbook = Workbook()
    _fill_sheet(workbook.active, profile_header, profile_rows)
    workbook.active.title = '用户档案'
    _fill_sheet(workbook.create_sheet('每日测量'), WORKBOOK_MEASURE_HEADER, measure_rows)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


@router.get('/participants.xlsx')
async def export_participants(caller: CallerIdentity = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """One workbook: 用户档案 (one row per participant) and 每日测量 (one row per saved day).

    A participant is an ordinary account with a 被试编号; the inner joins on
    research_participants drop everyone else from both sheets. Each profile is
    read exactly as 我的档案 reads it (`load_profile`), never from the legacy
    `user_profile` columns, which production's v2 schema does not have.
    """
    accounts = (await db.execute(_ordinary_users(select(
        UserAccount.id, UserAccount.profile_uuid, UserAccount.username, UserAccount.created_at,
        ResearchParticipant.research_id,
    )).join(ResearchParticipant, ResearchParticipant.account_id == UserAccount.id))).all()
    accounts.sort(key=lambda row: _research_order(row.research_id, row.id))
    measurements = (await db.execute(_ordinary_users(select(DailyMeasurement, UserAccount.id))
        .join(ResearchParticipant, ResearchParticipant.account_id == UserAccount.id)
        .join(DailyMeasurement, DailyMeasurement.subject_id == UserAccount.profile_uuid)
        .limit(PARTICIPANT_EXPORT_LIMIT + 1))).all()
    if len(measurements) > PARTICIPANT_EXPORT_LIMIT:
        raise HTTPException(422, f'每日测量超过 {PARTICIPANT_EXPORT_LIMIT} 条，无法一次导出，请改用「筛选与导出」分段导出')

    profiles = [await _participant_profile(db, row.profile_uuid) for row in accounts]
    width = max([2, *(len(profile.supporters) for profile in profiles if profile)])
    profile_header = PROFILE_HEADER + [f'支持者{n}·{part}' for n in range(1, width + 1) for part in SUPPORTER_PARTS]
    profile_rows = [_profile_row(row, profile, width) for row, profile in zip(accounts, profiles)]

    position = {row.id: index for index, row in enumerate(accounts)}
    research_ids = {row.id: row.research_id for row in accounts}
    measurements.sort(key=lambda row: (position[row.id], row.DailyMeasurement.recorded_on, row.DailyMeasurement.id))
    measure_rows = [[research_ids[account_id], m.subject_id, m.id, m.recorded_on, m.timezone,
                     _beijing(m.submitted_at), _beijing(m.updated_at), m.revision_no, m.revision_no - 1,
                     m.questionnaire_version, *[getattr(m, name) for name in MEASURE_FIELDS]]
                    for m, account_id in measurements]

    content = await asyncio.to_thread(_participant_workbook, profile_header, profile_rows, measure_rows)
    logger.info('admin_participant_export actor=%s participants=%s measurements=%s',
                caller.account.id, len(profile_rows), len(measure_rows))
    return Response(content, media_type=XLSX_MEDIA_TYPE, headers={
        'Content-Disposition': f'attachment; filename="participants-{_today():%Y%m%d}.xlsx"',
        'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
