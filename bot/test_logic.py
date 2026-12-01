"""Логика бота на настоящей базе (новой, из schema.sql и seed_msu.sql), без Telegram.

Запуск:  python -m unittest test_logic   (из папки bot)
"""
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

import antispam
import logic
import migrate

HERE = Path(__file__).resolve().parent
DB = HERE.parent / 'db'
FAR_PAST = date(2026, 1, 1)  # «сегодня», при котором все этапы сида ещё впереди


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / 't.db'
        self.con = logic.connect(self.path)
        self.u = logic.ensure_user(self.con, 12345, 'kid', 'Петя')

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def stage(self, olymp='Олимпиада школьников «Ломоносов»', subject='Математика', number=1):
        return self.con.execute("""SELECT s.id FROM stages s JOIN olympiads o ON o.id = s.olympiad_id
                                   JOIN subjects sub ON sub.id = o.subject_id
                                   WHERE o.name = ? AND sub.name = ? AND s.stage_number = ?""",
                                (olymp, subject, number)).fetchone()[0]

    def reg(self, stage_id):
        logic.register(self.con, self.u, stage_id, FAR_PAST)
        return self.con.execute('SELECT id FROM user_olympiads WHERE user_id = ? AND stage_id = ?',
                                (self.u, stage_id)).fetchone()[0]


class Scenario(Base):
    def test_full_cycle(self):
        c = self.con
        uo = self.reg(self.stage())
        with self.assertRaises(logic.UserError):
            logic.register(c, self.u, self.stage(), FAR_PAST)

        for bad in (5, 101):
            with self.assertRaises(logic.UserError):
                logic.set_goal(c, self.u, uo, bad)
        logic.set_goal(c, self.u, uo, 70)

        # Максимум этапа уточняется: без своего максимума результат не принимается.
        with self.assertRaises(logic.UserError):
            logic.record_result(c, self.u, uo, 72)
        self.assertEqual(logic.record_result(c, self.u, uo, 72, 100),
                         [('participation', 5), ('goal_achieved', 30)])
        with self.assertRaises(logic.UserError):
            logic.record_result(c, self.u, uo, 80, 100)  # повторно нельзя

        logic.mark_advanced(c, self.u, uo)
        with self.assertRaises(logic.UserError):
            logic.mark_advanced(c, self.u, uo)
        mine = logic.my_olympiads(c, self.u)
        self.assertEqual([m['stage'] for m in mine], ['Отборочный этап', 'Заключительный этап'])
        logic.record_result(c, self.u, mine[1]['id'], 10, 100)
        with self.assertRaises(logic.UserError):  # у заключительного этапа нет следующего
            logic.mark_advanced(c, self.u, mine[1]['id'])

        s = logic.stats(c, self.u)
        self.assertEqual(s['points'], 60)  # 5 + 30 + 20 + 5
        self.assertEqual((s['goals_hit'], s['goals_set'], s['accurate']), (1, 1, 1))

    def test_goal_missed_and_skip(self):
        c = self.con
        st = [r[0] for r in c.execute('SELECT id FROM stages WHERE next_stage_id IS NOT NULL LIMIT 2')]
        a, b = (self.reg(s) for s in st)
        logic.set_goal(c, self.u, a, 70)
        self.assertEqual(logic.record_result(c, self.u, a, 55, 100), [('participation', 5)])
        logic.skip(c, self.u, b)
        with self.assertRaises(logic.UserError):
            logic.mark_advanced(c, self.u, b)
        self.assertEqual(logic.stats(c, self.u)['points'], 5)

    def test_other_users_record(self):
        uo = self.reg(self.stage())
        other = logic.ensure_user(self.con, 999)
        for fn in (lambda: logic.set_goal(self.con, other, uo, 50),
                   lambda: logic.record_result(self.con, other, uo, 1, 1),
                   lambda: logic.unregister(self.con, other, uo),
                   lambda: logic.skip(self.con, other, uo),
                   lambda: logic.entry(self.con, other, uo)):
            with self.assertRaises(logic.UserError):
                fn()

    def test_reopen_keeps_data(self):
        self.reg(self.stage())
        self.con.close()
        self.con = logic.connect(self.path)
        self.assertEqual(len(logic.my_olympiads(self.con, self.u)), 1)


