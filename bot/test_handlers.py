"""Сценарии пользователя и админа через обработчики prod_bot без Telegram (на копии базы).

Запуск:  python -m unittest test_handlers   (из папки bot)
"""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault('PTB_TIMEDELTA', '1')
from telegram import InaccessibleMessage  # noqa: E402
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from telegram.ext import ApplicationHandlerStop

import antispam
import logic
import prod_bot as pb

HERE = Path(__file__).resolve().parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # на Windows открытая база мешает удалению
OWNER = 900001


def setUpModule():
    path = Path(TMP.name) / 't.db'
    src = sqlite3.connect(f"file:{HERE / 'olimp.db'}?mode=ro", uri=True)
    dst = sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.close()
    pb.LOG_PATH = Path(TMP.name) / 'test.log'
    pb.init(path, owners=[OWNER], show_test=True)
    pb.con.execute('DELETE FROM users WHERE chat_id <> ?', (OWNER,))  # без настоящих пользователей
    pb.con.commit()


def tearDownModule():
    pb.con.close()


def ctx(bot_data=None):
    bot = AsyncMock()
    return SimpleNamespace(user_data={}, bot_data={} if bot_data is None else bot_data, bot=bot,
                           application=SimpleNamespace(create_task=lambda coro: asyncio.ensure_future(coro)))


def user(chat, username=None, name='Тест'):
    return SimpleNamespace(id=chat, username=username, first_name=name)


def text_update(chat, text, username=None):
    m = SimpleNamespace(text=text, reply_text=AsyncMock())
    return SimpleNamespace(message=m, effective_chat=SimpleNamespace(id=chat, type='private'),
                           effective_user=user(chat, username), callback_query=None, my_chat_member=None)


def cb_update(chat, data, message=None):
    msg = message if message is not None else SimpleNamespace(reply_text=AsyncMock())
    q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(), message=msg)
    return SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=chat, type='private'),
                           effective_user=user(chat), message=None, my_chat_member=None), q


def last_text(mock):
    c = mock.call_args
    return c.args[0] if c.args else c.kwargs['text']


def sent_texts(c):
    return [(call.args[1] if len(call.args) > 1 else call.kwargs['text']) for call in c.bot.send_message.call_args_list]


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def stage_of(name):
    return pb.con.execute("SELECT s.id FROM stages s JOIN olympiads o ON o.id=s.olympiad_id WHERE o.name=?",
                          (name,)).fetchone()[0]


class Case(unittest.IsolatedAsyncioTestCase):
    CHAT = 424242

    def setUp(self):
        pb.LIMITER = antispam.Limiter()
        # «Сегодня» для бота: 1 ноября 2026, все тестовые олимпиады впереди.
        self._today = patch.object(pb, 'user_today', lambda user_id: date(2026, 11, 1))
        self._today.start()

    def tearDown(self):
        self._today.stop()

    async def say(self, c, text, chat=None, username=None):
        u = text_update(chat or self.CHAT, text, username)
        await pb.on_text(u, c)
        return u.message.reply_text

    async def press(self, c, data, chat=None):
        u, q = cb_update(chat or self.CHAT, data)
        await pb.on_button(u, c)
        return q

    async def start(self, c, chat=None, username=None):
        u = text_update(chat or self.CHAT, '/start', username)
        await pb.cmd_start(u, c)
        return u.message.reply_text


