"""Parked stop orders, indexed by stop price and by account."""

from __future__ import annotations

from collections.abc import KeysView, ValuesView

import msgspec
from sortedcontainers import SortedList

from matching_engine.domain import MAX_INT64, NewOrder, Side


def trail_level(o: NewOrder, price: int) -> int:
    """A trailing stop's stop price once ``price`` has traded; 0 while it has none."""
    if o.side is Side.BUY:
        level = min(price + o.trail, MAX_INT64)
        return min(level, o.stop_price) if o.stop_price else level
    return max(price - o.trail, o.stop_price, 0)


class StopBook:
    """Stops in arrival order, with price indexes so a command only looks at what it hits."""

    __slots__ = ("_accounts", "_arrivals", "_buys", "_count", "_sells", "orders", "trailing")

    def __init__(self) -> None:
        # Arrival order. Public for the engine's hot path, which must not mutate it.
        self.orders: dict[int, NewOrder] = {}
        self._arrivals: dict[int, int] = {}
        self._count = 0
        # (stop_price, arrival, order_id): a buy fires from the low end, a sell from the high.
        self._buys: SortedList[tuple[int, int, int]] = SortedList()
        self._sells: SortedList[tuple[int, int, int]] = SortedList()
        self._accounts: dict[int, dict[int, None]] = {}
        self.trailing: dict[int, None] = {}  # ids whose stop price follows the market

    def __len__(self) -> int:
        return len(self.orders)

    def __contains__(self, order_id: object) -> bool:
        return order_id in self.orders

    def get(self, order_id: int) -> NewOrder | None:
        return self.orders.get(order_id)

    def keys(self) -> KeysView[int]:
        return self.orders.keys()

    def values(self) -> ValuesView[NewOrder]:
        return self.orders.values()

    def of(self, account: int) -> list[NewOrder]:
        """One account's stops, in arrival order."""
        return [self.orders[i] for i in self._accounts.get(account, ())]

    def add(self, o: NewOrder) -> None:
        self._count += 1
        self.orders[o.order_id] = o
        self._arrivals[o.order_id] = self._count
        self._accounts.setdefault(o.account, {})[o.order_id] = None
        if o.trail:
            self.trailing[o.order_id] = None
        if o.stop_price:  # a trailing stop has none until something trades
            self._side(o).add((o.stop_price, self._count, o.order_id))

    def remove(self, o: NewOrder) -> None:
        del self.orders[o.order_id]
        arrival = self._arrivals.pop(o.order_id)
        if o.stop_price:
            self._side(o).remove((o.stop_price, arrival, o.order_id))
        self.trailing.pop(o.order_id, None)
        ids = self._accounts[o.account]
        del ids[o.order_id]
        if not ids:
            del self._accounts[o.account]

    def ratchet(self, price: int) -> None:
        """Move trailing stops after a trade at ``price``, only ever towards the market."""
        # shortcut: visits every trailing stop per trade; index by watermark if they grow large
        for order_id in self.trailing:
            o = self.orders[order_id]
            level = trail_level(o, price)
            if level == o.stop_price:
                continue
            key = self._arrivals[order_id]
            if o.stop_price:
                self._side(o).remove((o.stop_price, key, order_id))
            self.orders[order_id] = msgspec.structs.replace(o, stop_price=level)
            self._side(o).add((level, key, order_id))

    def hit(self, last: int) -> list[NewOrder]:
        """Every stop the price ``last`` has reached, in arrival order."""
        if not last:
            return []
        buys, sells = self._buys, self._sells
        found: list[tuple[int, int, int]] = []
        if buys and buys[0][0] <= last:
            found += buys[: buys.bisect_left((last + 1, 0, 0))]
        if sells and sells[-1][0] >= last:
            found += sells[sells.bisect_left((last, 0, 0)) :]
        found.sort(key=lambda entry: entry[1])
        return [self.orders[entry[2]] for entry in found]

    def _side(self, o: NewOrder) -> SortedList[tuple[int, int, int]]:
        return self._buys if o.side is Side.BUY else self._sells
