"""WebSocket fan-out: public trades and L2 depth, and per-account executions.

The matching loop must never wait for a reader. Each subscriber gets a
bounded queue; publishing is ``put_nowait``, and a subscriber whose queue is
full is disconnected rather than allowed to slow the market down or grow
memory without bound. A client that reconnects gets a fresh depth snapshot,
which is always a correct place to resume from.

Depth is pushed as a full top-``n`` snapshot after any batch that changed it.
That costs more bandwidth than incremental deltas, but a client can never
apply one out of order or miss one and drift.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

import msgspec

from matching_engine.book import Depth, DepthLevel
from matching_engine.domain import Side
from matching_engine.engine import MatchingEngine
from matching_engine.events import Event, OrderTriggered, Trade
from matching_engine.market import MarketSpec


class Subscriber:
    __slots__ = ("queue",)

    def __init__(self, maxsize: int) -> None:
        # ``None`` is the hang-up sentinel: the hub dropped this subscriber.
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize + 1)


class MarketDataHub:
    def __init__(self, spec: MarketSpec, *, depth_levels: int, subscriber_queue: int) -> None:
        self.spec = spec
        self._depth_levels = depth_levels
        self._subscriber_queue = subscriber_queue
        self._subscribers: set[Subscriber] = set()
        self._accounts: dict[int, set[Subscriber]] = {}
        self._last_depth: Depth | None = None
        self.dropped = 0  # subscribers disconnected for falling behind

    @property
    def subscribers(self) -> int:
        return len(self._subscribers) + sum(len(group) for group in self._accounts.values())

    def subscribe(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Register a subscriber and return the depth snapshot to send it first."""
        subscriber = Subscriber(self._subscriber_queue)
        self._subscribers.add(subscriber)
        depth = engine.book.depth(self._depth_levels)
        self._last_depth = depth
        return subscriber, self._depth_message(engine.last_seq, depth)

    def subscribe_account(self, account: int, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Register for one account's executions; return the greeting to send first."""
        subscriber = Subscriber(self._subscriber_queue)
        self._accounts.setdefault(account, set()).add(subscriber)
        hello = {
            "type": "subscribed",
            "symbol": self.spec.symbol,
            "account": account,
            "seq": engine.last_seq,
        }
        return subscriber, msgspec.json.encode(hello).decode()

    def unsubscribe(self, subscriber: Subscriber) -> None:
        self._subscribers.discard(subscriber)
        for account, group in list(self._accounts.items()):
            group.discard(subscriber)
            if not group:
                del self._accounts[account]

    def publish(self, events: Iterable[Event], engine: MatchingEngine) -> None:
        """Push one batch's executions and trades, then the new depth if it changed."""
        if self._accounts:
            events = list(events)
            self._publish_accounts(events)
        if not self._subscribers:
            return
        spec = self.spec
        for e in events:
            if type(e) is Trade:
                trade = {
                    "type": "trade",
                    "symbol": spec.symbol,
                    "seq": e.seq,
                    "ts": e.ts,
                    "trade_id": e.trade_id,
                    "price": spec.price(e.price),
                    "qty": spec.qty(e.qty),
                    "taker_side": e.taker_side,
                }
                self._broadcast(msgspec.json.encode(trade).decode())
        depth = engine.book.depth(self._depth_levels)
        if depth != self._last_depth:
            self._last_depth = depth
            self._broadcast(self._depth_message(engine.last_seq, depth))

    def _publish_accounts(self, events: list[Event]) -> None:
        spec = self.spec
        for e in events:
            if type(e) is OrderTriggered:
                self._notify(e.account, "order_triggered", e.seq, e.ts, {"order_id": e.order_id})
            elif type(e) is Trade:
                maker_side = Side.SELL if e.taker_side is Side.BUY else Side.BUY
                for account, order_id, side, liquidity, remaining in (
                    (e.maker_account, e.maker_order_id, maker_side, "maker", e.maker_remaining),
                    (e.taker_account, e.taker_order_id, e.taker_side, "taker", e.taker_remaining),
                ):
                    fill = {
                        "trade_id": e.trade_id,
                        "order_id": order_id,
                        "side": side,
                        "liquidity": liquidity,
                        "price": spec.price(e.price),
                        "qty": spec.qty(e.qty),
                        "remaining": spec.qty(remaining),
                    }
                    self._notify(account, "fill", e.seq, e.ts, fill)

    def _notify(self, account: int, kind: str, seq: int, ts: int, body: dict[str, object]) -> None:
        group = self._accounts.get(account)
        if not group:
            return
        head = {"type": kind, "symbol": self.spec.symbol, "account": account, "seq": seq, "ts": ts}
        message = msgspec.json.encode(head | body).decode()
        for subscriber in list(group):
            self._send(subscriber, message)

    def _depth_message(self, seq: int, depth: Depth) -> str:
        spec = self.spec

        def side(levels: list[DepthLevel]) -> list[list[object]]:
            return [[spec.price(lvl.price), spec.qty(lvl.qty), lvl.orders] for lvl in levels]

        message = {
            "type": "depth",
            "symbol": spec.symbol,
            "seq": seq,
            "bids": side(depth.bids),
            "asks": side(depth.asks),
        }
        return msgspec.json.encode(message).decode()

    def _broadcast(self, message: str) -> None:
        for subscriber in list(self._subscribers):
            self._send(subscriber, message)

    def _send(self, subscriber: Subscriber, message: str) -> None:
        if subscriber.queue.qsize() >= self._subscriber_queue:
            self._drop(subscriber)
        else:
            subscriber.queue.put_nowait(message)

    def _drop(self, subscriber: Subscriber) -> None:
        self.unsubscribe(subscriber)
        self.dropped += 1
        subscriber.queue.put_nowait(None)  # the spare slot reserved for exactly this