class Flow(Case):
    async def test_full_user_path(self):
        c = ctx()
        r = await self.start(c)
        self.assertIn('Найти олимпиаду', str(r.call_args))

        r = await self.say(c, pb.B_FIND)
        self.assertIn('Поиск олимпиад', last_text(r))
        r = await self.say(c, pb.B_UNI)
        uni_btn = next(b for b in buttons(r.call_args.kwargs['reply_markup']) if b.text.startswith('ТЕСТ'))
        q = await self.press(c, uni_btn.callback_data)
        self.assertIn('Найдено: 3', q.edit_message_text.call_args.args[0])
        res = [b for b in buttons(q.edit_message_text.call_args.kwargs['reply_markup'])
               if b.callback_data.startswith('o:')]
        self.assertEqual(len(res), 3)

        q = await self.press(c, res[0].callback_data)
        card = q.edit_message_text.call_args
        self.assertIn('ТЕСТ1', card.args[0])
        self.assertIn('Максимальный балл: 100', card.args[0])
        reg = next(b for b in buttons(card.kwargs['reply_markup']) if 'Записаться' in b.text)
        q = await self.press(c, reg.callback_data)
        card = q.edit_message_text.call_args
        self.assertIn('Вы записаны', card.args[0])
        self.assertTrue(any('Отписаться' in b.text for b in buttons(card.kwargs['reply_markup'])))
        self.assertFalse(any('Записаться' in b.text for b in buttons(card.kwargs['reply_markup'])))

        r = await self.say(c, pb.B_MINE)
        entry_btn = buttons(r.call_args.kwargs['reply_markup'])[0]
        await self.press(c, entry_btn.callback_data)
        uo = entry_btn.callback_data.split(':')[1]
        await self.press(c, f'g:{uo}:?')
        q = await self.press(c, f'g:{uo}:70')
        self.assertIn('Цель: 70', q.edit_message_text.call_args.args[0])
        await self.press(c, f'r:{uo}')
        r = await self.say(c, '85')
        self.assertIn('Результат: 85/100', last_text(r))
        self.assertIn('цель достигнута', last_text(r))

        await self.press(c, f'uny:{uo}')
        self.assertIn('нельзя', sent_texts(c)[-1])

        r = await self.say(c, pb.B_CAB)
        self.assertIn('Очки: 35', last_text(r))

    async def test_result_with_unknown_max(self):
        c = ctx()
        chat = 777010
        await self.start(c, chat)
        sid = pb.con.execute("""SELECT s.id FROM stages s JOIN olympiads o ON o.id = s.olympiad_id
                                WHERE s.max_score_final = 0 AND s.start_date > '2026-11-01'
                                ORDER BY s.id LIMIT 1""").fetchone()[0]
        await self.press(c, f'reg:{sid}', chat)
        uo = pb.con.execute('SELECT id FROM user_olympiads WHERE stage_id = ? AND user_id = '
                            '(SELECT id FROM users WHERE chat_id = ?)', (sid, chat)).fetchone()[0]
        await self.press(c, f'r:{uo}', chat)
        self.assertIn('уточняется', sent_texts(c)[-1])
        r = await self.say(c, '45', chat)  # без максимума нельзя
        self.assertIn('45/60', last_text(r))
        r = await self.say(c, '1' * 40 + '/1', chat)  # огромное число
        self.assertIn('большое', last_text(r))
        r = await self.say(c, '45/60', chat)
        self.assertIn('Результат: 45/60 (75 %)', last_text(r))
        self.assertEqual(pb.con.execute('SELECT max_score, max_score_final FROM stages WHERE id = ?',
                                        (sid,)).fetchone()[:], (100.0, 0))

    async def test_unsubscribe_flow(self):
        c = ctx()
        chat = 777001
        await self.start(c, chat)
        await self.press(c, f"reg:{stage_of('ТЕСТ2')}", chat)
        uo = pb.con.execute('SELECT id FROM user_olympiads WHERE user_id=(SELECT id FROM users WHERE chat_id=?)',
                            (chat,)).fetchone()[0]
        q = await self.press(c, f'unr:{uo}', chat)
        self.assertIn('Отписаться от', q.edit_message_text.call_args.args[0])
        q = await self.press(c, f'uny:{uo}', chat)
        self.assertIn('отписались', q.edit_message_text.call_args.args[0])
        self.assertEqual(pb.con.execute('SELECT count(*) FROM user_olympiads WHERE id=?', (uo,)).fetchone()[0], 0)

    async def test_past_stage_cannot_register(self):
        c = ctx()
        chat = 777011
        await self.start(c, chat)
        with patch.object(pb, 'user_today', lambda user_id: date(2030, 1, 1)):
            o_id = pb.con.execute("SELECT id FROM olympiads WHERE name='ТЕСТ1'").fetchone()[0]
            q = await self.press(c, f'o:{o_id}', chat)
            self.assertIn('уже прошёл', q.edit_message_text.call_args.args[0])
            self.assertFalse(any('Записаться' in b.text
                                 for b in buttons(q.edit_message_text.call_args.kwargs['reply_markup'])))
            await self.press(c, f"reg:{stage_of('ТЕСТ1')}", chat)  # старая кнопка
            self.assertIn('уже прошёл', sent_texts(c)[-1])

    async def test_typed_faculty_search(self):
        c = ctx()
        chat = 777002
        await self.start(c, chat)
        r = await self.say(c, pb.B_FAC, chat)
        self.assertIn('напишите название', last_text(r))
        r = await self.say(c, 'мехмат', chat)
        self.assertIn('Механико', last_text(r))
        self.assertIn('Найдено', last_text(r))
        r = await self.say(c, 'ломоносов', chat)
        self.assertIn('Найдено', last_text(r))

    async def test_no_dead_ends(self):
        c = ctx()
        chat = 777004
        await self.start(c, chat)
        u = text_update(chat, 'физика')
        await pb.on_text(u, c)
        self.assertIn('📚 Физика', last_text(u.message.reply_text))
        kb = u.message.reply_text.call_args.kwargs['reply_markup']
        drop = next(b for b in buttons(kb) if b.callback_data == 'pk:subj:-')
        q = await self.press(c, drop.callback_data, chat)
        self.assertIn('Все олимпиады', q.edit_message_text.call_args.args[0])
        r = await self.say(c, 'zzzнетакого', chat)
        self.assertIn('Не нашёл', last_text(r))

    async def test_back_keeps_page(self):
        c = ctx()
        chat = 777005
        await self.start(c, chat)
        q = await self.press(c, 'rs:1', chat)
        first = next(b for b in buttons(q.edit_message_text.call_args.kwargs['reply_markup'])
                     if b.callback_data.startswith('o:'))
        q = await self.press(c, first.callback_data, chat)
        back = next(b for b in buttons(q.edit_message_text.call_args.kwargs['reply_markup']) if 'К результатам' in b.text)
        self.assertEqual(back.callback_data, 'rs:1')

    async def test_upcoming_shown(self):
        c = ctx()
        chat = 777006
        await self.start(c, chat)
        await self.press(c, f"reg:{stage_of('ТЕСТ1')}", chat)
        r = await self.say(c, pb.B_MINE, chat)
        self.assertIn('Ближайшее', last_text(r))
        self.assertIn('ТЕСТ1', last_text(r))

    async def test_settings(self):
        c = ctx()
        chat = 777003
        await self.start(c, chat)
        q = await self.press(c, 'tz:Asia/Vladivostok', chat)
        self.assertIn('Владивосток', q.edit_message_text.call_args.args[0])
        q = await self.press(c, 'nt:0', chat)
        self.assertIn('выключены', q.edit_message_text.call_args.args[0])
        await self.press(c, 'tz:Etc/GMT+12', chat)  # не из списка: не принимаем
        self.assertIn('устарела', sent_texts(c)[-1])

    async def test_cancel_leaves_mode(self):
        c = ctx()
        chat = 777012
        await self.start(c, chat)
        await self.press(c, f"reg:{stage_of('ТЕСТ3')}", chat)
        uo = pb.con.execute('SELECT id FROM user_olympiads WHERE user_id=(SELECT id FROM users WHERE chat_id=?)',
                            (chat,)).fetchone()[0]
        await self.press(c, f'r:{uo}', chat)
        self.assertEqual(c.user_data['mode'], ('result', uo))
        await self.press(c, 'cx', chat)
        self.assertIsNone(c.user_data['mode'])
        r = await self.say(c, 'физика', chat)  # теперь это поиск, а не результат
        self.assertIn('Физика', last_text(r))


