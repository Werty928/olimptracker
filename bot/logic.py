"""Работа бота с базой: запросы, начисление очков, админы, поддержка.

Telegram здесь не используется, поэтому модуль можно проверять без бота.
"""
import math
import re
import sqlite3
from datetime import date
from pathlib import Path

import migrate

DB_DIR = Path(__file__).resolve().parent.parent / 'db'

MAX_SCORE_LIMIT = 100_000      # больше максимального балла не бывает: защита от «1e400»
TICKET_MAX_LEN = 2000
TICKETS_PER_HOUR = 3
TICKETS_OPEN_MAX = 5


class UserError(Exception):
    """Ошибка ввода, текст которой можно показать пользователю."""


def connect(path):
    """Открывает базу. Новую создаёт из schema.sql и seed_msu.sql, старую обновляет миграциями."""
    new = not Path(path).exists()
    con = sqlite3.connect(path, timeout=10)  # ждать до 10 с, если базу держит другой процесс
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys = ON')
    if new:
        con.executescript((DB_DIR / 'schema.sql').read_text(encoding='utf-8'))
        con.executescript((DB_DIR / 'seed_msu.sql').read_text(encoding='utf-8'))
        con.execute(f'PRAGMA user_version = {migrate.LATEST}')
    else:
        migrate.migrate(con)
    con.execute('PRAGMA journal_mode = WAL')  # чтение не блокирует запись
    return con


# ---- Пользователи и админы ---------------------------------------------------------------------

def ensure_user(con, chat_id, username=None, first_name=None):
    """Возвращает id пользователя, создавая его при первом обращении.

    Заодно запоминает время активности, имя и снимает пометку «заблокировал бота»: раз пишет, значит
    не заблокировал.
    """
    row = con.execute("""
        INSERT INTO users (chat_id, username, first_name, last_seen) VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT (chat_id) DO UPDATE SET username = excluded.username, first_name = excluded.first_name,
                                            last_seen = excluded.last_seen, blocked = 0
        RETURNING id""", (chat_id, username, first_name)).fetchone()
    con.commit()
    return row['id']


def get_user(con, user_id):
    return con.execute("""SELECT id, chat_id, timezone, notify, is_admin, blocked, username, first_name
                          FROM users WHERE id = ?""", (user_id,)).fetchone()


def is_admin(con, user_id):
    row = con.execute('SELECT is_admin FROM users WHERE id = ?', (user_id,)).fetchone()
    return bool(row and row[0])


def sync_owners(con, chat_ids):
    """Владельцы из ADMIN_CHAT_IDS всегда админы. Пользователь создаётся, если ещё не писал боту."""
    for cid in chat_ids:
        con.execute('INSERT OR IGNORE INTO users (chat_id) VALUES (?)', (cid,))
        con.execute('UPDATE users SET is_admin = 1 WHERE chat_id = ?', (cid,))
    con.commit()


def admins(con):
    return con.execute("""SELECT id, chat_id, username, first_name FROM users
                          WHERE is_admin = 1 ORDER BY id""").fetchall()


def display_name(u):
    parts = [u['first_name'] or 'Без имени']
    if u['username']:
        parts.append(f"@{u['username']}")
    parts.append(f"id {u['chat_id']}")
    return ', '.join(parts)


def find_user(con, ref):
    """Пользователь по @username или числовому ID Telegram.

    По ID пользователь создаётся, даже если ещё не писал боту: в личке ID пользователя и чата совпадают.
    """
    ref = ref.strip()
    if re.fullmatch(r'\d{1,15}', ref):
        return remember_user(con, int(ref))
    m = re.fullmatch(r'@?([A-Za-z][A-Za-z0-9_]{2,31})', ref)
    if not m:
        raise UserError('Пришлите @username или числовой ID пользователя.')
    row = con.execute('SELECT * FROM users WHERE username = ? COLLATE NOCASE', (m.group(1),)).fetchone()
    if row is None:
        raise UserError(f'@{m.group(1)} ещё не писал боту. Попросите его нажать /start или выберите '
                        'пользователя кнопкой.')
    return row


