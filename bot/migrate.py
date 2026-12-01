"""Миграции базы. Номер версии схемы хранится в PRAGMA user_version.

Новая база создаётся сразу по db/schema.sql и получает версию LATEST. Старая база проходит
миграции по порядку, начиная со своей версии. Меняя схему, поправьте schema.sql и добавьте сюда
миграцию со следующим номером: тест test_logic.MigrationTest проверяет, что обе схемы совпадают.
"""
from pathlib import Path

DB_DIR = Path(__file__).resolve().parent.parent / 'db'
LATEST = 2


def _cols(con, table):
    return {r[1] for r in con.execute(f'PRAGMA table_info({table})')}


def _v1(con):
    """Поля и таблицы, которые раньше добавлялись без номера версии. Каждый шаг проверяет, нужен ли он."""
    users = _cols(con, 'users')
    if 'is_admin' not in users:
        con.execute('ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1))')
    if 'last_seen' not in users:
        con.execute('ALTER TABLE users ADD COLUMN last_seen TEXT')
    if 'notify' not in users:
        con.execute('ALTER TABLE users ADD COLUMN notify INTEGER NOT NULL DEFAULT 1 CHECK (notify IN (0, 1))')
    con.execute("""CREATE TABLE IF NOT EXISTS notifications_log (
        user_olympiad_id INTEGER NOT NULL REFERENCES user_olympiads(id) ON DELETE CASCADE,
        kind             TEXT NOT NULL CHECK (kind IN ('reg', 'eve', 'day', 'result')),
        sent_at          TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (user_olympiad_id, kind))""")
    con.execute("""CREATE TABLE IF NOT EXISTS search_log (
        id       INTEGER PRIMARY KEY,
        user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        dim      TEXT NOT NULL CHECK (dim IN ('uni', 'fac', 'subj', 'olymp')),
        value    TEXT NOT NULL,
        at       TEXT NOT NULL DEFAULT (datetime('now')))""")
    con.execute('PRAGMA user_version = 1')
    con.commit()


