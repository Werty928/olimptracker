-- Олимпиадный трекер: схема базы SQLite.
--
-- Это полная текущая схема: по ней создаётся новая база. Существующие базы приводятся к ней
-- миграциями из bot/migrate.py (номер версии хранится в PRAGMA user_version). Меняя схему,
-- добавьте миграцию туда же: тест test_logic.MigrationTest сверяет обе схемы.
--
-- Внешние ключи в SQLite выключены по умолчанию. Каждое соединение должно
-- выполнять:  PRAGMA foreign_keys = ON;
--
-- Даты хранятся как TEXT в формате ISO 8601 ('YYYY-MM-DD'),
-- метки времени как 'YYYY-MM-DD HH:MM:SS' в UTC.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- Справочники
-- ---------------------------------------------------------------------------

CREATE TABLE universities (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    short_name  TEXT UNIQUE,
    url         TEXT
);

CREATE TABLE faculties (
    id             INTEGER PRIMARY KEY,
    university_id  INTEGER NOT NULL REFERENCES universities(id) ON DELETE CASCADE,
    name           TEXT NOT NULL CHECK (length(trim(name)) > 0),
    UNIQUE (university_id, name)
);

CREATE TABLE subjects (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0)
);

-- Одна строка = одна олимпиада по одному профилю (предмету) в одном учебном
-- году. Уровень в перечне Минобрнауки задаётся для каждого профиля отдельно,
-- поэтому, например, «Ломоносов» по математике и по химии — две строки.
CREATE TABLE olympiads (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL CHECK (length(trim(name)) > 0),
    subject_id     INTEGER NOT NULL REFERENCES subjects(id),
    level          INTEGER NOT NULL CHECK (level BETWEEN 1 AND 3),
    url            TEXT,
    source_url     TEXT NOT NULL,           -- откуда взяты данные
    checked_at     TEXT CHECK (checked_at IS NULL OR date(checked_at) IS checked_at),
                                            -- дата сверки с источником; NULL = не сверено
    academic_year  TEXT NOT NULL CHECK (
        academic_year GLOB '[0-9][0-9][0-9][0-9]/[0-9][0-9]'
        AND CAST(substr(academic_year, 6, 2) AS INTEGER)
            = (CAST(substr(academic_year, 1, 4) AS INTEGER) + 1) % 100
    ),                                      -- '2026/27'
    UNIQUE (name, subject_id, academic_year)
);

-- Этапы олимпиады. next_stage_id указывает на этап той же олимпиады:
-- это гарантирует составной внешний ключ (olympiad_id, next_stage_id).
--
-- Максимальный балл есть у каждого этапа. Пока настоящий не известен, триггеры ниже ставят
-- условный 100 и max_score_final = 0 («уточняется»). Тогда бот просит у участника его максимум
-- и хранит его в user_olympiads.max_score, а общий максимум этапа участники не меняют.
-- Парсер записывает настоящий максимум так:
--     UPDATE stages SET max_score = 60, max_score_final = 1 WHERE id = ...;
CREATE TABLE stages (
    id               INTEGER PRIMARY KEY,
    olympiad_id      INTEGER NOT NULL REFERENCES olympiads(id) ON DELETE CASCADE,
    stage_number     INTEGER NOT NULL CHECK (stage_number >= 1),
    name             TEXT NOT NULL CHECK (length(trim(name)) > 0),
    reg_start        TEXT CHECK (reg_start  IS NULL OR date(reg_start)  IS reg_start),
    reg_end          TEXT CHECK (reg_end    IS NULL OR date(reg_end)    IS reg_end),
    start_date       TEXT CHECK (start_date IS NULL OR date(start_date) IS start_date),
    end_date         TEXT CHECK (end_date   IS NULL OR date(end_date)   IS end_date),
    max_score        REAL CHECK (max_score IS NULL OR max_score > 0),
    next_stage_id    INTEGER,
    max_score_final  INTEGER NOT NULL DEFAULT 1 CHECK (max_score_final IN (0, 1)),
    UNIQUE (olympiad_id, stage_number),
    UNIQUE (olympiad_id, id),
    FOREIGN KEY (olympiad_id, next_stage_id)
        REFERENCES stages(olympiad_id, id),
    -- ON DELETE SET NULL здесь нельзя: он обнулил бы и olympiad_id.
    -- Перед удалением этапа нужно снять ссылку на него вручную.
    CHECK (next_stage_id IS NULL OR next_stage_id <> id),
    CHECK (reg_start  IS NULL OR reg_end  IS NULL OR reg_start  <= reg_end),
    CHECK (start_date IS NULL OR end_date IS NULL OR start_date <= end_date),
    CHECK (reg_start  IS NULL OR start_date IS NULL OR reg_start <= start_date)
);