class Robustness(Case):
    async def test_forged_and_stale_buttons(self):
        c = ctx()
        chat = 777020
        await self.start(c, chat)
        for data in ('zzz', 'o:abc', 'o:999999', 'e:1', 'reg:', 'pk:evil:1', 'pl:subj', 'ad:db', 'ad:nope',
                     'g:1', 'ar:1:y', 'ay:5', 'ta:1', 'tc:1', 'bcy', '', 'rs:-5', 'rs:99999', 'tz:'):
            await self.press(c, data, chat)  # не падает
        texts = sent_texts(c)
        self.assertTrue(texts)
        self.assertFalse(logic.is_admin(pb.con, logic.ensure_user(pb.con, 5)))  # ay:5 не сработал
        self.assertFalse(any('База данных' in t for t in texts))

    async def test_foreign_entry_buttons(self):
        c = ctx()
        a, b = 777021, 777022
        await self.start(c, a)
        await self.press(c, f"reg:{stage_of('ТЕСТ2')}", a)
        uo = pb.con.execute('SELECT id FROM user_olympiads WHERE user_id=(SELECT id FROM users WHERE chat_id=?)',
                            (a,)).fetchone()[0]
        c2 = ctx()
        await self.start(c2, b)
        for data in (f'e:{uo}', f'g:{uo}:?', f'g:{uo}:x', f'g:{uo}:50', f'r:{uo}', f'sk:{uo}', f'sky:{uo}',
                     f'unr:{uo}', f'uny:{uo}', f'nx:{uo}'):
            q = await self.press(c2, data, b)
            q.edit_message_text.assert_not_called()
        self.assertNotIn('mode', {k for k, v in c2.user_data.items() if v})
        self.assertEqual(pb.con.execute('SELECT status, goal_percent FROM user_olympiads WHERE id=?',
                                        (uo,)).fetchone()[:], ('registered', None))

    async def test_old_message_gets_new_reply(self):
        c = ctx()
        chat = 777023
        await self.start(c, chat)
        u, q = cb_update(chat, 'mine', message=InaccessibleMessage(chat=SimpleNamespace(id=chat), message_id=1))
        await pb.on_button(u, c)
        q.edit_message_text.assert_not_called()
        self.assertTrue(sent_texts(c))
        q2 = SimpleNamespace(data='mine', answer=AsyncMock(), message=SimpleNamespace(),
                             edit_message_text=AsyncMock(side_effect=BadRequest("Message can't be edited")))
        u2 = SimpleNamespace(callback_query=q2, effective_chat=SimpleNamespace(id=chat, type='private'),
                             effective_user=user(chat), message=None, my_chat_member=None)
        n = len(sent_texts(c))
        await pb.on_button(u2, c)
        self.assertEqual(len(sent_texts(c)), n + 1)

    async def test_network_errors_not_logged_as_errors(self):
        c = ctx()
        c.error = NetworkError('httpx.ConnectError: All connection attempts failed')
        with self.assertLogs('prod_bot', 'WARNING') as logs:
            await pb.on_error(None, c)
        self.assertFalse([r for r in logs.records if r.levelname == 'ERROR'])
        c.error = BadRequest('something real')
        with self.assertLogs('prod_bot', 'ERROR'):
            await pb.on_error(None, c)

    async def test_numbers_parser(self):
        self.assertEqual(pb.numbers('45,5 / 60'), [45.5, 60.0])
        self.assertEqual(pb.numbers('нет чисел'), [])
        with self.assertRaises(logic.UserError):
            pb.numbers('9' * 400)


