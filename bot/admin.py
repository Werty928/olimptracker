"""Статистика для админа: текстовые отчёты по базе и пользователям."""
import os
from pathlib import Path


def _one(con, sql, *args):
    return con.execute(sql, args).fetchone()[0]


def database(con, db_path):
    size = os.path.getsize(db_path) / 1024 / 1024
    lines = [f'📦 База данных', f'Размер файла: {size:.2f} МБ', '']
    for label, table in [('Вузы', 'universities'), ('Факультеты', 'faculties'), ('Предметы', 'subjects'),
                         ('Олимпиады', 'olympiads'), ('Этапы', 'stages'), ('Льготы', 'olympiad_benefits'),
                         ('Пользователи', 'users'), ('Записи', 'user_olympiads'),
                         ('Журнал очков', 'points_log'), ('Отправлено уведомлений', 'notifications_log'),
                         ('Заявки в поддержку', 'tickets'), ('Рассылки', 'broadcasts')]:
        lines.append(f'{label}: {_one(con, f"SELECT count(*) FROM {table}")}')
    lines += ['',
              'Требуют внимания:',
              f"Олимпиад без сверки с источником: {_one(con, 'SELECT count(*) FROM olympiads WHERE checked_at IS NULL')}",
              f"Этапов без дат проведения: {_one(con, 'SELECT count(*) FROM stages WHERE start_date IS NULL')}",
              f"Этапов с условным максимальным баллом: {_one(con, 'SELECT count(*) FROM stages WHERE max_score_final = 0')}",
              f"Олимпиад без льгот: "
              f"{_one(con, 'SELECT count(*) FROM olympiads o WHERE NOT EXISTS (SELECT 1 FROM olympiad_benefits b WHERE b.olympiad_id = o.id)')}",
              f"Факультетов без льгот: "
              f"{_one(con, 'SELECT count(*) FROM faculties f WHERE NOT EXISTS (SELECT 1 FROM olympiad_benefits b WHERE b.faculty_id = f.id)')}"]
    return '\n'.join(lines)


def users(con):
    q = lambda sql: _one(con, sql)
    return '\n'.join([
        '👥 Пользователи',
        f"Всего: {q('SELECT count(*) FROM users')}",
        f"Новых за сутки: {q('''SELECT count(*) FROM users WHERE first_seen_at >= datetime('now', '-1 day')''')}",
        f"Новых за 7 дней: {q('''SELECT count(*) FROM users WHERE first_seen_at >= datetime('now', '-7 days')''')}",
        f"Активных за сутки: {q('''SELECT count(*) FROM users WHERE last_seen >= datetime('now', '-1 day')''')}",
        f"Активных за 7 дней: {q('''SELECT count(*) FROM users WHERE last_seen >= datetime('now', '-7 days')''')}",
        f"С включёнными уведомлениями: {q('SELECT count(*) FROM users WHERE notify = 1 AND blocked = 0')}",
        f"Заблокировали бота: {q('SELECT count(*) FROM users WHERE blocked = 1')}",
        f"Админов: {q('SELECT count(*) FROM users WHERE is_admin = 1')}",
        '',
        f"Записей: {q('SELECT count(*) FROM user_olympiads')}",
        f"  ждут олимпиады: {q('''SELECT count(*) FROM user_olympiads WHERE status = 'registered' ''')}",
        f"  с результатом: {q('''SELECT count(*) FROM user_olympiads WHERE status = 'written' ''')}",
        f"  пропущено: {q('''SELECT count(*) FROM user_olympiads WHERE status = 'skipped' ''')}",
        f"Пользователей хотя бы с одной записью: {q('SELECT count(DISTINCT user_id) FROM user_olympiads')}",
    ])


