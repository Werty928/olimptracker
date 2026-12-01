import time
from dataclasses import dataclass, field

RATE = 1.0
BURST = 12
MUTES = (15, 60, 300, 1800)
FORGIVE = 3600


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
        now = self.clock()
        for key in [k for k, s in self.state.items()
                    if now - s.last > self.forgive and now >= s.muted_until]:
            del self.state[key]


def wait_text(seconds):
    seconds = max(1, round(seconds))
    if seconds < 60:
        return f'{seconds} с'
    return f'{round(seconds / 60)} мин'