def remember_user(con, chat_id, username=None, first_name=None):
    """Запоминает пользователя, о котором бот узнал не от него самого (админ выбрал его кнопкой).

    last_seen не трогаем: сам пользователь боту ещё может и не писать.
    """
    con.execute('INSERT OR IGNORE INTO users (chat_id) VALUES (?)', (chat_id,))
    con.execute('UPDATE users SET username = coalesce(?, username), first_name = coalesce(?, first_name) '
                'WHERE chat_id = ?', (username, first_name, chat_id))
    con.commit()
    return con.execute('SELECT * FROM users WHERE chat_id = ?', (chat_id,)).fetchone()


def grant_admin(con, chat_id):
    """Назначает админа. Возвращает (пользователь, был_ли_уже_админом)."""
    row = remember_user(con, chat_id)
    con.execute('UPDATE users SET is_admin = 1 WHERE id = ?', (row['id'],))
    con.commit()
    return row, bool(row['is_admin'])


def revoke_admin(con, user_id, owners):
    row = con.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    if row is None or not row['is_admin']:
        raise UserError('Этот пользователь уже не админ.')
    if row['chat_id'] in owners:
        raise UserError('Владельца бота снять нельзя: он задан в ADMIN_CHAT_IDS.')
    con.execute('UPDATE users SET is_admin = 0 WHERE id = ?', (user_id,))
    con.commit()
    return row


def mark_blocked(con, chat_id):
    """Бот не может писать пользователю (заблокировал бота или ни разу не открывал его)."""
    con.execute('UPDATE users SET blocked = 1 WHERE chat_id = ?', (chat_id,))
    con.commit()


def set_timezone(con, user_id, tz):
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(tz)
    except Exception:
        raise UserError('Неизвестный часовой пояс.')
    con.execute('UPDATE users SET timezone = ? WHERE id = ?', (tz, user_id))
    con.commit()


def set_notify(con, user_id, on):
    con.execute('UPDATE users SET notify = ? WHERE id = ?', (1 if on else 0, user_id))
    con.commit()


# ---- Этапы и записи -----------------------------------------------------------------------------

def stage_state(s, today):
    """'passed' — этап прошёл, 'reg_closed' — регистрация закрыта, 'open' — всё впереди."""
    t = today.isoformat()
    last = s['end_date'] or s['start_date']
    if last and last < t:
        return 'passed'
    if s['reg_end'] and s['reg_end'] < t:
        return 'reg_closed'
    return 'open'


def target_stage(stages, today):
    """Этап, на который сейчас имеет смысл записаться: первый, который ещё не прошёл."""
    for s in stages:
        if stage_state(s, today) != 'passed':
            return s
    return stages[-1] if stages else None


def olympiad_stages(con, olympiad_id):
    return con.execute("""SELECT id, stage_number, name, reg_start, reg_end, start_date, end_date,
                                 max_score, max_score_final
                          FROM stages WHERE olympiad_id = ? ORDER BY stage_number""",
                       (olympiad_id,)).fetchall()


def register(con, user_id, stage_id, today=None):
    s = con.execute('SELECT * FROM stages WHERE id = ?', (stage_id,)).fetchone()
    if s is None:
        raise UserError('Этап не найден. Откройте олимпиаду заново.')
    if stage_state(s, today or date.today()) == 'passed':
        raise UserError('Этот этап уже прошёл.')
    try:
        con.execute('INSERT INTO user_olympiads (user_id, stage_id) VALUES (?, ?)', (user_id, stage_id))
    except sqlite3.IntegrityError:
        raise UserError('Вы уже записаны на этот этап.')
    con.commit()
    return s['olympiad_id']