class Antispam(Case):
    async def test_flood_blocked_and_warned_once(self):
        pb.LIMITER = antispam.Limiter(rate=0.001, burst=5)
        c = ctx()
        chat = 777030
        passed = 0
        for _ in range(20):
            u = text_update(chat, 'спам')
            try:
                await pb.guard(u, c)
                passed += 1
            except ApplicationHandlerStop:
                pass
        self.assertEqual(passed, 5)
        self.assertEqual(len(sent_texts(c)), 1)
        self.assertIn('Подождите', sent_texts(c)[0])
        # Другой пользователь в это время работает как обычно.
        await pb.guard(text_update(777031, 'привет'), c)

    async def test_groups_ignored(self):
        u = text_update(-100123, '/start')
        u.effective_chat.type = 'supergroup'
        with self.assertRaises(ApplicationHandlerStop):
            await pb.guard(u, ctx())


class Support(Case):
    async def test_ticket_reaches_all_admins_and_answer_comes_back(self):
        second_admin = 900002
        logic.grant_admin(pb.con, second_admin)
        c = ctx()
        chat = 777040
        await self.start(c, chat, username='pupil')
        r = await self.say(c, pb.B_SUPPORT, chat, 'pupil')
        self.assertIn('Опишите', last_text(r))
        r = await self.say(c, 'Не приходит напоминание', chat, 'pupil')
        self.assertIn('Заявка №', last_text(r))
        to = {call.args[0] for call in c.bot.send_message.call_args_list}
        self.assertTrue({OWNER, second_admin} <= to)
        self.assertIn('Не приходит напоминание', sent_texts(c)[-1])
        self.assertIn('@pupil', sent_texts(c)[-1])
        ticket_id = pb.con.execute('SELECT max(id) FROM tickets').fetchone()[0]

        # Обычный пользователь не может ответить на заявку.
        c3 = ctx()
        await self.press(c3, f'ta:{ticket_id}', chat)
        self.assertNotIn('mode', {k for k, v in c3.user_data.items() if v})

        a = ctx()
        await self.press(a, f'ta:{ticket_id}', OWNER)
        self.assertEqual(a.user_data['mode'], ('answer', ticket_id))
        r = await self.say(a, 'Уже починили, спасибо!', OWNER)
        self.assertIn('отправлен', last_text(r))
        calls = a.bot.send_message.call_args_list
        to_user = [cl for cl in calls if cl.args[0] == chat]
        self.assertEqual(len(to_user), 1)
        self.assertIn('Уже починили', to_user[0].args[1])
        self.assertTrue(any(cl.args[0] == second_admin for cl in calls))  # второй админ видит ответ
        self.assertEqual(logic.ticket(pb.con, ticket_id)['status'], 'answered')

    async def test_ticket_spam_limited(self):
        c = ctx()
        chat = 777041
        await self.start(c, chat)
        for i in range(logic.TICKETS_PER_HOUR):
            await self.say(c, pb.B_SUPPORT, chat)
            await self.say(c, f'баг {i}', chat)
        r = await self.say(c, pb.B_SUPPORT, chat)
        self.assertIn('несколько заявок', last_text(r))
        self.assertIsNone(c.user_data['mode'])


