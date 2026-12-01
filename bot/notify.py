from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

RESULT_WINDOW_DAYS = 7

TEXTS = {
    'reg': '⏰ Сегодня последний день регистрации:\n{name} ({subject}), {stage}.\n'
           'Проверьте, что вы зарегистрировались на сайте организатора.',
    'eve': '📅 Завтра олимпиада:\n{name} ({subject}), {stage}.\nХорошо выспитесь, всё получится!',
    'day': '🚀 Сегодня олимпиада:\n{name} ({subject}), {stage}.\nУдачи!',
    'result': '📝 Олимпиада прошла:\n{name} ({subject}), {stage}.\nВведите результат, чтобы получить очки.',
}


def _tz(name):
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo('Europe/Moscow')


def _day(s):
    return date.fromisoformat(s) if s else None


def kinds_due(today, hour, reg_end, start, end):
    out = []
    if reg_end == today and hour >= 10:
        out.append('reg')
    if start and today == start - timedelta(days=1) and hour >= 21:
        out.append('eve')
    if start and today == start and hour >= 10:
        out.append('day')
    last = end or start
    if last and last < today <= last + timedelta(days=RESULT_WINDOW_DAYS) and hour >= 10:
        out.append('result')
    return out


TEST_SOURCE = 'тестовые данные для демонстрации'


def due(con, now_utc=None, include_test=True):
    now_utc = now_utc or datetime.now(timezone.utc)
    rows = con.execute("""
        SELECT uo.id AS uo_id, u.chat_id, u.timezone, o.name, sub.name AS subject, s.name AS stage,
               s.reg_end, s.start_date, s.end_date
        FROM user_olympiads uo
        JOIN users u ON u.id = uo.user_id AND u.notify = 1 AND u.blocked = 0
        JOIN stages s ON s.id = uo.stage_id
        JOIN olympiads o ON o.id = s.olympiad_id
        JOIN subjects sub ON sub.id = o.subject_id
        WHERE uo.status = 'registered' AND (? OR o.source_url <> ?)""", (include_test, TEST_SOURCE)).fetchall()
    sent = {(r[0], r[1]) for r in con.execute('SELECT user_olympiad_id, kind FROM notifications_log')}
    out = []
    for r in rows:
        local = now_utc.astimezone(_tz(r['timezone']))
        for kind in kinds_due(local.date(), local.hour, _day(r['reg_end']),
                              _day(r['start_date']), _day(r['end_date'])):
            if (r['uo_id'], kind) not in sent:
                out.append({'chat_id': r['chat_id'], 'uo_id': r['uo_id'], 'kind': kind,
                            'text': TEXTS[kind].format(name=r['name'], subject=r['subject'],
                                                       stage=r['stage'])})
    return out


def mark_sent(con, uo_id, kind):
    con.execute('INSERT OR IGNORE INTO notifications_log (user_olympiad_id, kind) VALUES (?, ?)',
                (uo_id, kind))
    con.commit()
