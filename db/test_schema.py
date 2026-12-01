"""Проверка schema.sql и seed_msu.sql: загрузка и ограничения целостности.

Запуск:  python db/test_schema.py
"""
import sqlite3
import unittest
from pathlib import Path

HERE = Path(__file__).parent


def connect():
    con = sqlite3.connect(':memory:')
    con.execute('PRAGMA foreign_keys = ON')
    con.executescript((HERE / 'schema.sql').read_text(encoding='utf-8'))
    con.executescript((HERE / 'seed_msu.sql').read_text(encoding='utf-8'))
    return con


class SeedTest(unittest.TestCase):
    def setUp(self):
        self.con = connect()

    def q(self, sql, *a):
        return self.con.execute(sql, a).fetchall()

    def test_seed_loaded(self):
        self.assertEqual(self.q('SELECT count(*) FROM universities')[0][0], 1)
        self.assertGreater(self.q('SELECT count(*) FROM faculties')[0][0], 30)
        self.assertGreater(self.q('SELECT count(*) FROM olympiad_benefits')[0][0], 100)
        self.assertEqual(self.q('PRAGMA foreign_key_check'), [])

    def test_known_benefit(self):
        # Ломоносов, математика, мехмат: БВИ победителям и призёрам (стр. 2 документа МГУ).
        rows = self.q("""
            SELECT b.benefit_type, b.diploma_degree FROM olympiad_benefits b
            JOIN olympiads o ON o.id = b.olympiad_id
            JOIN subjects s ON s.id = o.subject_id
            JOIN faculties f ON f.id = b.faculty_id
            WHERE o.name = 'Олимпиада школьников «Ломоносов»' AND s.name = 'Математика'
              AND f.name = 'Механико-математический факультет'""")
        self.assertIn(('bvi', 'prize'), rows)

    def test_stage_chain_same_olympiad(self):
        bad = self.q("""SELECT a.id FROM stages a JOIN stages b ON b.id = a.next_stage_id
                        WHERE a.olympiad_id <> b.olympiad_id OR b.stage_number <= a.stage_number""")
        self.assertEqual(bad, [])


