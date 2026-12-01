-- Тестовые данные для демонстрации бота: вуз ТЕСТ, факультет ТЕСТ, олимпиады ТЕСТ1-ТЕСТ3.
-- Скрипт идемпотентный: повторный запуск ничего не дублирует и не перезаписывает.
-- Основной бот добавляет и показывает их, только если в bot/.env задано SEED_TEST=1. При SEED_TEST=0
-- (по умолчанию) тестовые данные в базе могут лежать, но бот их не показывает и по ним не напоминает.

INSERT OR IGNORE INTO universities (name, short_name, url) VALUES ('ТЕСТ', 'ТЕСТ', NULL);

INSERT OR IGNORE INTO faculties (university_id, name)
SELECT id, 'ТЕСТ' FROM universities WHERE short_name = 'ТЕСТ';

INSERT OR IGNORE INTO subjects (name) VALUES ('Тест');

INSERT OR IGNORE INTO olympiads (name, subject_id, level, url, source_url, checked_at, academic_year)
SELECT t.n, (SELECT id FROM subjects WHERE name = 'Тест'), 3, NULL,
       'тестовые данные для демонстрации', date('now'), '2026/27'
FROM (SELECT 'ТЕСТ1' AS n UNION ALL SELECT 'ТЕСТ2' UNION ALL SELECT 'ТЕСТ3') t;

-- Один этап на олимпиаду. Регистрация закрывается за 2 дня до олимпиады, максимум 100 баллов.
INSERT OR IGNORE INTO stages (olympiad_id, stage_number, name, reg_start, reg_end, start_date, end_date,
                              max_score, max_score_final)
SELECT o.id, 1, 'Тестовый этап', d.reg_start, d.reg_end, d.day, d.day, 100, 1
FROM olympiads o
JOIN (SELECT 'ТЕСТ1' AS n, '2026-11-10' AS reg_start, '2026-11-18' AS reg_end, '2026-11-20' AS day
      UNION ALL SELECT 'ТЕСТ2', '2026-11-20', '2026-12-02', '2026-12-04'
      UNION ALL SELECT 'ТЕСТ3', '2027-02-01', '2027-02-27', '2027-03-01') d ON d.n = o.name
WHERE o.source_url = 'тестовые данные для демонстрации';

INSERT OR IGNORE INTO olympiad_benefits
    (olympiad_id, faculty_id, benefit_type, diploma_degree, grade_from, grade_to, source_url, checked_at)
SELECT o.id, f.id, 'bvi', 'prize', 10, 11, 'тестовые данные для демонстрации', date('now')
FROM olympiads o
JOIN faculties f ON f.name = 'ТЕСТ'
JOIN universities u ON u.id = f.university_id AND u.short_name = 'ТЕСТ'
WHERE o.source_url = 'тестовые данные для демонстрации';