def popular(con):
    lines = ['🔥 Популярное']

    def top(title, sql):
        rows = con.execute(sql).fetchall()
        lines.append('')
        lines.append(title)
        lines.extend(f'{i}. {r[0]} — {r[1]}' for i, r in enumerate(rows, 1)) if rows else lines.append('пока нет данных')

    top('Олимпиады по записям:', """
        SELECT o.name || ' · ' || sub.name, count(*) c FROM user_olympiads uo
        JOIN stages s ON s.id = uo.stage_id JOIN olympiads o ON o.id = s.olympiad_id
        JOIN subjects sub ON sub.id = o.subject_id GROUP BY o.id ORDER BY c DESC, o.name LIMIT 5""")
    top('Предметы по записям:', """
        SELECT sub.name, count(*) c FROM user_olympiads uo
        JOIN stages s ON s.id = uo.stage_id JOIN olympiads o ON o.id = s.olympiad_id
        JOIN subjects sub ON sub.id = o.subject_id GROUP BY sub.id ORDER BY c DESC, sub.name LIMIT 5""")
    top('Факультеты в поиске:',
        "SELECT value, count(*) c FROM search_log WHERE dim = 'fac' GROUP BY value ORDER BY c DESC LIMIT 5")
    top('Вузы в поиске:',
        "SELECT value, count(*) c FROM search_log WHERE dim = 'uni' GROUP BY value ORDER BY c DESC LIMIT 5")
    return '\n'.join(lines)


def points(con):
    total = _one(con, 'SELECT coalesce(sum(points), 0) FROM points_log')
    n = _one(con, 'SELECT count(DISTINCT user_id) FROM points_log')
    lines = ['🏅 Очки', f'Начислено всего: {total}', f'Пользователей с очками: {n}']
    for event, name in [('participation', 'за участие'), ('goal_achieved', 'за цель'), ('advanced', 'за следующий этап')]:
        s = _one(con, 'SELECT coalesce(sum(points), 0) FROM points_log WHERE event = ?', event)
        lines.append(f'  {name}: {s}')
    top = con.execute("""SELECT user_id, sum(points) p FROM points_log
                         GROUP BY user_id ORDER BY p DESC LIMIT 5""").fetchall()
    if top:
        lines += ['', 'Лидеры (номер пользователя):']
        lines += [f'{i}. №{r[0]} — {r[1]}' for i, r in enumerate(top, 1)]
    return '\n'.join(lines)


def notifications(con):
    lines = ['🔔 Уведомления']
    for kind, name in [('reg', 'последний день регистрации'), ('eve', 'накануне'),
                       ('day', 'в день олимпиады'), ('result', 'ввести результат')]:
        lines.append(f"{name}: отправлено {_one(con, 'SELECT count(*) FROM notifications_log WHERE kind = ?', kind)}")
    lines.append(f"Получателей: {_one(con, 'SELECT count(*) FROM users WHERE notify = 1 AND blocked = 0')}")
    last = con.execute('SELECT created_at, sent, failed FROM broadcasts ORDER BY id DESC LIMIT 3').fetchall()
    if last:
        lines += ['', 'Последние рассылки:']
        lines += [f"{r[0][:16]} UTC: доставлено {r[1]}, не доставлено {r[2]}" for r in last]
    return '\n'.join(lines)


def errors(log_path, n=8):
    """Последние ошибки бота. Сетевые сбои пишутся как WARNING и сюда не попадают."""
    p = Path(log_path)
    if not p.exists():
        return '🪵 Лог пока пуст.'
    with p.open('rb') as fh:  # читаем только хвост: лог может быть большим
        fh.seek(max(0, p.stat().st_size - 512_000))
        text = fh.read().decode('utf-8', errors='replace')
    lines = [ln for ln in text.splitlines() if ' ERROR ' in ln or ' CRITICAL ' in ln]
    if not lines:
        return '🪵 Ошибок в логе нет.'
    return '🪵 Последние ошибки:\n' + '\n'.join(ln[:300] for ln in lines[-n:])[-3500:]