# Версия 2: максимальный балл есть у каждого этапа (условный 100, пока не уточнён), участник хранит
# свой максимум отдельно; админы задаются в .env; блокировка бота пользователем; поддержка и рассылки.
_V2 = """
BEGIN;
DROP TRIGGER IF EXISTS users_first_is_admin;
ALTER TABLE users ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1));
ALTER TABLE users ADD COLUMN username TEXT;
ALTER TABLE users ADD COLUMN first_name TEXT;

ALTER TABLE stages ADD COLUMN max_score_final INTEGER NOT NULL DEFAULT 1 CHECK (max_score_final IN (0, 1));
UPDATE stages SET max_score = 100, max_score_final = 0 WHERE max_score IS NULL;

CREATE TRIGGER stages_max_placeholder_ins
AFTER INSERT ON stages
WHEN NEW.max_score IS NULL
BEGIN
    UPDATE stages SET max_score = 100, max_score_final = 0 WHERE id = NEW.id;
END;

CREATE TRIGGER stages_max_placeholder_upd
AFTER UPDATE OF max_score ON stages
WHEN NEW.max_score IS NULL
BEGIN
    UPDATE stages SET max_score = 100, max_score_final = 0 WHERE id = NEW.id;
END;

ALTER TABLE user_olympiads ADD COLUMN max_score REAL CHECK (max_score IS NULL OR max_score > 0);

DROP TRIGGER user_olympiads_score_le_max_ins;
DROP TRIGGER user_olympiads_score_le_max_upd;
DROP TRIGGER user_olympiads_score_needs_max_ins;
DROP TRIGGER user_olympiads_score_needs_max_upd;

CREATE TRIGGER user_olympiads_score_le_max_ins
BEFORE INSERT ON user_olympiads
WHEN NEW.score IS NOT NULL
 AND NEW.score > coalesce(NEW.max_score, (SELECT max_score FROM stages WHERE id = NEW.stage_id))
BEGIN
    SELECT RAISE(ABORT, 'score exceeds stage max_score');
END;

CREATE TRIGGER user_olympiads_score_le_max_upd
BEFORE UPDATE OF score, stage_id, max_score ON user_olympiads
WHEN NEW.score IS NOT NULL
 AND NEW.score > coalesce(NEW.max_score, (SELECT max_score FROM stages WHERE id = NEW.stage_id))
BEGIN
    SELECT RAISE(ABORT, 'score exceeds stage max_score');
END;

CREATE TRIGGER user_olympiads_score_needs_max_ins
BEFORE INSERT ON user_olympiads
WHEN NEW.score IS NOT NULL
 AND coalesce(NEW.max_score, (SELECT max_score FROM stages WHERE id = NEW.stage_id)) IS NULL
BEGIN
    SELECT RAISE(ABORT, 'stage max_score is not set');
END;

CREATE TRIGGER user_olympiads_score_needs_max_upd
BEFORE UPDATE OF score, stage_id, max_score ON user_olympiads
WHEN NEW.score IS NOT NULL
 AND coalesce(NEW.max_score, (SELECT max_score FROM stages WHERE id = NEW.stage_id)) IS NULL
BEGIN
    SELECT RAISE(ABORT, 'stage max_score is not set');
END;

DROP TRIGGER points_log_check;
CREATE TRIGGER points_log_check
BEFORE INSERT ON points_log
BEGIN
    SELECT RAISE(ABORT, 'user_id does not match user_olympiad')
    WHERE NEW.user_id <> (SELECT user_id FROM user_olympiads WHERE id = NEW.user_olympiad_id);

    SELECT RAISE(ABORT, 'points require a written result')
    WHERE (SELECT score FROM user_olympiads WHERE id = NEW.user_olympiad_id) IS NULL;

    SELECT RAISE(ABORT, 'advanced flag is not set')
    WHERE NEW.event = 'advanced'
      AND (SELECT advanced FROM user_olympiads WHERE id = NEW.user_olympiad_id) <> 1;

    SELECT RAISE(ABORT, 'goal not achieved or points do not match goal tier')
    WHERE NEW.event = 'goal_achieved'
      AND NOT EXISTS (
          SELECT 1
          FROM user_olympiads uo JOIN stages s ON s.id = uo.stage_id
          WHERE uo.id = NEW.user_olympiad_id
            AND uo.goal_percent IS NOT NULL
            AND uo.score * 100.0 / coalesce(uo.max_score, s.max_score) >= uo.goal_percent
            AND NEW.points = CASE
                    WHEN uo.goal_percent >= 80 THEN 40
                    WHEN uo.goal_percent >= 60 THEN 30
                    WHEN uo.goal_percent >= 30 THEN 20
                    ELSE 10
                END
      );
END;

DROP VIEW v_user_results;
CREATE VIEW v_user_results AS
SELECT
    uo.id                 AS user_olympiad_id,
    uo.user_id,
    o.name                AS olympiad,
    sub.name              AS subject,
    s.name                AS stage,
    uo.status,
    uo.goal_percent,
    uo.score,
    coalesce(uo.max_score, s.max_score)                                   AS max_score,
    CASE WHEN uo.score IS NOT NULL
         THEN round(uo.score * 100.0 / coalesce(uo.max_score, s.max_score), 1) END AS result_percent,
    CASE WHEN uo.score IS NOT NULL AND uo.goal_percent IS NOT NULL
         THEN (uo.score * 100.0 / coalesce(uo.max_score, s.max_score) >= uo.goal_percent) END
                                                                          AS goal_achieved,
    CASE WHEN uo.score IS NOT NULL AND uo.goal_percent IS NOT NULL
         THEN (abs(uo.score * 100.0 / coalesce(uo.max_score, s.max_score) - uo.goal_percent) <= 5) END
                                                                          AS forecast_accurate,
    uo.advanced
FROM user_olympiads uo
JOIN stages    s   ON s.id   = uo.stage_id
JOIN olympiads o   ON o.id   = s.olympiad_id
JOIN subjects  sub ON sub.id = o.subject_id;

CREATE TABLE tickets (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    text         TEXT NOT NULL CHECK (length(trim(text)) > 0),
    status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'closed')),
    answer       TEXT,
    answered_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE broadcasts (
    id          INTEGER PRIMARY KEY,
    admin_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    text        TEXT NOT NULL,
    sent        INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_user_olympiads_user      ON user_olympiads(user_id);
CREATE INDEX idx_search_log_dim           ON search_log(dim, value);
CREATE INDEX idx_tickets_user             ON tickets(user_id, created_at);
CREATE INDEX idx_tickets_status           ON tickets(status);

PRAGMA user_version = 2;
COMMIT;
"""


def _script(sql):
    def run(con):
        try:
            con.executescript(sql)
        except Exception:
            if con.in_transaction:
                con.rollback()
            raise
    return run


MIGRATIONS = {1: _v1, 2: _script(_V2)}


def version(con):
    return con.execute('PRAGMA user_version').fetchone()[0]


def migrate(con):
    """Приводит базу к последней версии. Повторный вызов ничего не делает."""
    v = version(con)
    if v > LATEST:
        raise RuntimeError(f'База версии {v} новее, чем знает бот ({LATEST}). Обновите код бота.')
    for n in range(v + 1, LATEST + 1):
        MIGRATIONS[n](con)


def seed_test(con):
    """Тестовые олимпиады ТЕСТ1–ТЕСТ3 (скрипт идемпотентный)."""
    con.executescript((DB_DIR / 'seed_test.sql').read_text(encoding='utf-8'))
