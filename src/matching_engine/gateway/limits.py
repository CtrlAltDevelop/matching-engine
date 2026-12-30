"""Pre-trade sanity limits, checked before an order is sequenced.

These are guards against fat fingers, not risk management: they look at the
book as it is when the request arrives, which may have moved by the time the
order is matched. Market orders carry no price, so only their size is checked.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from matching_engine.gateway.config import Settings
from matching_engine.market import MarketSpec


@dataclass(frozen=True, slots=True)
class Limits:
    max_lots: int | None = None
    band_pct: Decimal | None = None

    def check(self, qty: int, price: int, reference: int) -> None:
        """Raise ``ValueError`` if ``qty`` lots at ``price`` ticks is out of bounds.

        ``price`` 0 means a market order. ``reference`` 0 means nothing has
        traded yet, so there is nothing to measure a band from.
        """
        if self.max_lots is not None and qty > self.max_lots:
            raise ValueError("quantity is above the maximum order size")
        if self.band_pct is None or not price or not reference:
            return
        if abs(price - reference) * 100 > self.band_pct * reference:
            raise ValueError(f"price is more than {self.band_pct}% from the reference price")


class RateLimiter:
    """At most ``rate`` commands a second per account, in bursts of up to ``rate``."""

    def __init__(self, rate: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._interval = 1 / rate
        self._clock = clock
        # account -> when its last command is paid off; absent once that has passed
        self._busy_until: dict[int, float] = {}
        self._sweep_at = 10_000

    def wait(self, account: int, commands: int) -> float:
        """Seconds until ``commands`` more are allowed; 0 counts them and lets them through."""
        now = self._clock()
        busy = max(self._busy_until.get(account, now), now)
        after = busy + commands * self._interval
        # A batch larger than a whole second's worth passes when nothing is owed.
        if busy > now and after - now > 1:
            return min(busy - now, after - now - 1)
        self._busy_until[account] = after
        if len(self._busy_until) > self._sweep_at:
            self._busy_until = {a: t for a, t in self._busy_until.items() if t > now}
            self._sweep_at = max(10_000, 2 * len(self._busy_until))
        return 0

    def refund(self, account: int, commands: int) -> None:
        """Take back what a :meth:`wait` that answered 0 just counted."""
        if account in self._busy_until:
            self._busy_until[account] -= commands * self._interval


def market_limits(settings: Settings) -> dict[str, Limits]:
    """Limits for every configured market; a limit that cannot apply is a startup error."""
    specs: dict[str, MarketSpec] = {s.symbol: s for s in settings.markets}
    max_lots = {}
    for symbol, qty in settings.max_order_qty.items():
        if symbol not in specs:
            raise ValueError(f"ME_MAX_ORDER_QTY: unknown market {symbol!r}")
        try:
            max_lots[symbol] = specs[symbol].to_lots(qty)
        except ValueError as exc:
            raise ValueError(f"ME_MAX_ORDER_QTY: {symbol}: {exc}") from None
    return {s: Limits(max_lots.get(s), settings.price_band_pct) for s in specs}