def my_olympiads(con, user_id):
    return con.execute("""
        SELECT r.user_olympiad_id AS id, r.olympiad, r.subject, r.stage, r.status,
               r.goal_percent, r.score, r.max_score, r.result_percent, r.goal_achieved, r.advanced
        FROM v_user_results r WHERE r.user_id = ? ORDER BY r.user_olympiad_id""", (user_id,)).fetchall()


def _own(con, user_id, uo_id):
    row = con.execute("""SELECT uo.id, uo.user_id, uo.stage_id, uo.status, uo.goal_percent, uo.score,
                                uo.advanced, uo.max_score AS own_max,
                                s.max_score AS stage_max, s.max_score_final, s.next_stage_id
                         FROM user_olympiads uo JOIN stages s ON s.id = uo.stage_id
                         WHERE uo.id = ? AND uo.user_id = ?""", (uo_id, user_id)).fetchone()
    if row is None:
        raise UserError('Запись не найдена. Возможно, вы уже отписались. Откройте «📋 Мои олимпиады».')
    return row


def set_goal(con, user_id, uo_id, percent):
    row = _own(con, user_id, uo_id)
    if row['status'] != 'registered':
        raise UserError('Цель можно поставить только до ввода результата.')
    if not 10 <= percent <= 100:
        raise UserError('Цель должна быть от 10 до 100 %.')
    con.execute('UPDATE user_olympiads SET goal_percent = ? WHERE id = ?', (percent, uo_id))
    con.commit()


def skip(con, user_id, uo_id):
    row = _own(con, user_id, uo_id)
    if row['status'] != 'registered':
        raise UserError('Результат уже введён.')
    con.execute("UPDATE user_olympiads SET status = 'skipped' WHERE id = ?", (uo_id,))
    con.commit()


def goal_points(goal_percent):
    if goal_percent >= 80:
        return 40
    if goal_percent >= 60:
        return 30
    if goal_percent >= 30:
        return 20
    return 10


def record_result(con, user_id, uo_id, score, max_score=None):
    """Сохраняет результат и начисляет очки. Возвращает список (событие, очки).

    Если настоящий максимум этапа известен (max_score_final = 1), считаем от него, а max_score
    участника игнорируем. Если максимум уточняется, участник называет свой; он сохраняется только
    в его записи, общий максимум этапа участники не меняют.
    """
    row = _own(con, user_id, uo_id)
    if row['status'] != 'registered':
        raise UserError('Результат по этой записи уже введён или этап пропущен.')
    for x in (score, max_score):
        if x is not None and not math.isfinite(x):
            raise UserError('Слишком большое число.')
    own_max = None
    if row['max_score_final']:
        top = row['stage_max']
    else:
        if max_score is None:
            raise UserError('Максимальный балл этого этапа пока уточняется. Напишите баллы и максимум '
                            'через дробь, например 45/60.')
        if not 0 < max_score <= MAX_SCORE_LIMIT:
            raise UserError(f'Максимальный балл должен быть от 1 до {MAX_SCORE_LIMIT}.')
        own_max = top = max_score
    if not 0 <= score <= top:
        raise UserError(f'Баллы должны быть от 0 до {top:g}.')

    awarded = [('participation', 5)]
    goal = row['goal_percent']
    if goal is not None and score * 100.0 / top >= goal:
        awarded.append(('goal_achieved', goal_points(goal)))
    with con:  # одна транзакция: результат и очки сохраняются вместе
        con.execute("UPDATE user_olympiads SET status = 'written', score = ?, max_score = ? WHERE id = ?",
                    (score, own_max, uo_id))
        for event, pts in awarded:
            con.execute('INSERT INTO points_log (user_id, user_olympiad_id, event, points) '
                        'VALUES (?, ?, ?, ?)', (user_id, uo_id, event, pts))
    return awarded


