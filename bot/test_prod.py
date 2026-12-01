"""Проверки основного бота без Telegram: поиск, отписка, напоминания, миграция, админ-отчёты.

Запуск:  python bot/test_prod.py
"""
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

import admin
import logic
import migrate
import notify
import search

REAL_DB = Path(__file__).resolve().parent / 'olimp.db'


def copy_db(src, dst):
    """Копия базы через backup: корректна, даже если бот сейчас пишет в неё (WAL)."""
    a = sqlite3.connect(f'file:{src}?mode=ro', uri=True)
    b = sqlite3.connect(dst)
    a.backup(b)
    a.close()
    b.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / 't.db'
        copy_db(REAL_DB, self.path)  # копия: боевую базу тесты не трогают
        self.con = logic.connect(self.path)
        migrate.seed_test(self.con)
        # В копии убираем настоящих пользователей, чтобы они не попадали в проверки.
        self.con.execute('DELETE FROM users')
        self.con.commit()
        self.idx = search.build(self.con, include_test=True)
        self.u = logic.ensure_user(self.con, 111)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def fac(self, text):
        return search.match_options(self.idx.values('fac'), text)[0][0]


class Migration(Base):
    def test_idempotent_and_seed(self):
        migrate.migrate(self.con)
        migrate.seed_test(self.con)
        names = [r[0] for r in self.con.execute("SELECT name FROM olympiads WHERE name LIKE 'ТЕСТ%' ORDER BY name")]
        self.assertEqual(names, ['ТЕСТ1', 'ТЕСТ2', 'ТЕСТ3'])
        self.assertEqual(self.con.execute("SELECT count(*) FROM universities WHERE short_name='ТЕСТ'").fetchone()[0], 1)

    def test_test_dates(self):
        d = {r[0]: r[1] for r in self.con.execute(
            "SELECT o.name, s.start_date FROM olympiads o JOIN stages s ON s.olympiad_id=o.id WHERE o.name LIKE 'ТЕСТ%'")}
        self.assertEqual(d, {'ТЕСТ1': '2026-11-20', 'ТЕСТ2': '2026-12-04', 'ТЕСТ3': '2027-03-01'})


class Search(Base):
    def test_any_order_gives_same_result(self):
        phys = self.fac('физ')
        subj = next(i for i, n in self.idx.subjects.items() if n == 'Физика')
        a = search.Filters().with_('fac', phys).with_('subj', subj)
        b = search.Filters().with_('subj', subj).with_('fac', phys)
        self.assertEqual([o['id'] for o in search.search(self.idx, a)],
                         [o['id'] for o in search.search(self.idx, b)])
        self.assertTrue(search.search(self.idx, a))

    def test_facet_has_no_dead_ends(self):
        f = search.Filters().with_('subj', next(i for i, n in self.idx.subjects.items() if n == 'Физика'))
        for key, name, count in search.facet(self.idx, f, 'fac'):
            self.assertGreater(count, 0)
            self.assertTrue(search.search(self.idx, f.with_('fac', key)), name)

    def test_aliases_and_prefix(self):
        self.assertIn('Механико', search.match_options(self.idx.values('fac'), 'мехмат')[0][1])
        self.assertIn('вычислительной', search.match_options(self.idx.values('fac'), 'вмк')[0][1])
        self.assertTrue(search.match_options(self.idx.values('fac'), 'ЮРИД'))

    def test_test_university_isolated(self):
        uni = next(i for i, n in self.idx.unis.items() if n == 'ТЕСТ')
        res = search.search(self.idx, search.Filters(uni=uni))
        self.assertEqual(sorted(o['name'] for o in res), ['ТЕСТ1', 'ТЕСТ2', 'ТЕСТ3'])

    def test_test_data_hidden_by_default(self):
        idx = search.build(self.con)
        self.assertNotIn('ТЕСТ', idx.unis.values())
        self.assertNotIn('Тест', idx.subjects.values())
        self.assertFalse([o for o in idx.olympiads if o['name'].startswith('ТЕСТ')])
        self.assertFalse(search.search(idx, search.Filters(q='тест1')))
        for dim in ('uni', 'fac', 'subj'):
            self.assertTrue(search.facet(idx, search.Filters(), dim))

    def test_faculty_groups_across_universities(self):
        # Тот же факультет в другом вузе склеивается с мехматом МГУ.
        self.con.execute("INSERT INTO universities (name, short_name) VALUES ('ННГУ', 'ННГУ')")
        uid2 = self.con.execute("SELECT id FROM universities WHERE short_name='ННГУ'").fetchone()[0]
        self.con.execute("INSERT INTO faculties (university_id, name) VALUES (?, 'Механико-математический факультет')", (uid2,))
        self.con.commit()
        idx = search.build(self.con)
        mm = [k for k, n in idx.facs.items() if 'механико' in n.lower()]
        self.assertEqual(len(mm), 1)

    def test_callback_keys_fit_telegram_limit(self):
        for dim in ('fac', 'olymp'):
            for v, _ in self.idx.values(dim):
                self.assertLessEqual(len(f'pk:{dim}:{search.key_of(dim, v)}'.encode()), 64)
                self.assertEqual(search.resolve(self.idx, dim, search.key_of(dim, v)), v)

    def test_free_text(self):
        self.assertTrue(search.search(self.idx, search.Filters(q='ломоносов')))
        self.assertFalse(search.search(self.idx, search.Filters(q='zzzнетакого')))


