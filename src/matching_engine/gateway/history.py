"""Bounded, in-memory history kept beside a market. Lost on restart.

Nothing here feeds back into the engine, so it can be dropped at any time
without affecting matching or recovery.
"""

from __future__ import annotations

import itertools
from collections import OrderedDict, deque
from collections.abc import Iterable
from typing import Literal

import msgspec

from matching_engine.engine import MatchingEngine
from matching_engine.events import (
    Event,
    OrderCancelled,
    OrderRejected,
    OrderTriggered,
    RejectReason,
    Trade,
)

CLOSED_ORDERS_KEPT = 10_000  # per market
TRADES_KEPT = 10_000
MINUTES_KEPT = 7 * 24 * 60  # one-minute candles with trades: at least a week
MINUTE_NS = 60 * 10**9
DAY_MINUTES = 24 * 60

# These refuse a cancel or amend of some order; they say nothing about the order itself.
_NOT_AN_OUTCOME = frozenset({RejectReason.UNKNOWN_ORDER, RejectReason.NOT_ORDER_OWNER})


class ClosedOrder(msgspec.Struct, frozen=True):
    account: int
    status: Literal["filled", "cancelled", "rejected"]
    remaining: int  # lots left unfilled when it closed


class ClosedOrders:
    """How recently finished orders ended, for status queries."""

    def __init__(self, capacity: int = CLOSED_ORDERS_KEPT) -> None:
        self._orders: OrderedDict[int, ClosedOrder] = OrderedDict()
        self._capacity = capacity

    def get(self, order_id: int) -> ClosedOrder | None:
        return self._orders.get(order_id)

    def record(self, events: Iterable[Event], engine: MatchingEngine) -> None:
        triggered: set[int] = set()
        for e in events:
            if type(e) is Trade:
                if not e.maker_remaining:
                    self._close(e.maker_order_id, ClosedOrder(e.maker_account, "filled", 0))
                if not e.taker_remaining:
                    self._close(e.taker_order_id, ClosedOrder(e.taker_account, "filled", 0))
            elif type(e) is OrderCancelled:
                self._close(e.order_id, ClosedOrder(e.account, "cancelled", e.remaining))
            elif type(e) is OrderTriggered:
                triggered.add(e.order_id)
            elif type(e) is OrderRejected and e.reason not in _NOT_AN_OUTCOME:
                # Only a new order (its id is the seq) or a fired stop can end this way.
                is_new = e.order_id == e.seq or e.order_id in triggered
                if is_new and e.order_id not in engine.book.orders:
                    self._close(e.order_id, ClosedOrder(e.account, "rejected", 0))

    def _close(self, order_id: int, order: ClosedOrder) -> None:
        self._orders[order_id] = order
        if len(self._orders) > self._capacity:
            self._orders.popitem(last=False)


class Candle(msgspec.Struct, frozen=True):
    start: int  # ns since the epoch, a multiple of the interval
    open: int  # prices in ticks
    high: int
    low: int
    close: int
    volume: int  # lots
    trades: int

    def add(self, later: Candle) -> Candle:
        """This candle extended by one that follows it."""
        return Candle(
            self.start,
            self.open,
            max(self.high, later.high),
            min(self.low, later.low),
            later.close,
            self.volume + later.volume,
            self.trades + later.trades,
        )


class TradeHistory:
    """The newest trades, and one-minute candles from which longer ones are built."""

    def __init__(self, trades_kept: int = TRADES_KEPT, minutes_kept: int = MINUTES_KEPT) -> None:
        self._trades: deque[Trade] = deque(maxlen=trades_kept)
        self._minutes: deque[Candle] = deque(maxlen=minutes_kept)

    def record(self, events: Iterable[Event]) -> None:
        for e in events:
            if type(e) is not Trade:
                continue
            self._trades.append(e)
            start = e.ts - e.ts % MINUTE_NS
            candle = Candle(start, e.price, e.price, e.price, e.price, e.qty, 1)
            # The sequencer's timestamps never go back, so only the last one can be open.
            if self._minutes and self._minutes[-1].start == start:
                self._minutes[-1] = self._minutes[-1].add(candle)
            else:
                self._minutes.append(candle)

    def day(self, now_ns: int) -> Candle | None:
        """The last 24 hours, this minute included, as one candle; ``None`` if no trade."""
        since = now_ns - now_ns % MINUTE_NS - (DAY_MINUTES - 1) * MINUTE_NS
        total: Candle | None = None
        for minute in reversed(self._minutes):
            if minute.start < since:
                break
            total = minute if total is None else minute.add(total)
        return total

    def recent(
        self, limit: int, after: int | None = None, before: int | None = None
    ) -> list[Trade]:
        """Up to ``limit`` trades, oldest first: the newest, or those next to a trade id.

        ``after`` pages forwards from an id, ``before`` backwards. Both exclude it.
        """
        if not self._trades:
            return []
        first, size = self._trades[0].trade_id, len(self._trades)  # ids have no gaps
        start = 0 if after is None else min(size, max(0, after + 1 - first))
        stop = size if before is None else min(size, max(0, before - first))
        if after is None:
            start = max(start, stop - limit)
        return list(itertools.islice(self._trades, start, max(start, min(stop, start + limit))))

    def fills_of(self, account: int, limit: int, after: int) -> list[Trade]:
        """The account's newest fills among the trades kept, oldest first."""
        mine: list[Trade] = []
        for t in reversed(self._trades):
            if t.trade_id <= after or len(mine) == limit:
                break
            if account in (t.maker_account, t.taker_account):
                mine.append(t)
        return mine[::-1]

    def candles(
        self, width_ns: int, limit: int, since: int = 0, until: int | None = None
    ) -> list[Candle]:
        """Up to ``limit`` newest candles of ``width_ns`` (a multiple of a minute).

        Only those that start at or after ``since`` and before ``until``.
        """
        out: list[Candle] = []  # newest first: stop as soon as ``limit`` are complete
        for minute in reversed(self._minutes):
            start = minute.start - minute.start % width_ns
            if until is not None and start >= until:
                continue
            if start < since:
                break
            earlier = msgspec.structs.replace(minute, start=start)
            if out and out[-1].start == start:
                out[-1] = earlier.add(out[-1])
            elif len(out) == limit:
                break
            else:
                out.append(earlier)
        return out[::-1]