def mark_advanced(con, user_id, uo_id):
    """Отмечает выход в следующий этап, начисляет +20 и записывает на следующий этап."""
    row = _own(con, user_id, uo_id)
    if row['status'] != 'written':
        raise UserError('Сначала введите результат.')
    if row['advanced']:
        raise UserError('Выход в следующий этап уже отмечен.')
    if row['next_stage_id'] is None:
        raise UserError('У этого этапа нет следующего.')
    with con:
        con.execute('UPDATE user_olympiads SET advanced = 1 WHERE id = ?', (uo_id,))
        con.execute("INSERT INTO points_log (user_id, user_olympiad_id, event, points) "
                    "VALUES (?, ?, 'advanced', 20)", (user_id, uo_id))
        con.execute('INSERT OR IGNORE INTO user_olympiads (user_id, stage_id) VALUES (?, ?)',
                    (user_id, row['next_stage_id']))
    return 20


def stats(con, user_id):
    """Сводка для личного кабинета."""
    r = con.execute("""
        SELECT count(*) AS total,
               sum(status = 'written') AS written,
               sum(goal_achieved) AS goals_hit,
               sum(goal_achieved IS NOT NULL) AS goals_set,
               round(avg(result_percent), 1) AS avg_percent,
               sum(forecast_accurate) AS accurate
        FROM v_user_results WHERE user_id = ?""", (user_id,)).fetchone()
    points = con.execute('SELECT coalesce(sum(points), 0) FROM points_log WHERE user_id = ?',
                         (user_id,)).fetchone()[0]
    return dict(r) | {'points': points}


_ENTRY_SQL = """
    SELECT uo.id, uo.status, uo.goal_percent, uo.score, uo.advanced,
           coalesce(uo.max_score, s.max_score) AS max_score, s.max_score_final AS max_final,
           s.id AS stage_id, s.name AS stage, s.next_stage_id,
           s.reg_start, s.reg_end, s.start_date, s.end_date,
           o.id AS olympiad_id, o.name AS olympiad, sub.name AS subject
    FROM user_olympiads uo
    JOIN stages s ON s.id = uo.stage_id
    JOIN olympiads o ON o.id = s.olympiad_id
    JOIN subjects sub ON sub.id = o.subject_id
    WHERE uo.user_id = ?"""


def my_entries(con, user_id):
    """Записи пользователя: ближайшие по дате первыми, без даты в конце."""
    return con.execute(_ENTRY_SQL + """
        ORDER BY coalesce(s.start_date, s.reg_end, '9999-12-31'), uo.id""", (user_id,)).fetchall()


def upcoming(con, user_id, today, limit=3):
    """Ближайшие сроки по записям, которые ещё ждут олимпиады.

    Для каждой записи берётся первый срок, который не прошёл: конец регистрации, затем день
    олимпиады. Возвращает [(дата, 'reg' | 'start', запись)], самые ранние первыми.
    """
    t = today.isoformat()
    out = []
    for e in my_entries(con, user_id):
        if e['status'] != 'registered':
            continue
        for d, kind in ((e['reg_end'], 'reg'), (e['start_date'], 'start')):
            if d and d >= t:
                out.append((date.fromisoformat(d), kind, e))
                break
    out.sort(key=lambda x: x[0])
    return out[:limit]


def entry(con, user_id, uo_id):
    row = con.execute(_ENTRY_SQL + ' AND uo.id = ?', (user_id, uo_id)).fetchone()
    if row is None:
        raise UserError('Запись не найдена. Возможно, вы уже отписались.')
    return row


def entries_for_olympiad(con, user_id, olympiad_id):
    return con.execute(_ENTRY_SQL + ' AND o.id = ? ORDER BY s.stage_number',
                       (user_id, olympiad_id)).fetchall()


def unregister(con, user_id, uo_id):
    """Отписка. Возможна, пока результат не введён: за результат уже начислены очки."""
    row = _own(con, user_id, uo_id)
    if row['status'] != 'registered':
        raise UserError('Отписаться нельзя: результат уже введён или этап пропущен.')
    con.execute('DELETE FROM user_olympiads WHERE id = ?', (uo_id,))
    con.commit()


