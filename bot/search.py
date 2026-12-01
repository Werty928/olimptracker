"""Гибкий поиск олимпиад: вуз, факультет, предмет и олимпиада выбираются в любом порядке.

Модуль не знает про Telegram. Факультеты разных вузов с одним названием (например, «Механико-
математический факультет») считаются одним факультетом: они склеиваются по нормализованному названию.
"""
import re
import zlib
from dataclasses import dataclass

DIMS = ('uni', 'fac', 'subj', 'olymp')

# Разговорные названия факультетов МГУ. Ключи в нижнем регистре.
ALIASES = {
    'мехмат': 'механико-математический', 'вмк': 'вычислительной математики',
    'физфак': 'физический', 'химфак': 'химический', 'биофак': 'биологический',
    'геофак': 'географический', 'геолфак': 'геологический', 'юрфак': 'юридический',
    'журфак': 'журналистики', 'филфак': 'филологический', 'истфак': 'исторический',
    'психфак': 'психологии', 'соцфак': 'социологический', 'экфак': 'экономический',
    'эконом': 'экономический', 'фнм': 'наук о материалах', 'фку': 'космических исследований',
    'вшб': 'высшая школа бизнеса', 'мшэ': 'московская школа экономики',
    'иса': 'стран азии и африки', 'фглп': 'глобальных процессов', 'фмп': 'мировой политики',
    'ффхи': 'физико-химической', 'фби': 'биоинженерии', 'фгу': 'государственного управления',
    'политфак': 'политологии', 'почвфак': 'почвоведения', 'фиясп': 'иностранных языков',
}


def norm(s):
    s = s.lower().replace('ё', 'е')
    return re.sub(r'\s+', ' ', re.sub(r'[^\w\s-]', ' ', s)).strip()


def short(s):
    """Короткий стабильный ключ для callback_data (лимит Telegram: 64 байта)."""
    return format(zlib.crc32(s.encode('utf-8')) & 0xFFFFFFFF, 'x')


