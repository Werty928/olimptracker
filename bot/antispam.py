"""Защита от флуда: ограничение частоты запросов от одного пользователя.

Модуль не знает про Telegram. Работает по принципу «ведра с жетонами»: у каждого пользователя
до BURST жетонов, каждый запрос (сообщение или нажатие кнопки) тратит один, жетоны восполняются
со скоростью RATE в секунду. Когда жетоны кончились, пользователь получает паузу. Каждый следующий
флуд удлиняет паузу (MUTES); если час вёл себя спокойно, счётчик нарушений обнуляется.

Обычный человек не упирается в лимит: 12 нажатий подряд и дальше по одному в секунду.
"""
import time
from dataclasses import dataclass, field

RATE = 1.0                      # жетонов в секунду
BURST = 12                      # запас жетонов
MUTES = (15, 60, 300, 1800)     # паузы за 1-й, 2-й, 3-й и следующие флуды, секунд
FORGIVE = 3600                  # через сколько секунд без флуда нарушения забываются


@dataclass
class _State:
    tokens: float
    last: float
    muted_until: float = 0.0
    strikes: int = 0
    last_strike: float = field(default=0.0)


class Limiter:
    def __init__(self, rate=RATE, burst=BURST, mutes=MUTES, forgive=FORGIVE, clock=time.monotonic):
        self.rate, self.burst, self.mutes, self.forgive, self.clock = rate, burst, mutes, forgive, clock
        self.state = {}

    def hit(self, key):
        """Учитывает запрос. Возвращает (решение, секунд до конца паузы).

        'ok'   — обрабатываем;
        'warn' — флуд: только что выдана пауза, пользователя надо предупредить один раз;
        'drop' — пауза ещё идёт: молча пропускаем.
        """
        now = self.clock()
        s = self.state.get(key)
        if s is None:
            s = self.state[key] = _State(tokens=self.burst, last=now)
        if now < s.muted_until:
            return 'drop', s.muted_until - now
        if s.strikes and now - s.last_strike > self.forgive:
            s.strikes = 0
        s.tokens = min(self.burst, s.tokens + (now - s.last) * self.rate)
        s.last = now
        if s.tokens >= 1:
            s.tokens -= 1
            return 'ok', 0
        mute = self.mutes[min(s.strikes, len(self.mutes) - 1)]
        s.strikes += 1
        s.last_strike = now
        s.muted_until = now + mute
        return 'warn', mute

    def prune(self):
        """Забывает тех, кто давно ничего не присылал: память не растёт бесконечно."""
        now = self.clock()
        for key in [k for k, s in self.state.items()
                    if now - s.last > self.forgive and now >= s.muted_until]:
            del self.state[key]


def wait_text(seconds):
    seconds = max(1, round(seconds))
    if seconds < 60:
        return f'{seconds} с'
    return f'{round(seconds / 60)} мин'