-- Следующий этап должен иметь больший порядковый номер (исключает циклы).
CREATE TRIGGER stages_next_order_ins
BEFORE INSERT ON stages
WHEN NEW.next_stage_id IS NOT NULL
 AND (SELECT stage_number FROM stages WHERE id = NEW.next_stage_id) <= NEW.stage_number
BEGIN
    SELECT RAISE(ABORT, 'next stage must have a greater stage_number');
END;

CREATE TRIGGER stages_next_order_upd
BEFORE UPDATE OF next_stage_id, stage_number ON stages
WHEN NEW.next_stage_id IS NOT NULL
 AND (SELECT stage_number FROM stages WHERE id = NEW.next_stage_id) <= NEW.stage_number
BEGIN
    SELECT RAISE(ABORT, 'next stage must have a greater stage_number');
END;

-- Этап без максимального балла получает условный (100, «уточняется»).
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

-- Льгота при поступлении: олимпиада (профиль) + факультет.
--   benefit_type:   'bvi' — без вступительных испытаний,
--                   '100' — приравнивание к 100 баллам по профильному предмету.
--   diploma_degree: 'winner' — нужен диплом победителя,
--                   'prize'  — подходит диплом призёра (и, значит, победителя).
--   grade_from..grade_to — классы, в которых должен быть получен диплом.
CREATE TABLE olympiad_benefits (
    id              INTEGER PRIMARY KEY,
    olympiad_id     INTEGER NOT NULL REFERENCES olympiads(id) ON DELETE CASCADE,
    faculty_id      INTEGER NOT NULL REFERENCES faculties(id) ON DELETE CASCADE,
    benefit_type    TEXT NOT NULL CHECK (benefit_type IN ('bvi', '100')),
    diploma_degree  TEXT NOT NULL CHECK (diploma_degree IN ('winner', 'prize')),
    grade_from      INTEGER NOT NULL CHECK (grade_from BETWEEN 1 AND 11),
    grade_to        INTEGER NOT NULL CHECK (grade_to   BETWEEN 1 AND 11),
    source_url      TEXT NOT NULL,
    checked_at      TEXT CHECK (checked_at IS NULL OR date(checked_at) IS checked_at),
    CHECK (grade_from <= grade_to),
    UNIQUE (olympiad_id, faculty_id, benefit_type, diploma_degree)
);

-- ---------------------------------------------------------------------------
-- Пользователи и их участие
-- ---------------------------------------------------------------------------

-- Админы: владельцы из ADMIN_CHAT_IDS в bot/.env (бот выставляет им is_admin при запуске,
-- снять их через бота нельзя) и назначенные владельцами или другими админами.
--   blocked: 1, если бот не может писать пользователю (заблокировал бота). Сбрасывается,
--            когда пользователь снова пишет боту.
CREATE TABLE users (
    id             INTEGER PRIMARY KEY,
    chat_id        INTEGER NOT NULL UNIQUE,
    first_seen_at  TEXT NOT NULL DEFAULT (datetime('now')),
    timezone       TEXT NOT NULL DEFAULT 'Europe/Moscow'
                   CHECK (length(timezone) > 0),  -- имя IANA; проверяется в коде через zoneinfo
    is_admin       INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    last_seen      TEXT,
    notify         INTEGER NOT NULL DEFAULT 1 CHECK (notify IN (0, 1)),
    blocked        INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1)),
    username       TEXT,
    first_name     TEXT
);

-- Участие пользователя в этапе олимпиады.
--   status: 'registered' — записался, 'written' — написал, 'skipped' — пропустил.
--   goal_percent: цель в процентах от максимума (10–100), необязательна.
--   score: результат в баллах; вводится только для status = 'written'.
--   max_score: максимум, который назвал участник, если у этапа максимум ещё уточняется.
--              Процент считается от coalesce(user_olympiads.max_score, stages.max_score).
--   advanced: 1, если пользователь вышел в следующий этап.
CREATE TABLE user_olympiads (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    stage_id      INTEGER NOT NULL REFERENCES stages(id) ON DELETE RESTRICT,
    status        TEXT NOT NULL DEFAULT 'registered'
                  CHECK (status IN ('registered', 'written', 'skipped')),
    goal_percent  INTEGER CHECK (goal_percent IS NULL OR goal_percent BETWEEN 10 AND 100),
    score         REAL CHECK (score IS NULL OR score >= 0),
    advanced      INTEGER NOT NULL DEFAULT 0 CHECK (advanced IN (0, 1)),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    max_score     REAL CHECK (max_score IS NULL OR max_score > 0),
    UNIQUE (user_id, stage_id),
    CHECK (score IS NULL OR status = 'written'),
    CHECK (advanced = 0 OR status = 'written')
);

