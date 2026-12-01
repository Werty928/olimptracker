"""Основной бот «Олимпиадного трекера». Управление кнопками, команды нужны только /start и /help.

Запуск:  python bot/prod_bot.py

Настройки в bot/.env:
  PROD_BOT_TOKEN   токен бота от @BotFather (обязательно)
  ADMIN_CHAT_IDS   владельцы бота через запятую: числовые ID Telegram. Они всегда админы, снять их
                   через бота нельзя. Остальных админов владельцы и админы назначают в админ-панели.
  PROXY_URL        прокси, если api.telegram.org недоступен (socks5://хост:порт)
  DB_PATH          путь к базе (по умолчанию bot/olimp.db)
  SEED_TEST        1 — добавлять и показывать в поиске тестовые олимпиады ТЕСТ1–ТЕСТ3 (по умолчанию 0)
"""
import asyncio
import logging
import os
import re
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

os.environ.setdefault('PTB_TIMEDELTA', '1')  # интервалы в telegram как timedelta (без предупреждений)
from telegram import (InaccessibleMessage, InlineKeyboardButton as IB, InlineKeyboardMarkup as IM, KeyboardButton,
                      KeyboardButtonRequestUsers, ReplyKeyboardMarkup, Update)
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler,
                          CommandHandler, ContextTypes, MessageHandler, PersistenceInput, PicklePersistence,
                          TypeHandler, filters)

import admin
import antispam
import logic
import notify
import search

HERE = Path(__file__).resolve().parent
LOG_PATH = HERE / 'prod_bot.log'
STATE_PATH = HERE / 'state.pickle'  # фильтры и режимы пользователей переживают перезапуск
PAGE = 5
PICK_PAGE = 6
NOTIFY_EVERY = 300  # секунд
BROADCAST_MAX_LEN = 3500
SEND_PAUSE = 0.05   # пауза между сообщениями рассылки: Telegram пускает около 30 сообщений в секунду
REQ_ADD_ADMIN = 1   # request_id кнопки выбора пользователя

log = logging.getLogger('prod_bot')

# Задаются в init(): так тесты могут подставить свою базу.
con = None
DB_PATH = None
OWNERS = frozenset()
SHOW_TEST = False
LIMITER = antispam.Limiter()

# ---- Тексты кнопок -----------------------------------------------------------------------------
B_FIND, B_MINE, B_CAB = '🔎 Найти олимпиаду', '📋 Мои олимпиады', '📊 Кабинет'
B_SET, B_HELP, B_ADMIN = '⚙️ Настройки', '❓ Помощь', '🛠 Админ'
B_SUPPORT, B_CANCEL = '🆘 Поддержка', '✖ Отмена'
B_UNI, B_FAC, B_SUBJ, B_OLY = '🏛 Вуз', '🎓 Факультет', '📚 Предмет', '🏆 Олимпиада'
B_RESET, B_MENU, B_SHOW = '♻️ Сбросить', '🏠 Меню', '👁 Показать'
B_PICK_USER = '👤 Выбрать пользователя'
DIM_BUTTON = {B_UNI: 'uni', B_FAC: 'fac', B_SUBJ: 'subj', B_OLY: 'olymp'}
DIM_TITLE = {'uni': ('🏛 Вуз', 'вуз'), 'fac': ('🎓 Факультет', 'факультет'),
             'subj': ('📚 Предмет', 'предмет'), 'olymp': ('🏆 Олимпиада', 'олимпиаду')}
DIM_ICON = {'uni': '🏛', 'fac': '🎓', 'subj': '📚', 'olymp': '🏆'}
DIM_HINT = {'fac': 'мехмат, физ, юр', 'subj': 'физика, истор', 'olymp': 'ломоносов, физтех'}
STAR_NOTE = '⭐ значит, есть поступление без экзаменов (БВИ).'
SEARCH_INTRO = ('🔎 Поиск олимпиад\n'
                'Выберите внизу, что знаете: вуз, факультет, предмет или олимпиаду. '
                'Или просто напишите название, например «мехмат», «физика» или «ломоносов».')
STATUS_ICON = {'registered': '⏳', 'written': '✅', 'skipped': '⏸'}
DEGREE = {'winner': 'победитель', 'prize': 'призёр'}
ZONES = [('Калининград', 'Europe/Kaliningrad'), ('Москва', 'Europe/Moscow'), ('Самара', 'Europe/Samara'),
         ('Екатеринбург', 'Asia/Yekaterinburg'), ('Омск', 'Asia/Omsk'), ('Красноярск', 'Asia/Krasnoyarsk'),
         ('Иркутск', 'Asia/Irkutsk'), ('Якутск', 'Asia/Yakutsk'), ('Владивосток', 'Asia/Vladivostok'),
         ('Магадан', 'Asia/Magadan'), ('Камчатка', 'Asia/Kamchatka')]

HELP = ('Как пользоваться:\n\n'
        '🔎 Найти олимпиаду: выберите вуз, факультет, предмет или олимпиаду в любом порядке. '
        'Результаты появляются сразу, лишний фильтр убирается кнопкой ✖.\n'
        'Можно ничего не нажимать, а просто написать название: «мехмат», «физика», «ломоносов».\n'
        '📋 Мои олимпиады: ближайшие сроки, ваши записи, цели и результаты.\n'
        '📊 Кабинет: очки и статистика.\n'
        '⚙️ Настройки: часовой пояс и напоминания.\n'
        '🆘 Поддержка: нашли ошибку или что-то непонятно — напишите нам.\n\n'
        'Я напомню о последнем дне регистрации, накануне и в день олимпиады.\n'
        'Если бот потерялся, нажмите /start.')


def init(db_path, owners=(), show_test=False):
    """Открывает базу, обновляет её и назначает владельцев админами."""
    global con, DB_PATH, OWNERS, SHOW_TEST
    DB_PATH = str(db_path)
    con = logic.connect(DB_PATH)
    OWNERS = frozenset(owners)
    SHOW_TEST = show_test
    if show_test:
        import migrate
        migrate.seed_test(con)
    logic.sync_owners(con, OWNERS)


def parse_ids(s):
    return [int(x) for x in re.findall(r'-?\d+', s or '')]


# ---- Вспомогательное ------------------------------------------------------------------------------
def index(ctx):
    if 'idx' not in ctx.bot_data:
        ctx.bot_data['idx'] = search.build(con, include_test=SHOW_TEST)
    return ctx.bot_data['idx']


def flt(ctx):
    return ctx.user_data.get('f') or search.Filters()


def uid(update):
    u = update.effective_user
    return logic.ensure_user(con, update.effective_chat.id, u.username if u else None, u.first_name if u else None)


def menu_kb(user_id):
    rows = [[B_FIND], [B_MINE, B_CAB], [B_SET, B_HELP], [B_SUPPORT]]
    if logic.is_admin(con, user_id):
        rows[-1].append(B_ADMIN)
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def search_kb():
    return ReplyKeyboardMarkup([[B_UNI, B_FAC], [B_SUBJ, B_OLY], [B_SHOW, B_RESET], [B_MENU]],
                               resize_keyboard=True)