class MaxScore(Base):
    """Максимальный балл: у этапа всегда есть, участники общий максимум не меняют."""

    def test_every_stage_has_max(self):
        self.assertEqual(self.con.execute('SELECT count(*) FROM stages WHERE max_score IS NULL').fetchone()[0], 0)
        self.assertGreater(self.con.execute('SELECT count(*) FROM stages WHERE max_score_final = 0').fetchone()[0], 0)

    def test_user_max_does_not_change_stage(self):
        sid = self.stage()
        uo = self.reg(sid)
        logic.record_result(self.con, self.u, uo, 1, 1)  # «вредный» ввод 1/1
        self.assertEqual(self.con.execute('SELECT max_score, max_score_final FROM stages WHERE id = ?',
                                          (sid,)).fetchone()[:], (100.0, 0))
        # Другой участник того же этапа вводит свой результат как обычно.
        other = logic.ensure_user(self.con, 555)
        logic.register(self.con, other, sid, FAR_PAST)
        uo2 = self.con.execute('SELECT id FROM user_olympiads WHERE user_id = ?', (other,)).fetchone()[0]
        logic.set_goal(self.con, other, uo2, 70)
        self.assertEqual(logic.record_result(self.con, other, uo2, 45, 60),
                         [('participation', 5), ('goal_achieved', 30)])
        r = logic.my_olympiads(self.con, other)[0]
        self.assertEqual((r['max_score'], r['result_percent']), (60.0, 75.0))

    def test_final_max_used_and_user_max_ignored(self):
        sid = self.stage()
        self.con.execute('UPDATE stages SET max_score = 60, max_score_final = 1 WHERE id = ?', (sid,))
        uo = self.reg(sid)
        with self.assertRaises(logic.UserError):
            logic.record_result(self.con, self.u, uo, 61)
        logic.record_result(self.con, self.u, uo, 30, 1000)  # чужой максимум не принимается
        r = logic.my_olympiads(self.con, self.u)[0]
        self.assertEqual((r['max_score'], r['result_percent']), (60.0, 50.0))
        self.assertIsNone(self.con.execute('SELECT max_score FROM user_olympiads WHERE id = ?', (uo,)).fetchone()[0])

    def test_absurd_numbers(self):
        uo = self.reg(self.stage())
        for score, mx in ((float('inf'), 100), (1, float('inf')), (1, 10 ** 9), (1, 0), (-1, 100), (101, 100)):
            with self.assertRaises(logic.UserError, msg=(score, mx)):
                logic.record_result(self.con, self.u, uo, score, mx)

    def test_parser_sets_null_gets_placeholder(self):
        sid = self.stage()
        self.con.execute('UPDATE stages SET max_score = NULL WHERE id = ?', (sid,))
        self.assertEqual(self.con.execute('SELECT max_score, max_score_final FROM stages WHERE id = ?',
                                          (sid,)).fetchone()[:], (100.0, 0))


class Stages(Base):
    def test_state_and_target(self):
        s = {'reg_end': '2026-11-10', 'start_date': '2026-11-20', 'end_date': None}
        self.assertEqual(logic.stage_state(s, date(2026, 11, 1)), 'open')
        self.assertEqual(logic.stage_state(s, date(2026, 11, 15)), 'reg_closed')
        self.assertEqual(logic.stage_state(s, date(2026, 11, 20)), 'reg_closed')
        self.assertEqual(logic.stage_state(s, date(2026, 11, 21)), 'passed')
        self.assertEqual(logic.stage_state({'reg_end': None, 'start_date': None, 'end_date': None},
                                           date(2030, 1, 1)), 'open')
        stages = [s | {'id': 1}, {'id': 2, 'reg_end': None, 'start_date': '2027-02-01', 'end_date': None}]
        self.assertEqual(logic.target_stage(stages, date(2026, 12, 1))['id'], 2)
        self.assertEqual(logic.target_stage(stages, date(2027, 3, 1))['id'], 2)  # всё прошло: последний

    def test_cannot_register_past_stage(self):
        sid = self.stage()
        with self.assertRaises(logic.UserError):
            logic.register(self.con, self.u, sid, date(2030, 1, 1))
        with self.assertRaises(logic.UserError):
            logic.register(self.con, self.u, 10 ** 9, FAR_PAST)