def fac_key(name):
    s = name.lower().replace('ё', 'е')
    s = re.sub(r'\(факультет\)', ' ', s)
    s = re.sub(r'\bфакультет\b', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


@dataclass(frozen=True)
class Filters:
    uni: int | None = None
    fac: str | None = None      # ключ группы факультетов (fac_key)
    subj: int | None = None
    olymp: str | None = None    # название олимпиады без профиля
    q: str = ''                 # текст, набранный пользователем

    def active(self):
        return any((self.uni is not None, self.fac, self.subj is not None, self.olymp, self.q))

    def with_(self, dim, value):
        return Filters(**{**self.__dict__, dim: value})


class Index:
    def __init__(self, unis, facs, subjects, olympiads):
        self.unis = unis              # id -> название
        self.facs = facs              # ключ -> название для показа
        self.subjects = subjects      # id -> название
        self.olympiads = olympiads
        self.names = sorted({o['name'] for o in olympiads}, key=norm)

    def values(self, dim):
        if dim == 'uni':
            return list(self.unis.items())
        if dim == 'fac':
            return list(self.facs.items())
        if dim == 'subj':
            return list(self.subjects.items())
        return [(n, n) for n in self.names]

    def label(self, dim, value):
        return dict(self.values(dim)).get(value, str(value))


TEST_SOURCE = 'тестовые данные для демонстрации'  # source_url в db/seed_test.sql


def build(con, include_test=False):
    """Индекс для поиска. Тестовые данные (вуз и олимпиады из seed_test.sql) только по include_test."""
    test_uni = set() if include_test else {
        r[0] for r in con.execute("""SELECT DISTINCT f.university_id FROM olympiad_benefits b
                                     JOIN faculties f ON f.id = b.faculty_id WHERE b.source_url = ?""",
                                  (TEST_SOURCE,))}
    unis = {r['id']: r['short_name'] or r['name']
            for r in con.execute('SELECT id, name, short_name FROM universities ORDER BY id')
            if r['id'] not in test_uni}
    facs, fac_of = {}, {}
    for r in con.execute('SELECT id, university_id, name FROM faculties ORDER BY name'):
        if r['university_id'] in test_uni:
            continue
        k = fac_key(r['name'])
        fac_of[r['id']] = k
        facs.setdefault(k, r['name'])
    olympiads = {}
    for r in con.execute("""SELECT o.id, o.name, o.subject_id, s.name AS subject, o.level, o.url
                            FROM olympiads o JOIN subjects s ON s.id = o.subject_id
                            WHERE ? OR o.source_url <> ?""", (include_test, TEST_SOURCE)):
        olympiads[r['id']] = dict(r) | {'benefits': []}
    used_subjects = {o['subject_id'] for o in olympiads.values()}
    subjects = {r['id']: r['name'] for r in con.execute('SELECT id, name FROM subjects')
                if r['id'] in used_subjects}
    for r in con.execute("""SELECT b.olympiad_id, b.faculty_id, f.university_id, b.benefit_type,
                                   b.diploma_degree, b.grade_from, b.grade_to
                            FROM olympiad_benefits b JOIN faculties f ON f.id = b.faculty_id"""):
        if r['olympiad_id'] not in olympiads or r['faculty_id'] not in fac_of:
            continue
        olympiads[r['olympiad_id']]['benefits'].append({
            'uni': r['university_id'], 'fac': fac_of[r['faculty_id']], 'type': r['benefit_type'],
            'degree': r['diploma_degree'], 'gf': r['grade_from'], 'gt': r['grade_to']})
    return Index(unis, facs, subjects, list(olympiads.values()))


def _rows(o, f, skip):
    rows = o['benefits']
    if f.uni is not None and skip != 'uni':
        rows = [b for b in rows if b['uni'] == f.uni]
    if f.fac and skip != 'fac':
        rows = [b for b in rows if b['fac'] == f.fac]
    return rows


def _ok(o, f, skip):
    """Подходит ли олимпиада под фильтры. skip — измерение, которое пока не учитываем."""
    needs_benefit = (f.uni is not None and skip != 'uni') or (f.fac and skip != 'fac')
    if needs_benefit and not _rows(o, f, skip):
        return False
    if f.subj is not None and skip != 'subj' and o['subject_id'] != f.subj:
        return False
    if f.olymp and skip != 'olymp' and o['name'] != f.olymp:
        return False
    if f.q:
        text = norm(o['name'] + ' ' + o['subject'])
        if not all(t in text for t in norm(f.q).split()):
            return False
    return True


def search(idx, f):
    """Олимпиады, подходящие под фильтры. Сначала с БВИ, затем по уровню и названию."""
    out = []
    for o in idx.olympiads:
        if _ok(o, f, None):
            rows = _rows(o, f, None)
            out.append(o | {'rows': rows, 'bvi': any(b['type'] == 'bvi' for b in rows)})
    out.sort(key=lambda o: (not o['bvi'], o['level'], norm(o['name']), norm(o['subject'])))
    return out


def facet(idx, f, dim):
    """Варианты для одного фильтра с числом олимпиад. Остальные фильтры уже учтены.

    Вариантов с нулём олимпиад нет, поэтому выбрать тупиковое значение нельзя.
    """
    counts = {}
    for o in idx.olympiads:
        if not _ok(o, f, dim):
            continue
        if dim in ('uni', 'fac'):
            vals = {b[dim] for b in _rows(o, f, dim)}
        elif dim == 'subj':
            vals = {o['subject_id']}
        else:
            vals = {o['name']}
        for v in vals:
            counts[v] = counts.get(v, 0) + 1
    names = dict(idx.values(dim))
    out = [(v, names[v], c) for v, c in counts.items()]
    out.sort(key=lambda t: norm(t[1]))
    return out


def match_options(options, text):
    """Варианты, подходящие под набранный текст («мех», «физ», «ВМК»). Лучшие совпадения первыми."""
    toks = []
    for t in norm(text).split():
        toks += norm(ALIASES.get(t, t)).split()
    if not toks:
        return []
    hits = []
    for opt in options:
        n = norm(opt[1])
        if all(t in n for t in toks):
            starts = any(w.startswith(toks[0]) for w in re.split(r'[\s-]', n))
            hits.append((0 if starts else 1, n, opt))
    hits.sort(key=lambda h: h[:2])
    return [h[2] for h in hits]


def guess(idx, f, text):
    """Что имел в виду пользователь, написав текст вне выбора фильтра.

    1. Текст однозначно называет предмет, факультет, олимпиаду или вуз («физика», «мехмат»): ставим фильтр.
    2. Слова есть в названиях олимпиад («всерос», «турнир»): ищем по словам.
    3. Текст подходит под несколько факультетов, предметов и т. п.: предлагаем выбрать.
    Если с текущими фильтрами ничего нет, пробуем то же без них.

    Возвращает None, если ничего не подошло, иначе (фильтры, dim, варианты, без_прежних):
      dim задан, варианты None  — фильтр dim поставлен, можно показывать результаты;
      dim None                  — поиск по словам (фильтры содержат q);
      варианты заданы           — нужно выбрать значение dim из вариантов (как у facet);
      без_прежних               — прежние фильтры пришлось отбросить.
    """
    order = ('subj', 'fac', 'olymp', 'uni')
    bases = [f.with_('q', '')]
    if bases[0].active():
        bases.append(Filters())
    for base in bases:
        dropped = base is not bases[0]
        hits = {dim: match_options(facet(idx, base, dim), text) for dim in order}
        for dim in order:
            if len(hits[dim]) == 1:
                return base.with_(dim, hits[dim][0][0]), dim, None, dropped
        fq = base.with_('q', text)
        if search(idx, fq):
            return fq, None, None, dropped
        for dim in order:
            if hits[dim]:
                return base, dim, hits[dim], dropped
    return None


def resolve(idx, dim, key):
    """Значение фильтра по ключу из callback_data."""
    for value, _ in idx.values(dim):
        if (short(value) if dim in ('fac', 'olymp') else str(value)) == key:
            return value
    return None


def key_of(dim, value):
    return short(value) if dim in ('fac', 'olymp') else str(value)


def rows_for(o, f):
    """Льготы олимпиады, подходящие под фильтры вуза и факультета."""
    return _rows(o, f, None)