def log_search(con, user_id, dim, label):
    con.execute('INSERT INTO search_log (user_id, dim, value) VALUES (?, ?, ?)', (user_id, dim, label[:200]))
    con.commit()


# ---- Поддержка ----------------------------------------------------------------------------------

def check_ticket_quota(con, user_id):
    """Не больше TICKETS_PER_HOUR заявок в час и TICKETS_OPEN_MAX без ответа: админов не завалить."""
    recent = con.execute("""SELECT count(*) FROM tickets WHERE user_id = ?
                            AND created_at >= datetime('now', '-1 hour')""", (user_id,)).fetchone()[0]
    if recent >= TICKETS_PER_HOUR:
        raise UserError('Вы уже отправили несколько заявок за последний час. Мы их прочитаем, '
                        'новую можно будет отправить позже.')
    opened = con.execute("SELECT count(*) FROM tickets WHERE user_id = ? AND status = 'open'",
                         (user_id,)).fetchone()[0]
    if opened >= TICKETS_OPEN_MAX:
        raise UserError('У вас уже много заявок без ответа. Дождитесь ответа, пожалуйста.')


def create_ticket(con, user_id, text):
    text = text.strip()
    if not text:
        raise UserError('Опишите проблему текстом.')
    if len(text) > TICKET_MAX_LEN:
        raise UserError(f'Слишком длинно: {len(text)} символов, можно до {TICKET_MAX_LEN}. Сократите, пожалуйста.')
    check_ticket_quota(con, user_id)
    cur = con.execute('INSERT INTO tickets (user_id, text) VALUES (?, ?)', (user_id, text))
    con.commit()
    return cur.lastrowid


def ticket(con, ticket_id):
    row = con.execute("""SELECT t.*, u.chat_id, u.username, u.first_name FROM tickets t
                         JOIN users u ON u.id = t.user_id WHERE t.id = ?""", (ticket_id,)).fetchone()
    if row is None:
        raise UserError('Заявка не найдена.')
    return row


def open_tickets(con, limit=10):
    return con.execute("""SELECT t.*, u.chat_id, u.username, u.first_name FROM tickets t
                          JOIN users u ON u.id = t.user_id WHERE t.status = 'open'
                          ORDER BY t.id LIMIT ?""", (limit,)).fetchall()


def answer_ticket(con, ticket_id, admin_id, text):
    t = ticket(con, ticket_id)
    if t['status'] == 'closed':
        raise UserError(f'Заявка №{ticket_id} уже закрыта.')
    text = text.strip()
    if not text:
        raise UserError('Напишите ответ текстом.')
    if len(text) > 3500:
        raise UserError('Ответ слишком длинный, можно до 3500 символов.')
    con.execute("""UPDATE tickets SET status = 'answered', answer = ?, answered_by = ?,
                   updated_at = datetime('now') WHERE id = ?""", (text, admin_id, ticket_id))
    con.commit()
    return t


def close_ticket(con, ticket_id):
    t = ticket(con, ticket_id)
    con.execute("UPDATE tickets SET status = 'closed', updated_at = datetime('now') WHERE id = ?", (ticket_id,))
    con.commit()
    return t


# ---- Рассылки -----------------------------------------------------------------------------------

def broadcast_targets(con):
    """Кому отправлять рассылку: всем, кто не заблокировал бота."""
    return [r[0] for r in con.execute('SELECT chat_id FROM users WHERE blocked = 0 ORDER BY id')]


def log_broadcast(con, admin_id, text, sent, failed):
    con.execute('INSERT INTO broadcasts (admin_id, text, sent, failed) VALUES (?, ?, ?, ?)',
                (admin_id, text, sent, failed))
    con.commit()