class Admins(Base):
    def test_first_user_is_not_admin(self):
        self.assertFalse(logic.is_admin(self.con, self.u))

    def test_owners_and_grant_revoke(self):
        logic.sync_owners(self.con, [12345])
        self.assertTrue(logic.is_admin(self.con, self.u))
        with self.assertRaises(logic.UserError):  # владельца снять нельзя
            logic.revoke_admin(self.con, self.u, {12345})
        row, was = logic.grant_admin(self.con, 777)
        self.assertFalse(was)
        self.assertTrue(logic.is_admin(self.con, row['id']))
        self.assertTrue(logic.grant_admin(self.con, 777)[1])
        logic.revoke_admin(self.con, row['id'], {12345})
        self.assertFalse(logic.is_admin(self.con, row['id']))
        with self.assertRaises(logic.UserError):
            logic.revoke_admin(self.con, row['id'], {12345})

    def test_find_user(self):
        self.assertEqual(logic.find_user(self.con, '@KID')['id'], self.u)
        self.assertEqual(logic.find_user(self.con, '12345')['id'], self.u)
        self.assertEqual(logic.find_user(self.con, '4242')['chat_id'], 4242)  # ещё не писал боту
        for bad in ('@nobody_here', "x' OR 1=1 --", 'drop table', '@a'):
            with self.assertRaises(logic.UserError):
                logic.find_user(self.con, bad)

    def test_blocked_reset_on_message(self):
        logic.mark_blocked(self.con, 12345)
        self.assertNotIn(12345, logic.broadcast_targets(self.con))
        logic.ensure_user(self.con, 12345)
        self.assertIn(12345, logic.broadcast_targets(self.con))


class Tickets(Base):
    def test_lifecycle(self):
        t = logic.create_ticket(self.con, self.u, '  Кнопка не работает  ')
        self.assertEqual(logic.ticket(self.con, t)['text'], 'Кнопка не работает')
        self.assertEqual([r['id'] for r in logic.open_tickets(self.con)], [t])
        admin = logic.ensure_user(self.con, 1)
        logic.answer_ticket(self.con, t, admin, 'Починили')
        self.assertEqual(logic.ticket(self.con, t)['status'], 'answered')
        self.assertEqual(logic.open_tickets(self.con), [])
        logic.close_ticket(self.con, t)
        with self.assertRaises(logic.UserError):
            logic.answer_ticket(self.con, t, admin, 'ещё')

    def test_limits(self):
        for bad in ('', '   ', 'x' * (logic.TICKET_MAX_LEN + 1)):
            with self.assertRaises(logic.UserError):
                logic.create_ticket(self.con, self.u, bad)
        for i in range(logic.TICKETS_PER_HOUR):
            logic.create_ticket(self.con, self.u, f'баг {i}')
        with self.assertRaises(logic.UserError):
            logic.create_ticket(self.con, self.u, 'ещё баг')
        with self.assertRaises(logic.UserError):
            logic.check_ticket_quota(self.con, self.u)
        # Через час лимит в час снимается, но открытых заявок не больше TICKETS_OPEN_MAX.
        self.con.execute("UPDATE tickets SET created_at = datetime('now', '-2 hours')")
        for i in range(logic.TICKETS_OPEN_MAX - logic.TICKETS_PER_HOUR):
            logic.create_ticket(self.con, self.u, f'ещё {i}')
        self.con.execute("UPDATE tickets SET created_at = datetime('now', '-2 hours')")
        with self.assertRaises(logic.UserError):
            logic.create_ticket(self.con, self.u, 'слишком много')