def cancel_kb():
    return IM([[IB(B_CANCEL, callback_data='cx')]])


def days_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return 'день'
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return 'дня'
    return 'дней'


def when_text(d, today):
    n = (d - today).days
    return 'сегодня' if n == 0 else 'завтра' if n == 1 else f'через {n} {days_word(n)}'


def user_today(user_id):
    return datetime.now(notify._tz(logic.get_user(con, user_id)['timezone'])).date()


def upcoming_lines(user_id, limit=3):
    """Ближайшие сроки по записям: конец регистрации или день олимпиады."""
    today = user_today(user_id)
    lines = []
    for d, kind, e in logic.upcoming(con, user_id, today, limit):
        what = 'последний день регистрации' if kind == 'reg' else 'олимпиада'
        lines.append(f"• {when_text(d, today)} ({d:%d.%m}): {what}, {short_name(e['olympiad'])} · {e['subject']}")
    return lines


def fdate(s):
    return date.fromisoformat(s).strftime('%d.%m.%Y') if s else None


def span(label, a, b):
    a, b = fdate(a), fdate(b)
    if a and b:
        return f'{label}: {a}' if a == b else f'{label}: {a} — {b}'
    if a:
        return f'{label}: с {a}'
    if b:
        return f'{label}: до {b}'
    return None


def stage_lines(s):
    lines = [x for x in (span('Регистрация', s['reg_start'], s['reg_end']),
                         span('Олимпиада', s['start_date'], s['end_date'])) if x]
    return lines or ['Даты пока не опубликованы']


def short_name(name):
    for p in ('Всероссийская олимпиада школьников ', 'Олимпиада школьников ', 'Олимпиада '):
        if name.startswith(p):
            return name[len(p):]
    return name


def clip(s, n=60):
    return s if len(s) <= n else s[:n - 1] + '…'


async def send(update, ctx, text, kb=None):
    """Новое сообщение в чат пользователя. Работает и для кнопок под старыми сообщениями."""
    return await ctx.bot.send_message(update.effective_chat.id, text, reply_markup=kb,
                                      disable_web_page_preview=True)


