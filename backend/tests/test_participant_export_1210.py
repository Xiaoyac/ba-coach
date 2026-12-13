"""一键导出: 我的档案 and every 每日测量 of each user with a 被试编号, in one .xlsx, one sheet each."""
import io
from datetime import date, datetime

from fastapi import HTTPException
from openpyxl import load_workbook

from app import v2_profile
from app.schemas import ProfileOut
from test_admin_accounts import admin_headers  # noqa: F401
from test_daily_measurement_1018 import account_id, measure

URL = '/api/admin/assessments/participants.xlsx'
LONELY = 'D12 孤独的（符合程度1–5）'


def rows(sheet):
    header, *body = sheet.iter_rows(values_only=True)
    return [dict(zip(header, values)) for values in body]


def test_one_workbook_holds_every_participant_profile_and_measurement(client, register, admin_headers):
    late = register('xlsxlate', research_id='012')
    early = register('xlsxearly', research_id='007', nickname='早早')
    unnumbered = register('xlsxnoid', research_id='013')
    cleared = client.put(f"/api/admin/accounts/{account_id(client, admin_headers, 'xlsxnoid')}/research-id",
                         headers=admin_headers, json={'research_id': None})
    assert cleared.status_code == 200 and cleared.json()['research_id'] is None
    patch = client.patch('/api/profile', headers=early, json={
        'living_status': '和家人', 'physical_condition': ['腰背酸痛', '易疲劳'],
        'activity_environment': '户外', 'reminder_frequency': '每天一次',
        'reminder_window': {'start_minute': 19 * 60 + 30, 'end_minute': 20 * 60 + 15},
        'supporters': [{'relation': '室友', 'nickname': '=1+1', 'influence': '强'},
                       {'relation': '父母', 'nickname': '妈妈', 'influence': '中'},
                       {'relation': '朋友', 'nickname': '小王'}]})
    assert patch.status_code == 200, patch.text
    measure(client, early, on='2020-05-02', lonely=1)
    measure(client, early, on='2020-05-01')
    measure(client, late, on='2020-05-01')
    measure(client, unnumbered, on='2020-05-01')  # no 被试编号: left out
    measure(client, admin_headers, on='2020-05-01')  # administrators are not participants

    assert client.get(URL, headers=early).status_code == 403
    response = client.get(URL, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert response.headers['content-disposition'].startswith('attachment; filename="participants-')
    assert response.headers['cache-control'] == 'no-store'
    book = load_workbook(io.BytesIO(response.content))
    assert book.sheetnames == ['用户档案', '每日测量']

    # 用户档案: participants only, in 被试编号 order, supporters spread over columns.
    first, second = rows(book['用户档案'])
    assert (first['被试编号'], first['账号'], second['被试编号'], second['账号']) == (
        '007', 'xlsxearly', '012', 'xlsxlate')
    assert first['昵称'] == '早早' and first['居住状况'] == '和家人'
    assert set(first['身体状况'].split('、')) == {'腰背酸痛', '易疲劳'}
    assert first['活动环境'] == '户外' and first['提醒频率'] == '每天一次'
    assert first['提醒时段'] == '19:30-20:15'
    assert isinstance(first['年龄'], int) and isinstance(first['注册时间（北京时间）'], datetime)
    assert first['支持者人数'] == 3
    assert [first[f'支持者{n}·关系'] for n in (1, 2, 3)] == ['室友', '父母', '朋友']
    assert (first['支持者3·称呼'], first['支持者3·影响']) == ('小王', None)
    assert second['支持者人数'] == 0 and second['支持者1·关系'] is None
    # Free text that looks like a formula is stored as text, never evaluated.
    header = [cell.value for cell in book['用户档案'][1]]
    nickname_cell = book['用户档案'].cell(row=2, column=header.index('支持者1·称呼') + 1)
    assert (nickname_cell.value, nickname_cell.data_type) == ('=1+1', 's')

    # 每日测量: the research CSV's items under Chinese headers, by participant, oldest day first.
    measures = rows(book['每日测量'])
    assert [(row['被试编号'], row['测量日期'].date()) for row in measures] == [
        ('007', date(2020, 5, 1)), ('007', date(2020, 5, 2)), ('012', date(2020, 5, 1))]
    assert measures[1][LONELY] == 1 and measures[0][LONELY] == 4
    assert measures[0]['Q05 昨晚睡眠时长（小时）'] == 6.5 and measures[0]['问卷版本'] == 'M1'
    assert isinstance(measures[0]['首次提交时间（北京时间）'], datetime)
    assert measures[0]['版本号'] == 1 and measures[0]['修改次数'] == 0


def test_profile_sheet_reads_my_profile_from_the_live_schema(client, register, admin_headers, monkeypatch):
    """Production keeps the profile in the v2 tables; its user_profile has no legacy columns (12/13 500)."""
    register('xlsxvtwo', research_id='021')
    register('xlsxnoprofile', research_id='022')
    calls = []

    async def read(db, subject_id):
        calls.append(subject_id)
        if len(calls) == 2:
            raise HTTPException(404, '档案不存在')
        return ProfileOut(nickname='新表昵称', age=30, living_status='和家人', physical_condition=['易疲劳'],
                          reminder_window={'start_minute': 8 * 60, 'end_minute': 9 * 60},
                          supporters=[{'relation': '同事', 'nickname': '老李', 'influence': '中'}])
    monkeypatch.setattr(v2_profile, 'enabled', lambda: True)
    monkeypatch.setattr(v2_profile, 'read', read)

    response = client.get(URL, headers=admin_headers)
    assert response.status_code == 200, response.text
    first, missing = rows(load_workbook(io.BytesIO(response.content))['用户档案'])
    assert len(calls) == 2
    assert (first['被试编号'], first['昵称'], first['年龄'], first['居住状况'], first['身体状况'], first['提醒时段']) == (
        '021', '新表昵称', 30, '和家人', '易疲劳', '08:00-09:00')
    assert (first['支持者人数'], first['支持者1·关系'], first['支持者1·称呼']) == (1, '同事', '老李')
    assert (missing['被试编号'], missing['账号'], missing['昵称'], missing['支持者人数']) == ('022', 'xlsxnoprofile', None, 0)


def test_export_works_with_no_participants_yet(client, admin_headers):
    response = client.get(URL, headers=admin_headers)
    assert response.status_code == 200, response.text
    book = load_workbook(io.BytesIO(response.content))
    assert rows(book['用户档案']) == [] and rows(book['每日测量']) == []
    assert [cell.value for cell in book['每日测量'][1]][:3] == ['被试编号', '用户编号', '测量记录编号']