class Antispam(unittest.TestCase):
    def test_burst_then_mute_then_escalate(self):
        now = [0.0]
        lim = antispam.Limiter(rate=1, burst=3, mutes=(10, 60), forgive=100, clock=lambda: now[0])
        self.assertEqual([lim.hit('u')[0] for _ in range(3)], ['ok'] * 3)
        self.assertEqual(lim.hit('u'), ('warn', 10))
        self.assertEqual(lim.hit('u')[0], 'drop')
        self.assertEqual(lim.hit('other')[0], 'ok')  # другие пользователи не страдают
        now[0] = 11
        self.assertEqual(lim.hit('u')[0], 'ok')  # жетоны восполнились за паузу
        for _ in range(5):
            r = lim.hit('u')
        self.assertEqual(r[0], 'drop')
        self.assertEqual(lim.state['u'].muted_until, 11 + 60)  # второй флуд: пауза длиннее
        now[0] = 1000
        lim.prune()
        self.assertNotIn('u', lim.state)

    def test_normal_use_never_limited(self):
        now = [0.0]
        lim = antispam.Limiter(clock=lambda: now[0])
        for _ in range(300):  # нажатие раз в полторы секунды — пять минут подряд
            self.assertEqual(lim.hit('u')[0], 'ok')
            now[0] += 1.5


class MigrationTest(unittest.TestCase):
    """База версии 0 (до 17.11.2026) после миграций совпадает с новой базой из schema.sql."""

    def schema(self, con):
        def norm(sql):
            return ' '.join(sql.replace('IF NOT EXISTS ', '').split()).replace('( ', '(').replace(' )', ')')
        return {(r[0], r[1]): norm(r[2]) for r in con.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}

    def columns(self, con):
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {t: [(r[1], r[2], r[3], r[4]) for r in con.execute(f'PRAGMA table_info({t})')] for t in tables}

    def test_v0_upgrades_to_latest(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            old = sqlite3.connect(Path(d) / 'old.db')
            old.executescript((DB / 'schema_v0.sql').read_text(encoding='utf-8'))
            old.executescript((DB / 'seed_msu.sql').read_text(encoding='utf-8'))
            old.execute('INSERT INTO users (chat_id) VALUES (1)')  # старый триггер сделает его админом
            old.execute("UPDATE stages SET max_score = 40 WHERE id = 1")
            old.commit()
            old.close()

            con = logic.connect(Path(d) / 'old.db')
            self.assertEqual(migrate.version(con), migrate.LATEST)
            fresh = logic.connect(Path(d) / 'new.db')

            self.assertEqual(self.columns(con), self.columns(fresh))
            a, b = self.schema(con), self.schema(fresh)
            self.assertEqual(set(a), set(b))
            for key in ('index', 'trigger', 'view'):
                for k in a:
                    if k[0] == key:
                        self.assertEqual(a[k], b[k], k)

            # Данные: настоящий максимум остался настоящим, пустые стали условными.
            self.assertEqual(con.execute('SELECT max_score, max_score_final FROM stages WHERE id = 1').fetchone()[:],
                             (40.0, 1))
            self.assertEqual(con.execute('SELECT count(*) FROM stages WHERE max_score IS NULL').fetchone()[0], 0)
            # Старый админ сохранился, а новый первый пользователь админом больше не становится.
            self.assertEqual(con.execute('SELECT is_admin FROM users WHERE chat_id = 1').fetchone()[0], 1)
            con.execute('DELETE FROM users')
            logic.ensure_user(con, 2)
            self.assertEqual(con.execute('SELECT is_admin FROM users WHERE chat_id = 2').fetchone()[0], 0)

            migrate.migrate(con)  # повторно ничего не делает
            con.close()
            fresh.close()

    def test_real_db_copy_upgrades(self):
        real = HERE / 'olimp.db'
        if not real.exists():
            self.skipTest('нет bot/olimp.db')
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = Path(d) / 'copy.db'
            src = sqlite3.connect(f'file:{real}?mode=ro', uri=True)
            dst = sqlite3.connect(path)
            src.backup(dst)
            src.close()
            dst.close()
            con = logic.connect(path)
            self.assertEqual(migrate.version(con), migrate.LATEST)
            self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(con.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            con.close()


if __name__ == '__main__':
    unittest.main()