class Unregister(Base):
    def reg_test1(self):
        sid = self.con.execute("SELECT s.id FROM stages s JOIN olympiads o ON o.id=s.olympiad_id WHERE o.name='ТЕСТ1'").fetchone()[0]
        logic.register(self.con, self.u, sid, date(2026, 11, 1))
        return self.con.execute('SELECT id FROM user_olympiads WHERE user_id=?', (self.u,)).fetchone()[0]

    def test_unregister_then_register_again(self):
        uo = self.reg_test1()
        logic.unregister(self.con, self.u, uo)
        self.assertEqual(logic.my_entries(self.con, self.u), [])
        self.reg_test1()

    def test_cannot_unregister_after_result(self):
        uo = self.reg_test1()
        logic.record_result(self.con, self.u, uo, 50)
        with self.assertRaises(logic.UserError):
            logic.unregister(self.con, self.u, uo)

    def test_cannot_touch_foreign_entry(self):
        uo = self.reg_test1()
        other = logic.ensure_user(self.con, 222)
        with self.assertRaises(logic.UserError):
            logic.unregister(self.con, other, uo)


class Reminders(Base):
    def at(self, y, m, d, h):
        return datetime(y, m, d, h, 0, tzinfo=timezone.utc)

    def test_kinds(self):
        k = notify.kinds_due
        d = date
        self.assertEqual(k(d(2026, 11, 18), 11, d(2026, 11, 18), d(2026, 11, 20), d(2026, 11, 20)), ['reg'])
        self.assertEqual(k(d(2026, 11, 18), 9, d(2026, 11, 18), d(2026, 11, 20), d(2026, 11, 20)), [])
        self.assertEqual(k(d(2026, 11, 19), 21, None, d(2026, 11, 20), d(2026, 11, 20)), ['eve'])
        self.assertEqual(k(d(2026, 11, 20), 10, None, d(2026, 11, 20), d(2026, 11, 20)), ['day'])
        self.assertEqual(k(d(2026, 11, 21), 10, None, d(2026, 11, 20), d(2026, 11, 20)), ['result'])
        self.assertEqual(k(d(2026, 12, 5), 10, None, d(2026, 11, 20), d(2026, 11, 20)), [])

    def test_due_sent_once_and_timezone(self):
        sid = self.con.execute("SELECT s.id FROM stages s JOIN olympiads o ON o.id=s.olympiad_id WHERE o.name='ТЕСТ1'").fetchone()[0]
        logic.register(self.con, self.u, sid, date(2026, 11, 1))
        # 19.11, 21:30 по Москве = 18:30 UTC: накануне.
        got = notify.due(self.con, datetime(2026, 11, 19, 18, 30, tzinfo=timezone.utc))
        self.assertEqual([n['kind'] for n in got], ['eve'])
        self.assertIn('ТЕСТ1', got[0]['text'])
        notify.mark_sent(self.con, got[0]['uo_id'], 'eve')
        self.assertEqual(notify.due(self.con, datetime(2026, 11, 19, 18, 30, tzinfo=timezone.utc)), [])
        # Владивосток (+10): в 18:30 UTC уже 20.11, 04:30. Для дня ещё рано, для «накануне» уже поздно.
        logic.set_timezone(self.con, self.u, 'Asia/Vladivostok')
        self.assertEqual(notify.due(self.con, datetime(2026, 11, 19, 18, 30, tzinfo=timezone.utc)), [])
        self.assertEqual([n['kind'] for n in notify.due(self.con, datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc))], ['day'])

    def test_off_and_skipped_get_nothing(self):
        sid = self.con.execute("SELECT s.id FROM stages s JOIN olympiads o ON o.id=s.olympiad_id WHERE o.name='ТЕСТ1'").fetchone()[0]
        logic.register(self.con, self.u, sid, date(2026, 11, 1))
        logic.set_notify(self.con, self.u, False)
        self.assertEqual(notify.due(self.con, datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)), [])
        logic.set_notify(self.con, self.u, True)
        logic.mark_blocked(self.con, 111)  # заблокировал бота: тоже ничего
        self.assertEqual(notify.due(self.con, datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)), [])
        logic.ensure_user(self.con, 111)
        self.assertTrue(notify.due(self.con, datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)))
        self.assertEqual(notify.due(self.con, datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc),
                                    include_test=False), [])  # по тестовым олимпиадам не напоминаем
        uo = self.con.execute('SELECT id FROM user_olympiads').fetchone()[0]
        logic.skip(self.con, self.u, uo)
        self.assertEqual(notify.due(self.con, datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)), [])


class AdminReports(Base):
    def test_reports_render(self):
        for text in (admin.database(self.con, self.path), admin.users(self.con), admin.popular(self.con),
                     admin.points(self.con), admin.notifications(self.con), admin.errors(Path(self.tmp.name) / 'none.log')):
            self.assertTrue(text.strip())


if __name__ == '__main__':
    unittest.main()