class Admin(Case):
    async def test_admin_pages_and_access(self):
        c = ctx()
        r = await self.say(c, pb.B_ADMIN, OWNER)
        self.assertIn('Админ', last_text(r))
        for key in pb.ADMIN_PAGES:
            q = await self.press(c, f'ad:{key}', OWNER)
            if key != 'bc':
                self.assertTrue(q.edit_message_text.call_args.args[0].strip(), key)
        await self.press(c, 'cx', OWNER)
        stranger = ctx()
        for key in pb.ADMIN_PAGES:
            q = await self.press(stranger, f'ad:{key}', self.CHAT + 5)
            q.edit_message_text.assert_not_called()
        r = await self.say(stranger, pb.B_ADMIN, self.CHAT + 5)
        self.assertNotIn('Админ-панель', last_text(r))

    async def test_grant_and_revoke_admin(self):
        c = ctx()
        target = 777050
        await self.start(ctx(), target, username='helper_one')
        await self.press(c, 'aa', OWNER)
        r = await self.say(c, '@helper_one', OWNER)
        confirm = next(b for b in buttons(r.call_args.kwargs['reply_markup']) if 'Да' in b.text)
        q = await self.press(c, confirm.callback_data, OWNER)
        self.assertIn('теперь админ', q.edit_message_text.call_args.args[0])
        tid = logic.ensure_user(pb.con, target)
        self.assertTrue(logic.is_admin(pb.con, tid))
        self.assertTrue(any(call.args[0] == target for call in c.bot.send_message.call_args_list))

        # Новый админ не может снять владельца, а владелец может снять его.
        h = ctx()
        owner_id = logic.ensure_user(pb.con, OWNER)
        await self.press(h, f'ar:{owner_id}:y', target)
        self.assertIn('Владельца', sent_texts(h)[-1])
        self.assertTrue(logic.is_admin(pb.con, owner_id))
        await self.press(c, f'ar:{tid}', OWNER)
        await self.press(c, f'ar:{tid}:y', OWNER)
        self.assertFalse(logic.is_admin(pb.con, tid))

    async def test_grant_by_shared_user(self):
        c = ctx()
        await self.press(c, 'aa', OWNER)
        shared = SimpleNamespace(request_id=pb.REQ_ADD_ADMIN,
                                 users=[SimpleNamespace(user_id=777051, username='picked', first_name='Маша')])
        m = SimpleNamespace(users_shared=shared, reply_text=AsyncMock())
        u = SimpleNamespace(message=m, effective_chat=SimpleNamespace(id=OWNER, type='private'),
                            effective_user=user(OWNER), callback_query=None, my_chat_member=None)
        await pb.on_users_shared(u, c)
        self.assertIn('Маша', last_text(m.reply_text))
        self.assertIn('ay:777051', str(m.reply_text.call_args))
        # Не админ так назначить не может.
        u.effective_chat.id = u.effective_user.id = 777052
        m.reply_text.reset_mock()
        await pb.on_users_shared(u, ctx())
        self.assertIn('только для администратора', last_text(m.reply_text))

    async def test_broadcast(self):
        for chat in (777060, 777061, 777062):
            await self.start(ctx(), chat)
        logic.mark_blocked(pb.con, 777062)
        bot_data = {}
        c = ctx(bot_data)
        await self.press(c, 'ad:bc', OWNER)
        r = await self.say(c, 'Завтра обновление базы', OWNER)
        self.assertIn('Так увидят', last_text(r))
        yes = next(b for b in buttons(r.call_args.kwargs['reply_markup']) if 'Отправить' in b.text)

        # 777061 заблокировал бота, но мы об этом ещё не знаем.
        async def fake_send(chat_id, text, **kw):
            if chat_id == 777061:
                raise Forbidden('bot was blocked by the user')
        c.bot.send_message.side_effect = fake_send
        with patch.object(pb, 'SEND_PAUSE', 0):
            await self.press(c, yes.callback_data, OWNER)
            self.assertTrue(bot_data.get('broadcasting'))
            for _ in range(50):
                await asyncio.sleep(0)
                if not bot_data.get('broadcasting'):
                    break
        self.assertFalse(bot_data.get('broadcasting'))
        to = [call.args[0] for call in c.bot.send_message.call_args_list]
        self.assertIn(777060, to)
        self.assertNotIn(777062, to)  # заблокированным не шлём
        self.assertEqual(pb.con.execute('SELECT blocked FROM users WHERE chat_id = 777061').fetchone()[0], 1)
        self.assertIn('Рассылка закончена', c.bot.send_message.call_args_list[-1].args[1])
        self.assertEqual(pb.con.execute('SELECT text FROM broadcasts ORDER BY id DESC').fetchone()[0],
                         'Завтра обновление базы')
        # Повторное нажатие старой кнопки ничего не рассылает.
        n = len(c.bot.send_message.call_args_list)
        await self.press(c, yes.callback_data, OWNER)
        self.assertEqual(len(c.bot.send_message.call_args_list), n + 1)  # только сообщение об ошибке

    async def test_deliver_retries_on_flood_limit(self):
        bot = AsyncMock()
        bot.send_message.side_effect = [RetryAfter(0), None]
        with patch.object(pb.asyncio, 'sleep', AsyncMock()):
            self.assertTrue(await pb.deliver(bot, 1, 'x'))
        self.assertEqual(bot.send_message.call_count, 2)


if __name__ == '__main__':
    unittest.main()