class ConstraintTest(unittest.TestCase):
    def setUp(self):
        self.con = connect()
        c = self.con
        c.execute("INSERT INTO users (id, chat_id) VALUES (1, 111), (2, 222)")
        # Этап с максимальным баллом и следующим этапом.
        c.execute("UPDATE stages SET max_score = 100 WHERE id IN (1, 2)")
        self.s1 = 1
        self.assertIsNotNone(c.execute('SELECT next_stage_id FROM stages WHERE id = 1').fetchone()[0])

    def bad(self, sql, *a):
        with self.assertRaises(sqlite3.DatabaseError, msg=sql):
            self.con.execute(sql, a)

    def add(self, **kw):
        cols = ', '.join(kw)
        self.con.execute(f'INSERT INTO user_olympiads ({cols}) VALUES ({", ".join("?" * len(kw))})',
                         tuple(kw.values()))
        return self.con.execute('SELECT last_insert_rowid()').fetchone()[0]

    def test_goal_range(self):
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, goal_percent) VALUES (1, 1, 5)")
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, goal_percent) VALUES (1, 1, 101)")
        self.add(user_id=1, stage_id=1, goal_percent=10)

    def test_status_and_score(self):
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, status) VALUES (1, 1, 'done')")
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, score) VALUES (1, 1, 50)")  # не 'written'
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, status, score) VALUES (1, 1, 'written', 101)")
        # Этап без максимального балла получает условный 100 («уточняется»), а не NULL.
        self.assertEqual(self.con.execute('SELECT count(*) FROM stages WHERE max_score IS NULL').fetchone()[0], 0)
        self.assertEqual(self.con.execute('SELECT max_score, max_score_final FROM stages WHERE id = 5').fetchone(), (100.0, 0))
        # Результат выше своего максимума участника не принимается.
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, status, score, max_score) "
                 "VALUES (1, 5, 'written', 61, 60)")

    def test_unique_and_fk(self):
        self.add(user_id=1, stage_id=1)
        self.bad("INSERT INTO user_olympiads (user_id, stage_id) VALUES (1, 1)")
        self.bad("INSERT INTO user_olympiads (user_id, stage_id) VALUES (99, 1)")
        self.bad("INSERT INTO users (chat_id) VALUES (111)")

    def test_advanced_needs_next(self):
        last = self.con.execute('SELECT id FROM stages WHERE next_stage_id IS NULL LIMIT 1').fetchone()[0]
        self.con.execute('UPDATE stages SET max_score = 100 WHERE id = ?', (last,))
        self.bad("INSERT INTO user_olympiads (user_id, stage_id, status, score, advanced) "
                 "VALUES (1, ?, 'written', 10, 1)", last)  # у этапа нет следующего
        self.add(user_id=1, stage_id=1, status='written', score=10, advanced=1)

    def test_points(self):
        c = self.con
        uo = self.add(user_id=1, stage_id=1, status='written', goal_percent=70, score=72, advanced=1)
        c.execute("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'participation', 5)", (uo,))
        self.bad("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'goal_achieved', 40)", uo)
        c.execute("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'goal_achieved', 30)", (uo,))
        c.execute("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'advanced', 20)", (uo,))
        self.bad("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'participation', 5)", uo)
        self.bad("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (2, ?, 'participation', 5)", uo)
        self.bad("UPDATE points_log SET points = 5")
        total = c.execute('SELECT sum(points) FROM points_log WHERE user_id = 1').fetchone()[0]
        self.assertEqual(total, 55)  # 5 + 30 + 20

    def test_goal_not_achieved(self):
        uo = self.add(user_id=1, stage_id=1, status='written', goal_percent=70, score=55)
        self.bad("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'goal_achieved', 30)", uo)

    def test_points_value(self):
        uo = self.add(user_id=1, stage_id=1, status='written', score=50)
        self.bad("INSERT INTO points_log (user_id, user_olympiad_id, event, points) VALUES (1, ?, 'participation', 7)", uo)

    def test_view_accuracy(self):
        self.add(user_id=1, stage_id=1, status='written', goal_percent=70, score=72)
        r = self.con.execute('SELECT result_percent, goal_achieved, forecast_accurate FROM v_user_results').fetchone()
        self.assertEqual(r, (72.0, 1, 1))

    def test_stage_dates_and_next(self):
        self.bad("UPDATE stages SET start_date = '2026-13-01' WHERE id = 1")
        self.bad("UPDATE stages SET start_date = '2026-12-10', end_date = '2026-12-01' WHERE id = 1")
        self.bad("UPDATE stages SET next_stage_id = 1 WHERE id = 2")  # назад по порядку
        other = self.con.execute('SELECT id FROM stages WHERE olympiad_id <> 1 LIMIT 1').fetchone()[0]
        self.bad("UPDATE stages SET next_stage_id = ? WHERE id = 1", other)  # чужая олимпиада

    def test_academic_year(self):
        self.bad("UPDATE olympiads SET academic_year = '2026/28' WHERE id = 1")
        self.bad("UPDATE olympiads SET level = 4 WHERE id = 1")

    def test_benefit_checks(self):
        self.bad("INSERT INTO olympiad_benefits (olympiad_id, faculty_id, benefit_type, diploma_degree, "
                 "grade_from, grade_to, source_url) VALUES (1, 1, 'bvi', 'winner', 11, 10, 'x')")
        self.bad("INSERT INTO olympiad_benefits (olympiad_id, faculty_id, benefit_type, diploma_degree, "
                 "grade_from, grade_to, source_url) VALUES (1, 1, 'free', 'winner', 10, 11, 'x')")


if __name__ == '__main__':
    unittest.main()