async def edit(update, ctx, text, kb=None):
    """Меняет сообщение с кнопкой. Если его уже нельзя изменить (старое, удалено), шлёт новое."""
    q = update.callback_query
    if q.message is None or isinstance(q.message, InaccessibleMessage):  # старое сообщение: Telegram его не отдаёт
        await send(update, ctx, text, kb)
        return
    try:
        await q.edit_message_text(text, reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        msg = str(e).lower()
        if 'not modified' in msg:
            return
        if "can't be edited" in msg or 'not found' in msg:
            await send(update, ctx, text, kb)
            return
        raise


def nav_row(prefix, page, total, size):
    row = []
    if page > 0:
        row.append(IB('←', callback_data=f'{prefix}:{page - 1}'))
    if (page + 1) * size < total:
        row.append(IB('→', callback_data=f'{prefix}:{page + 1}'))
    return row


def numbers(text):
    """Числа из текста: «45», «45,5», «45/60». Слишком длинные числа не принимаются."""
    found = re.findall(r'\d+(?:[.,]\d+)?', text[:200])
    if any(len(x) > 12 for x in found):
        raise logic.UserError('Слишком большое число.')
    return [float(x.replace(',', '.')) for x in found]


# ---- Поиск ----------------------------------------------------------------------------------------
# Выбор фильтра (кнопкой или текстом) сразу показывает результаты в одном сообщении.
# В этом же сообщении есть кнопки ✖, чтобы убрать любой фильтр, поэтому тупиков нет.

def chosen(ctx):
    """Выбранные фильтры: [(dim, подпись)]. dim = 'q' для набранных слов."""
    idx, f = index(ctx), flt(ctx)
    out = [(d, f'{DIM_ICON[d]} {short_name(idx.label(d, getattr(f, d)))}')
           for d in search.DIMS if getattr(f, d) is not None]
    if f.q:
        out.append(('q', f'🔤 «{f.q}»'))
    return out


def results_view(ctx, page=0, note=''):
    """Сводка фильтров, результаты и кнопки «убрать фильтр»: всё в одном сообщении."""
    idx, f = index(ctx), flt(ctx)
    res = search.search(idx, f)
    pages = max(1, -(-len(res) // PAGE))
    page = min(max(page, 0), pages - 1)
    ctx.user_data['page'] = page
    picked = chosen(ctx)
    lines = [note] if note else []
    lines.append('🔎 ' + (' · '.join(label for _, label in picked) if picked else 'Все олимпиады'))
    if res:
        lines.append(f'Найдено: {len(res)}' + (f' (стр. {page + 1} из {pages})' if pages > 1 else '') + '.')
        if any(o['bvi'] for o in res):
            lines.append(STAR_NOTE)
    else:
        lines.append('Ничего не нашлось. Уберите один из фильтров ниже.')
    rows = [[IB(clip(f"{'⭐ ' if o['bvi'] else ''}{short_name(o['name'])} · {o['subject']}"),
                callback_data=f"o:{o['id']}")] for o in res[page * PAGE:(page + 1) * PAGE]]
    nav = nav_row('rs', page, len(res), PAGE)
    if nav:
        rows.append(nav)
    drops = [IB(clip('✖ ' + label.split(' ', 1)[1], 30), callback_data=f'pk:{d}:-') for d, label in picked]
    rows += [drops[i:i + 2] for i in range(0, len(drops), 2)]
    if len(picked) > 1:
        rows.append([IB('♻️ Сбросить всё', callback_data='rst')])
    return '\n'.join(lines), IM(rows)


async def send_results(message, ctx, note=''):
    text, kb = results_view(ctx, 0, note)
    await message.reply_text(text, reply_markup=kb)


async def open_search(message, ctx):
    """Кнопка «Найти олимпиаду»: клавиатура фильтров и, если фильтры уже есть, результаты."""
    if not flt(ctx).active():
        await message.reply_text(SEARCH_INTRO, reply_markup=search_kb())
        return
    await message.reply_text('🔎 Продолжаем поиск. Фильтры внизу, лишний уберите кнопкой ✖.',
                             reply_markup=search_kb())
    await send_results(message, ctx)


def pick_markup(ctx, dim, page, options=None):
    idx, f = index(ctx), flt(ctx)
    options = options if options is not None else search.facet(idx, f, dim)
    rows = [[IB(clip(f'{name} ({c})'), callback_data=f'pk:{dim}:{search.key_of(dim, v)}')]
            for v, name, c in options[page * PICK_PAGE:(page + 1) * PICK_PAGE]]
    nav = nav_row(f'pl:{dim}', page, len(options), PICK_PAGE)
    if nav:
        rows.append(nav)
    if getattr(f, dim) is not None:
        rows.append([IB('✖ Убрать этот фильтр', callback_data=f'pk:{dim}:-')])
    return IM(rows), len(options)


def pick_prompt(dim, n):
    if not n:
        return 'Подходящих вариантов нет. Уберите другие фильтры кнопкой ✖ в результатах.'
    hint = f' или напишите название (например: {DIM_HINT[dim]})' if dim in DIM_HINT else ''
    return f'Выберите {DIM_TITLE[dim][1]}{hint}:'


async def ask_dim(message, ctx, dim):
    """Кнопка фильтра: сразу список вариантов, набрать название тоже можно."""
    ctx.user_data['mode'] = ('pick', dim)
    kb, n = pick_markup(ctx, dim, 0)
    await message.reply_text(pick_prompt(dim, n), reply_markup=kb)


def set_filter(ctx, user_id, dim, value):
    """Ставит или убирает фильтр. Набранные слова сбрасываются: фильтр их заменяет."""
    f = flt(ctx)
    if dim == 'q':
        f = f.with_('q', '')
    else:
        f = f.with_(dim, value).with_('q', '' if value is not None else f.q)
        if value is not None:
            logic.log_search(con, user_id, dim, index(ctx).label(dim, value))
    ctx.user_data['f'] = f
    ctx.user_data['mode'] = None


async def handle_free_text(message, ctx, user_id, text, prefer=None):
    """Текст вне ввода цели и результата: понять, что имелось в виду, и сразу показать результат."""
    idx = index(ctx)
    text = text[:60]
    if prefer:  # пользователь нажал кнопку фильтра и пишет название
        hits = search.match_options(search.facet(idx, flt(ctx), prefer), text)
        if len(hits) == 1:
            set_filter(ctx, user_id, prefer, hits[0][0])
            await send_results(message, ctx)
            return
        if hits:
            kb, _ = pick_markup(ctx, prefer, 0, hits)
            await message.reply_text('Нашёл несколько, выберите:', reply_markup=kb)
            return
    g = search.guess(idx, flt(ctx), text)
    if g is None:
        ctx.user_data['mode'] = None
        await message.reply_text(f'Не нашёл «{clip(text, 40)}». Попробуйте другое слово или выберите '
                                 'вуз, факультет, предмет или олимпиаду кнопками внизу.',
                                 reply_markup=search_kb())
        return
    f, dim, options, dropped = g
    note = '♻️ С прежними фильтрами ничего не нашлось, поэтому я их убрал.' if dropped else ''
    ctx.user_data['f'] = f
    if options:
        ctx.user_data['mode'] = ('pick', dim)
        kb, _ = pick_markup(ctx, dim, 0, options)
        await message.reply_text((note + '\n' if note else '') + f'Уточните {DIM_TITLE[dim][1]}:', reply_markup=kb)
        return
    ctx.user_data['mode'] = None
    if dim:
        logic.log_search(con, user_id, dim, idx.label(dim, getattr(f, dim)))
    await send_results(message, ctx, note)


def benefit_lines(ctx, o):
    idx = index(ctx)
    rows = search.rows_for(o, flt(ctx))
    per = {}
    for b in rows:
        per.setdefault(b['fac'], {})
        cur = per[b['fac']].get(b['type'])
        if cur is None or b['degree'] == 'prize':
            per[b['fac']][b['type']] = b['degree']
    lines = []
    for fac, types in sorted(per.items(), key=lambda kv: idx.facs[kv[0]]):
        parts = []
        if 'bvi' in types:
            parts.append(f"БВИ ({DEGREE[types['bvi']]})")
        if '100' in types:
            parts.append(f"100 баллов ({DEGREE[types['100']]})")
        lines.append(f'• {short_name(idx.facs[fac])}: ' + ', '.join(parts))
    if len(lines) > 5:
        lines = lines[:5] + [f'…и ещё {len(lines) - 5}. Уточните факультет, чтобы увидеть нужный.']
    return lines or ['Льгот в базе нет']


def max_line(s):
    return f"Максимальный балл: {s['max_score']:g}" if s['max_score_final'] else 'Максимальный балл: уточняется'


def card(ctx, user_id, o_id):
    idx = index(ctx)
    o = next((x for x in idx.olympiads if x['id'] == o_id), None)
    if o is None:
        raise logic.UserError('Олимпиада не найдена. Откройте поиск заново.')
    o = o | {'rows': search.rows_for(o, flt(ctx))}
    stages = logic.olympiad_stages(con, o_id)
    if not stages:
        raise logic.UserError('У этой олимпиады пока нет этапов в базе.')
    today = user_today(user_id)
    st = logic.target_stage(stages, today)
    state = logic.stage_state(st, today)
    lines = [f"🏆 {o['name']}", f"📚 {o['subject']} · {o['level']} уровень", '', '🎁 Льготы:']
    lines += benefit_lines(ctx, o)
    lines += ['', f"📅 {st['name']}"] + stage_lines(st) + [max_line(st)]
    if state == 'reg_closed':
        lines.append(f"⚠️ Регистрация закончилась {fdate(st['reg_end'])}. Если вы успели "
                     'зарегистрироваться на сайте, запишитесь здесь: я напомню о дне олимпиады.')
    elif state == 'passed':
        lines.append('Этот этап уже прошёл.')
    if o.get('url'):
        lines += ['', o['url']]
    mine = logic.entries_for_olympiad(con, user_id, o_id)
    kb = []
    for e in mine:
        if e['status'] == 'registered':
            kb.append([IB(f"❌ Отписаться ({e['stage']})", callback_data=f"unr:{e['id']}:c")])
    if mine:
        lines += ['', '✅ Вы записаны на эту олимпиаду.']
        kb.append([IB('📋 Мои олимпиады', callback_data='mine')])
    if state != 'passed' and not any(e['stage_id'] == st['id'] for e in mine):
        kb.insert(0, [IB('✅ Записаться', callback_data=f"reg:{st['id']}")])
    kb.append([IB('« К результатам', callback_data=f"rs:{ctx.user_data.get('page', 0)}")])
    return '\n'.join(lines), IM(kb)


# ---- Мои олимпиады --------------------------------------------------------------------------------
def mine_view(user_id):
    rows = logic.my_entries(con, user_id)
    if not rows:
        return 'Вы пока никуда не записаны. Нажмите «🔎 Найти олимпиаду».', None
    soon = upcoming_lines(user_id)
    head = (['📅 Ближайшее:'] + soon + [''] if soon else []) + ['Ваши олимпиады. ⏳ ждёт, ✅ написана, ⏸ пропущена.']
    kb = []
    for e in rows[:90]:  # у клавиатуры есть предел; столько записей у одного человека не бывает
        when = e['start_date'] or e['reg_end']
        label = f"{STATUS_ICON[e['status']]} {short_name(e['olympiad'])}"
        if when:
            label += f" · {date.fromisoformat(when).strftime('%d.%m')}"
        kb.append([IB(clip(label), callback_data=f"e:{e['id']}")])
    return '\n'.join(head), IM(kb)


def entry_view(user_id, uo_id):
    e = logic.entry(con, user_id, uo_id)
    lines = [f"{STATUS_ICON[e['status']]} {e['olympiad']} ({e['subject']})", e['stage']] + stage_lines(e)
    if e['goal_percent'] is not None:
        lines.append(f"🎯 Цель: {e['goal_percent']} %")
    kb = []
    if e['status'] == 'registered':
        lines.append('\nПосле олимпиады нажмите «Ввести результат».')
        kb = [[IB('🎯 Поставить цель', callback_data=f'g:{uo_id}:?'),
               IB('✍️ Ввести результат', callback_data=f'r:{uo_id}')],
              [IB('⏸ Пропустил', callback_data=f'sk:{uo_id}'),
               IB('❌ Отписаться', callback_data=f'unr:{uo_id}')]]
    elif e['status'] == 'written':
        r = next(x for x in logic.my_olympiads(con, user_id) if x['id'] == uo_id)
        line = f"Результат: {r['score']:g}/{r['max_score']:g} ({r['result_percent']:g} %)"
        if r['goal_achieved'] is not None:
            line += ' · цель достигнута' if r['goal_achieved'] else ' · цель не достигнута'
        lines.append(line)
        if e['advanced']:
            lines.append('🚀 Прошли в следующий этап')
        elif e['next_stage_id'] is not None:
            kb = [[IB('🚀 Прошёл в следующий этап (+20)', callback_data=f'nx:{uo_id}')]]
    kb.append([IB('« Мои олимпиады', callback_data='mine')])
    return '\n'.join(lines), IM(kb)


async def handle_goal_text(message, ctx, user_id, uo_id, text):
    nums = numbers(text)
    if len(nums) != 1 or not 10 <= nums[0] <= 100:
        raise logic.UserError('Напишите одно число от 10 до 100, например 70.')
    logic.set_goal(con, user_id, uo_id, int(nums[0]))
    ctx.user_data['mode'] = None
    t, kb = entry_view(user_id, uo_id)
    await message.reply_text(f'Цель {int(nums[0])} % сохранена.\n\n{t}', reply_markup=kb)


async def handle_result_text(message, ctx, user_id, uo_id, text):
    e = logic.entry(con, user_id, uo_id)
    nums = numbers(text)
    if e['max_final']:
        if not nums or len(nums) > 2 or (len(nums) == 2 and nums[1] != e['max_score']):
            raise logic.UserError(f"Напишите только свои баллы числом, например 45. "
                                  f"Максимум этого этапа: {e['max_score']:g}.")
        awarded = logic.record_result(con, user_id, uo_id, nums[0])
    else:
        if len(nums) != 2:
            raise logic.UserError('Максимальный балл этого этапа пока уточняется. Напишите баллы и '
                                  'максимум через дробь, например 45/60.')
        awarded = logic.record_result(con, user_id, uo_id, nums[0], nums[1])
    ctx.user_data['mode'] = None
    total = sum(p for _, p in awarded)
    t, kb = entry_view(user_id, uo_id)
    await message.reply_text(f'Результат сохранён. Очки: +{total} 🎉\n\n{t}', reply_markup=kb)


# ---- Кабинет и настройки --------------------------------------------------------------------------
def cabinet_text(user_id):
    s = logic.stats(con, user_id)
    lines = ['📊 Ваш кабинет', f"🏅 Очки: {s['points']}",
             f"Олимпиад: {s['total']}, написано: {s['written'] or 0}"]
    if s['goals_set']:
        lines.append(f"🎯 Целей достигнуто: {s['goals_hit']} из {s['goals_set']}")
        lines.append(f"Точных прогнозов (±5 п. п.): {s['accurate']} из {s['goals_set']}")
    if s['avg_percent'] is not None:
        lines.append(f"Средний результат: {s['avg_percent']:g} %")
    if not s['total']:
        lines.append('\nЗапишитесь на олимпиаду, и здесь появится ваша статистика.')
    return '\n'.join(lines)


def settings_view(user_id):
    u = logic.get_user(con, user_id)
    zone = next((n for n, z in ZONES if z == u['timezone']), u['timezone'])
    btns = [IB(('✅ ' if z == u['timezone'] else '') + n, callback_data=f'tz:{z}') for n, z in ZONES]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([IB('🔔 Напоминания: включены' if u['notify'] else '🔕 Напоминания: выключены',
                    callback_data=f"nt:{0 if u['notify'] else 1}")])
    return (f"⚙️ Настройки\nЧасовой пояс: {zone}\n"
            f"Напоминания: {'включены' if u['notify'] else 'выключены'}"), IM(rows)


# ---- Поддержка ------------------------------------------------------------------------------------
SUPPORT_PROMPT = ('🆘 Поддержка\nОпишите одним сообщением, что случилось: что нажимали и что пошло не так. '
                  'Сообщение получат администраторы, ответ придёт сюда.')


def ticket_admin_text(t):
    who = logic.display_name(t)
    return f"🆘 Заявка №{t['id']} от {who}\n\n{t['text']}"


def ticket_admin_kb(ticket_id):
    return IM([[IB('✍️ Ответить', callback_data=f'ta:{ticket_id}'),
                IB('✅ Закрыть', callback_data=f'tc:{ticket_id}')]])


async def notify_admins(ctx, text, kb=None, skip_user_id=None):
    """Сообщение всем админам. Ошибки доставки одному админу не мешают остальным."""
    for a in logic.admins(con):
        if a['id'] == skip_user_id:
            continue
        try:
            await ctx.bot.send_message(a['chat_id'], text, reply_markup=kb, disable_web_page_preview=True)
        except Forbidden:
            logic.mark_blocked(con, a['chat_id'])
        except (BadRequest, NetworkError) as e:
            log.warning('Админу %s не доставлено: %s', a['chat_id'], e)


async def handle_ticket_text(message, ctx, user_id, text):
    ticket_id = logic.create_ticket(con, user_id, text)
    ctx.user_data['mode'] = None
    await message.reply_text(f'Спасибо! Заявка №{ticket_id} отправлена. Ответ придёт в этот чат.',
                             reply_markup=menu_kb(user_id))
    await notify_admins(ctx, ticket_admin_text(logic.ticket(con, ticket_id)), ticket_admin_kb(ticket_id))


async def handle_answer_text(message, ctx, user_id, ticket_id, text):
    require_admin(user_id)
    t = logic.answer_ticket(con, ticket_id, user_id, text)
    ctx.user_data['mode'] = None
    ok = await deliver(ctx.bot, t['chat_id'], f'💬 Ответ поддержки на заявку №{ticket_id}:\n\n{text.strip()}',
                       IM([[IB('🆘 Написать ещё', callback_data='sup')]]))
    if ok:
        await message.reply_text(f'Ответ на заявку №{ticket_id} отправлен.', reply_markup=ticket_admin_kb(ticket_id))
    else:
        await message.reply_text('Ответ сохранён, но доставить его не удалось: возможно, пользователь '
                                 'заблокировал бота.')
    me = logic.get_user(con, user_id)
    await notify_admins(ctx, f"💬 {logic.display_name(me)} ответил на заявку №{ticket_id}:\n{clip(text.strip(), 500)}",
                        skip_user_id=user_id)


# ---- Админ ----------------------------------------------------------------------------------------
ADMIN_PAGES = {'db': '📦 База', 'us': '👥 Пользователи', 'top': '🔥 Популярное', 'pt': '🏅 Очки',
               'nt': '🔔 Уведомления', 'err': '🪵 Ошибки', 'tk': '🆘 Заявки', 'adm': '👑 Админы',
               'bc': '📣 Рассылка'}


def require_admin(user_id):
    if not logic.is_admin(con, user_id):
        raise logic.UserError('Раздел только для администратора.')


def admin_markup():
    items = list(ADMIN_PAGES.items())
    return IM([[IB(name, callback_data=f'ad:{key}') for key, name in items[i:i + 2]]
               for i in range(0, len(items), 2)])


REPORTS = {'db': lambda: admin.database(con, DB_PATH), 'us': lambda: admin.users(con),
           'top': lambda: admin.popular(con), 'pt': lambda: admin.points(con),
           'nt': lambda: admin.notifications(con), 'err': lambda: admin.errors(LOG_PATH)}


def tickets_view():
    rows = logic.open_tickets(con)
    if not rows:
        return '🆘 Открытых заявок нет.', admin_markup()
    lines = [f'🆘 Открытые заявки ({len(rows)}):']
    kb = []
    for t in rows:
        lines.append(f"\n№{t['id']} · {logic.display_name(t)} · {t['created_at'][:16]} UTC\n{clip(t['text'], 300)}")
        kb.append([IB(f"✍️ Ответить на №{t['id']}", callback_data=f"ta:{t['id']}"),
                   IB('✅ Закрыть', callback_data=f"tc:{t['id']}")])
    kb.append([IB('« Админ-панель', callback_data='ad:menu')])
    return '\n'.join(lines)[:4000], IM(kb)


def admins_view(viewer_id):
    lines = ['👑 Админы']
    kb = []
    for a in logic.admins(con):
        owner = a['chat_id'] in OWNERS
        lines.append(f"• {logic.display_name(a)}" + (' — владелец' if owner else ''))
        if not owner and a['id'] != viewer_id:
            kb.append([IB(clip(f"Снять: {a['first_name'] or a['chat_id']}", 40), callback_data=f"ar:{a['id']}")])
    lines.append('\nВладельцы заданы в ADMIN_CHAT_IDS в bot/.env, снять их через бота нельзя.')
    kb.insert(0, [IB('➕ Назначить админа', callback_data='aa')])
    kb.append([IB('« Админ-панель', callback_data='ad:menu')])
    return '\n'.join(lines), IM(kb)


def add_admin_kb():
    return ReplyKeyboardMarkup(
        [[KeyboardButton(B_PICK_USER, request_users=KeyboardButtonRequestUsers(
            REQ_ADD_ADMIN, user_is_bot=False, max_quantity=1, request_name=True, request_username=True))],
         [B_CANCEL]], resize_keyboard=True, one_time_keyboard=True)


async def ask_confirm_admin(message, ctx, user_id, target):
    if target['is_admin']:
        ctx.user_data['mode'] = None
        await message.reply_text(f'{logic.display_name(target)} уже админ.', reply_markup=menu_kb(user_id))
        return
    ctx.user_data['mode'] = None
    await message.reply_text('Меню.', reply_markup=menu_kb(user_id))
    await message.reply_text(f'Назначить админом: {logic.display_name(target)}?\n'
                             'Админ видит статистику и заявки, отвечает пользователям, делает рассылки '
                             'и назначает других админов.',
                             reply_markup=IM([[IB('Да, назначить', callback_data=f"ay:{target['chat_id']}"),
                                               IB('Нет', callback_data='ad:adm')]]))


async def handle_add_admin_text(message, ctx, user_id, text):
    require_admin(user_id)
    await ask_confirm_admin(message, ctx, user_id, logic.find_user(con, text))


async def on_users_shared(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Админ выбрал пользователя кнопкой «Выбрать пользователя»."""
    user_id = uid(update)
    m = update.message
    try:
        require_admin(user_id)
        shared = m.users_shared
        if shared.request_id != REQ_ADD_ADMIN or not shared.users:
            return
        su = shared.users[0]
        target = logic.remember_user(con, su.user_id, su.username, su.first_name)
        await ask_confirm_admin(m, ctx, user_id, target)
    except logic.UserError as e:
        await m.reply_text(str(e))


def broadcast_preview(text, n):
    return (f'📣 Так увидят сообщение пользователи ({n}):\n\n{broadcast_body(text)}\n\n'
            'Отправить всем?')


def broadcast_body(text):
    return f'📣 Сообщение от команды бота:\n\n{text}'


async def handle_broadcast_text(message, ctx, user_id, text):
    require_admin(user_id)
    text = text.strip()
    if len(text) > BROADCAST_MAX_LEN:
        raise logic.UserError(f'Слишком длинно: {len(text)} символов, можно до {BROADCAST_MAX_LEN}.')
    ctx.user_data['mode'] = None
    ctx.user_data['bc_text'] = text
    n = len(logic.broadcast_targets(con))
    await message.reply_text(broadcast_preview(text, n),
                             reply_markup=IM([[IB(f'✅ Отправить ({n})', callback_data='bcy'),
                                               IB('✖ Отмена', callback_data='bcn')]]))


def _seconds(v):
    return v.total_seconds() if isinstance(v, timedelta) else float(v)


UNREACHABLE = ('chat not found', 'user not found', 'user is deactivated', 'bot was blocked')


async def deliver(bot, chat_id, text, kb=None):
    """Отправка с повтором при ограничении частоты и обрыве сети. Возвращает True, если доставлено.

    Если пользователь заблокировал бота или ни разу его не открывал, помечает его blocked: рассылки
    и напоминания его пропускают, пока он снова не напишет боту.
    """
    for attempt in range(3):
        try:
            await bot.send_message(chat_id, text, reply_markup=kb, disable_web_page_preview=True)
            return True
        except RetryAfter as e:
            await asyncio.sleep(_seconds(e.retry_after) + 1)
        except Forbidden as e:
            log.info('Не доставлено %s: %s', chat_id, e)
            logic.mark_blocked(con, chat_id)
            return False
        except BadRequest as e:
            if any(s in str(e).lower() for s in UNREACHABLE):
                log.info('Не доставлено %s: %s', chat_id, e)
                logic.mark_blocked(con, chat_id)
            else:
                log.warning('Не доставлено %s: %s', chat_id, e)
            return False
        except NetworkError as e:
            log.warning('Сеть при отправке %s: %s', chat_id, e)
            await asyncio.sleep(3)
    return False


async def run_broadcast(bot, bot_data, admin_chat, admin_id, text):
    sent = failed = 0
    try:
        for cid in logic.broadcast_targets(con):
            if await deliver(bot, cid, broadcast_body(text)):
                sent += 1
            else:
                failed += 1
            await asyncio.sleep(SEND_PAUSE)
        logic.log_broadcast(con, admin_id, text, sent, failed)
        await deliver(bot, admin_chat, f'📣 Рассылка закончена. Доставлено: {sent}, не доставлено: {failed}.')
    except Exception:
        log.exception('Рассылка прервалась')
        await deliver(bot, admin_chat, f'📣 Рассылка прервалась из-за ошибки. Успели доставить: {sent}.')
    finally:
        bot_data.pop('broadcasting', None)


# ---- Обработчики ----------------------------------------------------------------------------------
async def guard(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Перед всеми обработчиками: только личные чаты и не чаще лимита antispam."""
    chat = update.effective_chat
    if chat is None or chat.type != 'private':
        raise ApplicationHandlerStop
    if update.my_chat_member:  # блокировка и разблокировка бота: не запрос пользователя
        return
    user = update.effective_user
    decision, wait = LIMITER.hit(user.id if user else chat.id)
    if decision == 'ok':
        return
    if decision == 'warn':
        log.warning('Флуд от %s: пауза %s с', chat.id, wait)
        text = f'Слишком много запросов. Подождите {antispam.wait_text(wait)}, потом всё заработает.'
        try:
            if update.callback_query:
                await update.callback_query.answer(text, show_alert=True)
            else:
                await ctx.bot.send_message(chat.id, text)
        except Exception:
            pass
    raise ApplicationHandlerStop


async def on_member(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Пользователь заблокировал или разблокировал бота."""
    m = update.my_chat_member
    if m.new_chat_member.status in ('kicked', 'left'):
        logic.mark_blocked(con, m.chat.id)
    else:
        con.execute('UPDATE users SET blocked = 0 WHERE chat_id = ?', (m.chat.id,))
        con.commit()


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = uid(update)
    ctx.user_data.clear()
    soon = upcoming_lines(user_id)
    text = ('Привет! Я помогу найти олимпиады для поступления и не пропустить сроки.\n'
            'Нажмите «🔎 Найти олимпиаду» или просто напишите название: «мехмат», «физика», «ломоносов».')
    if soon:
        text += '\n\n📅 Ближайшее:\n' + '\n'.join(soon)
    await update.message.reply_text(text, reply_markup=menu_kb(user_id))


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = uid(update)
    await update.message.reply_text(HELP, reply_markup=menu_kb(user_id))


TEXT_MODES = {'goal': handle_goal_text, 'result': handle_result_text,
              'answer': handle_answer_text}


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m, t = update.message, update.message.text.strip()
    user_id = uid(update)
    mode = ctx.user_data.get('mode')
    try:
        if t in (B_MENU, B_CANCEL):
            ctx.user_data['mode'] = None
            await m.reply_text('Главное меню.', reply_markup=menu_kb(user_id))
        elif t == B_FIND:
            ctx.user_data['mode'] = None
            await open_search(m, ctx)
        elif t in DIM_BUTTON:
            await ask_dim(m, ctx, DIM_BUTTON[t])
        elif t == B_RESET:
            ctx.user_data['f'] = search.Filters()
            ctx.user_data['mode'] = None
            await m.reply_text('♻️ Фильтры сброшены.\n\n' + SEARCH_INTRO, reply_markup=search_kb())
        elif t.startswith(B_SHOW):  # старая кнопка «Показать (N)» тоже работает
            ctx.user_data['mode'] = None
            await send_results(m, ctx)
        elif t == B_MINE:
            ctx.user_data['mode'] = None
            text, kb = mine_view(user_id)
            await m.reply_text(text, reply_markup=kb)
        elif t == B_CAB:
            ctx.user_data['mode'] = None
            await m.reply_text(cabinet_text(user_id))
        elif t == B_SET:
            ctx.user_data['mode'] = None
            text, kb = settings_view(user_id)
            await m.reply_text(text, reply_markup=kb)
        elif t == B_HELP:
            ctx.user_data['mode'] = None
            await m.reply_text(HELP)
        elif t == B_SUPPORT:
            ctx.user_data['mode'] = None
            logic.check_ticket_quota(con, user_id)
            ctx.user_data['mode'] = ('ticket',)
            await m.reply_text(SUPPORT_PROMPT, reply_markup=cancel_kb())
        elif t == B_ADMIN and logic.is_admin(con, user_id):
            ctx.user_data['mode'] = None
            await m.reply_text('🛠 Админ-панель', reply_markup=admin_markup())
        elif mode and mode[0] == 'ticket':
            await handle_ticket_text(m, ctx, user_id, t)
        elif mode and mode[0] == 'broadcast':
            await handle_broadcast_text(m, ctx, user_id, t)
        elif mode and mode[0] == 'add_admin':
            await handle_add_admin_text(m, ctx, user_id, t)
        elif mode and mode[0] in TEXT_MODES:
            await TEXT_MODES[mode[0]](m, ctx, user_id, mode[1], t)
        else:  # любой другой текст: бот сам понимает, что это (факультет, предмет, олимпиада)
            await handle_free_text(m, ctx, user_id, t, mode[1] if mode and mode[0] == 'pick' else None)
    except logic.UserError as e:
        await m.reply_text(str(e))


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = uid(update)
    kind, *a = (q.data or '').split(':')
    handler = BUTTONS.get(kind)
    try:
        if handler is None:
            raise ValueError(f'неизвестная кнопка {kind!r}')
        await handler(update, ctx, user_id, a)
    except logic.UserError as e:
        await send(update, ctx, str(e))
    except (IndexError, ValueError) as e:
        # Подделанная или очень старая кнопка с неверными данными: не ошибка бота.
        log.warning('Непонятная кнопка %r от %s: %r', q.data, update.effective_chat.id, e)
        await send(update, ctx, 'Эта кнопка устарела. Нажмите /start.')


# Каждая кнопка: (update, ctx, user_id, аргументы из callback_data).
async def b_pick_list(update, ctx, user_id, a):
    dim, page = a[0], int(a[1])
    if dim not in search.DIMS:
        raise ValueError(dim)
    ctx.user_data['mode'] = ('pick', dim)
    kb, n = pick_markup(ctx, dim, page)
    await edit(update, ctx, pick_prompt(dim, n), kb)


async def b_pick(update, ctx, user_id, a):
    """Выбор значения или ✖: результаты сразу в этом же сообщении."""
    dim, key = a[0], ':'.join(a[1:])
    if dim not in search.DIMS + ('q',):
        raise ValueError(dim)
    value = None
    if key != '-':
        value = search.resolve(index(ctx), dim, key)
        if value is None:
            raise logic.UserError('Список устарел. Нажмите кнопку фильтра ещё раз.')
    set_filter(ctx, user_id, dim, value)
    text, kb = results_view(ctx, 0)
    await edit(update, ctx, text, kb)


async def b_reset(update, ctx, user_id, a):
    ctx.user_data['f'] = search.Filters()
    ctx.user_data['mode'] = None
    await edit(update, ctx, '♻️ Фильтры сброшены.\n\n' + SEARCH_INTRO)


async def b_results(update, ctx, user_id, a):
    text, kb = results_view(ctx, int(a[0]))
    await edit(update, ctx, text, kb)


async def b_card(update, ctx, user_id, a):
    text, kb = card(ctx, user_id, int(a[0]))
    await edit(update, ctx, text, kb)


async def b_register(update, ctx, user_id, a):
    o_id = logic.register(con, user_id, int(a[0]), user_today(user_id))
    text, kb = card(ctx, user_id, o_id)
    u = logic.get_user(con, user_id)
    note = '\n\n🔔 Напомню о сроках.' if u['notify'] else '\n\n🔕 Напоминания выключены в настройках.'
    await edit(update, ctx, text + note, kb)


async def b_unreg_ask(update, ctx, user_id, a):
    """a[1] == 'c': спросили из карточки олимпиады, туда и вернёмся."""
    e = logic.entry(con, user_id, int(a[0]))
    from_card = len(a) > 1 and a[1] == 'c'
    back = f"o:{e['olympiad_id']}" if from_card else f'e:{e["id"]}'
    await edit(update, ctx, f"Отписаться от «{e['olympiad']}»?",
               IM([[IB('Да, отписаться', callback_data=f"uny:{e['id']}{':c' if from_card else ''}"),
                    IB('Нет', callback_data=back)]]))


async def b_unreg(update, ctx, user_id, a):
    e = logic.entry(con, user_id, int(a[0]))
    logic.unregister(con, user_id, e['id'])
    if len(a) > 1 and a[1] == 'c':
        text, kb = card(ctx, user_id, e['olympiad_id'])
    else:
        text, kb = mine_view(user_id)
    await edit(update, ctx, f"Вы отписались от «{e['olympiad']}».\n\n{text}", kb)


async def b_mine(update, ctx, user_id, a):
    text, kb = mine_view(user_id)
    await edit(update, ctx, text, kb)


async def b_entry(update, ctx, user_id, a):
    ctx.user_data['mode'] = None
    text, kb = entry_view(user_id, int(a[0]))
    await edit(update, ctx, text, kb)


async def b_goal(update, ctx, user_id, a):
    uo_id = int(a[0])
    if a[1] == '?':
        logic.entry(con, user_id, uo_id)  # своя ли запись
        kb = IM([[IB(f'{p} %', callback_data=f'g:{uo_id}:{p}') for p in (30, 50, 70, 90)],
                 [IB('Своя цель', callback_data=f'g:{uo_id}:x')], [IB('« Назад', callback_data=f'e:{uo_id}')]])
        await edit(update, ctx, 'Какой результат хотите получить (в процентах от максимума)?', kb)
    elif a[1] == 'x':
        logic.entry(con, user_id, uo_id)
        ctx.user_data['mode'] = ('goal', uo_id)
        await send(update, ctx, 'Напишите цель числом от 10 до 100, например 65.', cancel_kb())
    else:
        logic.set_goal(con, user_id, uo_id, int(a[1]))
        text, kb = entry_view(user_id, uo_id)
        await edit(update, ctx, text, kb)


async def b_result(update, ctx, user_id, a):
    uo_id = int(a[0])
    e = logic.entry(con, user_id, uo_id)
    if e['status'] != 'registered':
        raise logic.UserError('Результат по этой записи уже введён или этап пропущен.')
    ctx.user_data['mode'] = ('result', uo_id)
    if e['max_final']:
        await send(update, ctx, f"Напишите ваши баллы числом (максимум {e['max_score']:g}).", cancel_kb())
    else:
        await send(update, ctx, 'Максимальный балл этого этапа пока уточняется. Напишите баллы и максимум '
                                'через дробь, например 45/60.', cancel_kb())


async def b_skip_ask(update, ctx, user_id, a):
    e = logic.entry(con, user_id, int(a[0]))
    await edit(update, ctx, 'Отметить олимпиаду как пропущенную? Результат потом ввести будет нельзя.',
               IM([[IB('Да, пропустил', callback_data=f"sky:{e['id']}"),
                    IB('Нет', callback_data=f"e:{e['id']}")]]))


async def b_skip(update, ctx, user_id, a):
    logic.skip(con, user_id, int(a[0]))
    text, kb = entry_view(user_id, int(a[0]))
    await edit(update, ctx, text, kb)


async def b_next(update, ctx, user_id, a):
    logic.mark_advanced(con, user_id, int(a[0]))
    text, kb = entry_view(user_id, int(a[0]))
    await edit(update, ctx, '🚀 +20 очков! Вы записаны на следующий этап.\n\n' + text, kb)


async def b_tz(update, ctx, user_id, a):
    tz = ':'.join(a)
    if tz not in dict((z, n) for n, z in ZONES):
        raise ValueError(tz)
    logic.set_timezone(con, user_id, tz)
    text, kb = settings_view(user_id)
    await edit(update, ctx, text, kb)


async def b_notify(update, ctx, user_id, a):
    logic.set_notify(con, user_id, a[0] == '1')
    text, kb = settings_view(user_id)
    await edit(update, ctx, text, kb)


async def b_cancel(update, ctx, user_id, a):
    ctx.user_data['mode'] = None
    ctx.user_data.pop('bc_text', None)
    await edit(update, ctx, 'Отменено.')
    await send(update, ctx, 'Главное меню.', menu_kb(user_id))


async def b_support(update, ctx, user_id, a):
    logic.check_ticket_quota(con, user_id)
    ctx.user_data['mode'] = ('ticket',)
    await send(update, ctx, SUPPORT_PROMPT, cancel_kb())


async def b_admin(update, ctx, user_id, a):
    require_admin(user_id)
    key = a[0]
    if key == 'menu':
        await edit(update, ctx, '🛠 Админ-панель', admin_markup())
    elif key == 'tk':
        await edit(update, ctx, *tickets_view())
    elif key == 'adm':
        await edit(update, ctx, *admins_view(user_id))
    elif key == 'bc':
        ctx.user_data.pop('bc_text', None)
        if ctx.bot_data.get('broadcasting'):
            raise logic.UserError('Рассылка уже идёт. Дождитесь отчёта о ней.')
        ctx.user_data['mode'] = ('broadcast',)
        await send(update, ctx, f'📣 Напишите текст рассылки одним сообщением (до {BROADCAST_MAX_LEN} символов). '
                                'Перед отправкой я покажу, как его увидят пользователи.', cancel_kb())
    elif key in REPORTS:
        await edit(update, ctx, REPORTS[key](), admin_markup())
    else:
        raise ValueError(key)


async def b_ticket_answer(update, ctx, user_id, a):
    require_admin(user_id)
    t = logic.ticket(con, int(a[0]))
    if t['status'] == 'closed':
        raise logic.UserError(f"Заявка №{t['id']} уже закрыта.")
    ctx.user_data['mode'] = ('answer', t['id'])
    await send(update, ctx, f"Напишите ответ на заявку №{t['id']}. Он придёт пользователю от имени бота.\n\n"
                            f"Заявка: {clip(t['text'], 500)}", cancel_kb())


async def b_ticket_close(update, ctx, user_id, a):
    require_admin(user_id)
    t = logic.close_ticket(con, int(a[0]))
    await edit(update, ctx, f"✅ Заявка №{t['id']} закрыта.\n\n{clip(t['text'], 500)}")


async def b_add_admin(update, ctx, user_id, a):
    require_admin(user_id)
    ctx.user_data['mode'] = ('add_admin',)
    await send(update, ctx, 'Кого назначить админом? Нажмите «👤 Выбрать пользователя» внизу или пришлите '
                            '@username (если человек уже писал боту) или числовой ID Telegram.', add_admin_kb())


async def b_add_admin_yes(update, ctx, user_id, a):
    require_admin(user_id)
    row, was = logic.grant_admin(con, int(a[0]))
    if was:
        await edit(update, ctx, f'{logic.display_name(row)} уже админ.', admin_markup())
        return
    log.info('Админ %s назначил админом %s', user_id, row['chat_id'])
    await edit(update, ctx, f'✅ {logic.display_name(row)} теперь админ.', admin_markup())
    me = logic.get_user(con, user_id)
    await deliver(ctx.bot, row['chat_id'], f'🛠 Вас назначили администратором бота ({logic.display_name(me)}). '
                                           'Нажмите /start, чтобы появилась кнопка «🛠 Админ».')


async def b_remove_admin(update, ctx, user_id, a):
    require_admin(user_id)
    target = int(a[0])
    if target == user_id:
        raise logic.UserError('Себя снять нельзя.')
    if len(a) == 1:
        row = con.execute('SELECT * FROM users WHERE id = ?', (target,)).fetchone()
        if row is None:
            raise logic.UserError('Пользователь не найден.')
        await edit(update, ctx, f'Снять админа: {logic.display_name(row)}?',
                   IM([[IB('Да, снять', callback_data=f'ar:{target}:y'), IB('Нет', callback_data='ad:adm')]]))
        return
    row = logic.revoke_admin(con, target, OWNERS)
    log.info('Админ %s снял админа %s', user_id, row['chat_id'])
    await edit(update, ctx, f'{logic.display_name(row)} больше не админ.\n\n' + admins_view(user_id)[0],
               admins_view(user_id)[1])


async def b_broadcast_yes(update, ctx, user_id, a):
    require_admin(user_id)
    text = ctx.user_data.pop('bc_text', None)
    if not text:
        raise logic.UserError('Текст рассылки потерялся. Начните заново: 🛠 Админ → 📣 Рассылка.')
    if ctx.bot_data.get('broadcasting'):
        raise logic.UserError('Рассылка уже идёт. Дождитесь отчёта о ней.')
    ctx.bot_data['broadcasting'] = True
    log.info('Админ %s запустил рассылку', user_id)
    await edit(update, ctx, '📣 Рассылка началась. Пришлю отчёт, когда закончу.')
    ctx.application.create_task(run_broadcast(ctx.bot, ctx.bot_data, update.effective_chat.id, user_id, text))


async def b_broadcast_no(update, ctx, user_id, a):
    ctx.user_data.pop('bc_text', None)
    await edit(update, ctx, 'Рассылка отменена.')


BUTTONS = {'pl': b_pick_list, 'pk': b_pick, 'rst': b_reset, 'rs': b_results, 'o': b_card,
           'reg': b_register, 'unr': b_unreg_ask, 'uny': b_unreg, 'mine': b_mine, 'e': b_entry,
           'g': b_goal, 'r': b_result, 'sk': b_skip_ask, 'sky': b_skip, 'nx': b_next, 'tz': b_tz,
           'nt': b_notify, 'cx': b_cancel, 'sup': b_support, 'ad': b_admin, 'ta': b_ticket_answer,
           'tc': b_ticket_close, 'aa': b_add_admin, 'ay': b_add_admin_yes, 'ar': b_remove_admin,
           'bcy': b_broadcast_yes, 'bcn': b_broadcast_no}


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    err = ctx.error
    if isinstance(err, Forbidden):  # пользователь заблокировал бота, пока мы отвечали
        if isinstance(update, Update) and update.effective_chat:
            logic.mark_blocked(con, update.effective_chat.id)
        return
    if isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        # Обрыв связи с Telegram или прокси: библиотека повторит сама. Это не ошибка бота.
        log.warning('Сеть: %s', err)
        return
    log.error('Ошибка обработчика', exc_info=err)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await ctx.bot.send_message(update.effective_chat.id,
                                       'Что-то пошло не так. Нажмите /start, и всё продолжится. '
                                       'Если повторяется, напишите в «🆘 Поддержка».')
        except Exception:
            pass


async def send_reminders(ctx: ContextTypes.DEFAULT_TYPE):
    ctx.bot_data.pop('idx', None)  # данные олимпиад могли обновиться
    LIMITER.prune()
    for n in notify.due(con, include_test=SHOW_TEST):
        if await deliver(ctx.bot, n['chat_id'], n['text']):
            notify.mark_sent(con, n['uo_id'], n['kind'])
        await asyncio.sleep(SEND_PAUSE)


def setup_logging():
    fh = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding='utf-8')
    logging.basicConfig(format='%(asctime)s %(levelname)s %(message)s', level=logging.INFO,
                        handlers=[logging.StreamHandler(), fh])
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('apscheduler').setLevel(logging.WARNING)  # не писать в лог каждый запуск напоминаний


def build_app(token, proxy=None, persistence=True):
    builder = Application.builder().token(token)
    if proxy:
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    if persistence:
        builder = builder.persistence(PicklePersistence(
            STATE_PATH, store_data=PersistenceInput(bot_data=False, chat_data=False, callback_data=False)))
    app = builder.build()
    private = filters.ChatType.PRIVATE
    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(ChatMemberHandler(on_member, ChatMemberHandler.MY_CHAT_MEMBER))
    # Только новые сообщения: правка старого сообщения не должна запускать действие ещё раз.
    new = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler('start', cmd_start, filters=private & new))
    app.add_handler(CommandHandler('help', cmd_help, filters=private & new))
    app.add_handler(MessageHandler(private & filters.UpdateType.MESSAGE & filters.StatusUpdate.USERS_SHARED,
                                   on_users_shared))
    app.add_handler(MessageHandler(private & filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(private & filters.UpdateType.MESSAGE & filters.COMMAND, cmd_start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(send_reminders, interval=NOTIFY_EVERY, first=10)
    return app


def main():
    load_dotenv(HERE / '.env')
    setup_logging()
    token = os.environ.get('PROD_BOT_TOKEN')
    if not token:
        raise SystemExit('Нет PROD_BOT_TOKEN в bot/.env (токен основного бота от @BotFather).')
    owners = parse_ids(os.environ.get('ADMIN_CHAT_IDS'))
    if not owners:
        log.warning('ADMIN_CHAT_IDS в bot/.env не задан: владельцев нет, работают только уже назначенные админы.')
    init(os.environ.get('DB_PATH', str(HERE / 'olimp.db')), owners, os.environ.get('SEED_TEST', '0') == '1')
    app = build_app(token, os.environ.get('PROXY_URL'))
    log.info('Основной бот запущен. База: %s, владельцы: %s', DB_PATH, ', '.join(map(str, owners)) or 'нет')
    app.run_polling()


if __name__ == '__main__':
    main()
