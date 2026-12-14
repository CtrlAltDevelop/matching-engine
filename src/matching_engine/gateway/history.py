"""Bounded, in-memory history kept beside a market. Lost on restart.

Nothing here feeds back into the engine, so it can be dropped at any time
without affecting matching or recovery.
"""

from __future__ import annotations

from collections import OrderedDict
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