-- Результат не может превышать максимальный балл (участника или этапа).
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

-- Без максимального балла не посчитать процент, поэтому результат без него не принимается.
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

-- Выход в следующий этап возможен, только если у этапа есть следующий.
CREATE TRIGGER user_olympiads_advanced_needs_next_ins
BEFORE INSERT ON user_olympiads
WHEN NEW.advanced = 1
 AND (SELECT next_stage_id FROM stages WHERE id = NEW.stage_id) IS NULL
BEGIN
    SELECT RAISE(ABORT, 'stage has no next stage');
END;

CREATE TRIGGER user_olympiads_advanced_needs_next_upd
BEFORE UPDATE OF advanced, stage_id ON user_olympiads
WHEN NEW.advanced = 1
 AND (SELECT next_stage_id FROM stages WHERE id = NEW.stage_id) IS NULL
BEGIN
    SELECT RAISE(ABORT, 'stage has no next stage');
END;

CREATE TRIGGER user_olympiads_touch
AFTER UPDATE ON user_olympiads
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE user_olympiads SET updated_at = datetime('now') WHERE id = NEW.id;
END;

-- Журнал очков. Таблица начисления:
--   participation  +5         введён результат
--   goal_achieved  +10/20/30/40 по ступени цели: 10–29 %, 30–59 %, 60–79 %, 80–100 %
--   advanced       +20        выход в следующий этап
-- Каждое событие начисляется не более одного раза на участие (UNIQUE).
CREATE TABLE points_log (
    id                INTEGER PRIMARY KEY,
    user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    user_olympiad_id  INTEGER NOT NULL REFERENCES user_olympiads(id) ON DELETE CASCADE,
    event             TEXT NOT NULL
                      CHECK (event IN ('participation', 'goal_achieved', 'advanced')),
    points            INTEGER NOT NULL,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_olympiad_id, event),
    CHECK (
        (event = 'participation' AND points = 5)
     OR (event = 'goal_achieved' AND points IN (10, 20, 30, 40))
     OR (event = 'advanced'      AND points = 20)
    )
);

-- Запись в журнале должна относиться к участию того же пользователя,
-- а очки за цель — соответствовать ступени цели и её фактическому достижению.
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

CREATE TRIGGER points_log_no_update
BEFORE UPDATE ON points_log
BEGIN
    SELECT RAISE(ABORT, 'points_log is append-only');
END;

-- Отправленные напоминания: перезапуск бота не приводит к повторным.
CREATE TABLE notifications_log (
    user_olympiad_id INTEGER NOT NULL REFERENCES user_olympiads(id) ON DELETE CASCADE,
    kind             TEXT NOT NULL CHECK (kind IN ('reg', 'eve', 'day', 'result')),
    sent_at          TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_olympiad_id, kind)
);

-- Что ищут пользователи (для статистики админа).
CREATE TABLE search_log (
    id       INTEGER PRIMARY KEY,
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    dim      TEXT NOT NULL CHECK (dim IN ('uni', 'fac', 'subj', 'olymp')),
    value    TEXT NOT NULL,
    at       TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- Поддержка и рассылки
-- ---------------------------------------------------------------------------

-- Заявка в поддержку. 'open' — ждёт ответа, 'answered' — админ ответил, 'closed' — закрыта.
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

-- Журнал рассылок админов.
CREATE TABLE broadcasts (
    id          INTEGER PRIMARY KEY,
    admin_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    text        TEXT NOT NULL,
    sent        INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- Индексы для частых запросов бота
-- ---------------------------------------------------------------------------

CREATE INDEX idx_faculties_university     ON faculties(university_id);
CREATE INDEX idx_olympiads_subject_year   ON olympiads(subject_id, academic_year);
CREATE INDEX idx_benefits_faculty         ON olympiad_benefits(faculty_id);
CREATE INDEX idx_benefits_olympiad        ON olympiad_benefits(olympiad_id);
CREATE INDEX idx_stages_reg_end           ON stages(reg_end);
CREATE INDEX idx_stages_start_date        ON stages(start_date);
CREATE INDEX idx_user_olympiads_stage     ON user_olympiads(stage_id);
CREATE INDEX idx_points_log_user          ON points_log(user_id);
CREATE INDEX idx_user_olympiads_user      ON user_olympiads(user_id);
CREATE INDEX idx_search_log_dim           ON search_log(dim, value);
CREATE INDEX idx_tickets_user             ON tickets(user_id, created_at);
CREATE INDEX idx_tickets_status           ON tickets(status);

-- ---------------------------------------------------------------------------
-- Представление для личного кабинета.
-- Процент результата и точность самооценки считаются на лету, не хранятся.
-- Прогноз точен, если результат отличается от цели не более чем на 5 п. п.
-- ---------------------------------------------------------------------------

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
