"""WebSocket fan-out: public trades and L2 depth, and per-account executions.

The matching loop must never wait for a reader. Each subscriber gets a
bounded queue; publishing is ``put_nowait``, and a subscriber whose queue is
full is disconnected rather than allowed to slow the market down or grow
memory without bound. A client that reconnects gets a fresh depth snapshot,
which is always a correct place to resume from.

By default depth is pushed as a full top-``n`` snapshot after any batch that
changed it. That costs more bandwidth than deltas, but a client can never apply
one out of order or miss one and drift. A client that asks for the incremental
feed gets one snapshot, then only the levels that changed, every message
numbered by ``feed_seq`` with no gaps so that a miss is detectable.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

import msgspec

from matching_engine.book import CHANGED, REMOVED, Depth, DepthLevel
from matching_engine.domain import Side
from matching_engine.engine import MatchingEngine
from matching_engine.events import Event, ModeChanged, OrderTriggered, RulesChanged, Trade
from matching_engine.gateway.schemas import render_event
from matching_engine.market import MarketSpec


class Subscriber:
    __slots__ = ("queue",)

    def __init__(self, maxsize: int) -> None:
        # ``None`` is the hang-up sentinel: the hub dropped this subscriber.
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize + 1)


# one side of the top-n book as last sent to incremental subscribers: price -> (qty, orders)
type _Levels = dict[int, tuple[int, int]]


def _levels(levels: list[DepthLevel]) -> _Levels:
    return {lvl.price: (lvl.qty, lvl.orders) for lvl in levels}


class MarketDataHub:
    def __init__(self, spec: MarketSpec, *, depth_levels: int, subscriber_queue: int) -> None:
        self.spec = spec
        self._depth_levels = depth_levels
        self._subscriber_queue = subscriber_queue
        self._subscribers: set[Subscriber] = set()
        self._accounts: dict[int, set[Subscriber]] = {}
        self._lifecycle: dict[int, set[Subscriber]] = {}  # also in _accounts, for the fills
        self._incremental: set[Subscriber] = set()
        self._trades: set[Subscriber] = set()
        self._bbo: set[Subscriber] = set()
        self._last_bbo: Depth | None = None
        self._events: set[Subscriber] = set()  # the operator's drop copy
        self._feed_seq = 0
        self._orders: set[Subscriber] = set()  # the L3 feed
        self._l3_seq = 0
        self._sent: tuple[_Levels, _Levels] = ({}, {})
        self._last_depth: Depth | None = None
        self.dropped = 0  # subscribers disconnected for falling behind

    @property
    def subscribers(self) -> int:
        accounts = sum(len(group) for group in self._accounts.values())
        return accounts + sum(map(len, self._public()))

    def _public(self) -> tuple[set[Subscriber], ...]:
        return (
            self._subscribers,
            self._incremental,
            self._orders,
            self._trades,
            self._bbo,
            self._events,
        )

    def subscribe(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Register a subscriber and return the depth snapshot to send it first."""
        subscriber = Subscriber(self._subscriber_queue)
        self._subscribers.add(subscriber)
        depth = engine.book.depth(self._depth_levels)
        self._last_depth = depth
        return subscriber, self._depth_message(engine.last_seq, depth)

    def subscribe_incremental(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Like :meth:`subscribe`, for the incremental feed."""
        subscriber = Subscriber(self._subscriber_queue)
        self._incremental.add(subscriber)
        # The engine only changes in the same step as publish(), so this is also
        # what every earlier incremental subscriber has already been told.
        depth = engine.book.depth(self._depth_levels)
        self._sent = _levels(depth.bids), _levels(depth.asks)
        snapshot = {
            "type": "l2_snapshot",
            "symbol": self.spec.symbol,
            "feed_seq": self._feed_seq,
            "seq": engine.last_seq,
            "bids": self._render(self._sent[0]),
            "asks": self._render(self._sent[1]),
        }
        return subscriber, msgspec.json.encode(snapshot).decode()

    def subscribe_trades(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Public trades and nothing else."""
        return self._join(self._trades), self._hello(engine)

    def subscribe_events(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Every event, accounts included: for operators."""
        return self._join(self._events), self._hello(engine)

    def subscribe_bbo(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """The best bid and ask, whenever either changes."""
        self._last_bbo = engine.book.depth(1)
        return self._join(self._bbo), self._bbo_message(engine.last_seq, self._last_bbo)

    def _join(self, group: set[Subscriber]) -> Subscriber:
        subscriber = Subscriber(self._subscriber_queue)
        group.add(subscriber)
        return subscriber

    def _hello(self, engine: MatchingEngine, **about: object) -> str:
        head = {"type": "subscribed", "symbol": self.spec.symbol}
        return msgspec.json.encode(head | about | {"seq": engine.last_seq}).decode()

    def subscribe_l3(self, engine: MatchingEngine) -> tuple[Subscriber, str]:
        """Register for per-order changes; return the whole book to send first."""
        book = engine.book
        # With no listener, anything left over is already part of the snapshot below.
        if not self._orders or book.dirty is None:
            book.dirty = {}
        subscriber = Subscriber(self._subscriber_queue)
        self._orders.add(subscriber)
        snapshot = {
            "type": "l3_snapshot",
            "symbol": self.spec.symbol,
            "feed_seq": self._l3_seq,
            "seq": engine.last_seq,
            "orders": [self._order(o.order_id, o.side, o.price, o.qty) for o in book.entries()],
        }
        return subscriber, msgspec.json.encode(snapshot).decode()

    def _order(self, order_id: int, side: Side, price: int, qty: int) -> dict[str, object]:
        spec = self.spec
        shown = {"price": spec.price(price), "qty": spec.qty(qty)}
        return {"order_id": order_id, "side": side} | shown

    def subscribe_account(
        self, account: int, engine: MatchingEngine, *, lifecycle: bool = False
    ) -> tuple[Subscriber, str]:
        """Register for one account's executions; return the greeting to send first.

        With ``lifecycle``, also for everything else that happens to its orders.
        """
        subscriber = self._join(self._accounts.setdefault(account, set()))
        if lifecycle:
            self._lifecycle.setdefault(account, set()).add(subscriber)
        return subscriber, self._hello(engine, account=account)

    def unsubscribe(self, subscriber: Subscriber) -> None:
        for public in self._public():
            public.discard(subscriber)
        for accounts in (self._accounts, self._lifecycle):
            for account, group in list(accounts.items()):
                group.discard(subscriber)
                if not group:
                    del accounts[account]

    def publish(self, events: Iterable[Event], engine: MatchingEngine) -> None:
        """Push one batch's executions and trades, then the new depth if it changed."""
        if self._accounts or self._events:
            events = list(events)
            self._publish_accounts(events)
            for e in events if self._events else ():
                self._broadcast(self._event_message(e), self._events)
        if not self._orders:
            engine.book.dirty = None
        # The L2 depth is only built for those who get it.
        wants_depth = bool(self._subscribers or self._incremental)
        if not (wants_depth or self._orders or self._trades or self._bbo):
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
                message = msgspec.json.encode(trade).decode()
                self._broadcast(message, self._subscribers)
                self._broadcast(message, self._trades)
                if self._incremental:
                    self._broadcast_incremental(trade)
                if self._orders:
                    self._broadcast_l3(trade)
        if wants_depth:
            depth = engine.book.depth(self._depth_levels)
            if depth != self._last_depth:
                self._last_depth = depth
                if self._subscribers:
                    self._broadcast(self._depth_message(engine.last_seq, depth), self._subscribers)
            if self._incremental:
                self._publish_changes(depth, engine.last_seq)
        if self._bbo:
            best = engine.book.depth(1)
            if best != self._last_bbo:
                self._last_bbo = best
                self._broadcast(self._bbo_message(engine.last_seq, best), self._bbo)
        if self._orders:
            self._publish_orders(engine)

    def _publish_changes(self, depth: Depth, seq: int) -> None:
        now = _levels(depth.bids), _levels(depth.asks)
        changed = []
        for old, new in zip(self._sent, now, strict=True):
            side = {price: level for price, level in new.items() if old.get(price) != level}
            side.update((price, (0, 0)) for price in old.keys() - new.keys())  # gone
            changed.append(self._render(side))
        self._sent = now
        if any(changed):
            bids, asks = changed
            update = {"type": "l2_update", "symbol": self.spec.symbol}
            self._broadcast_incremental(update | {"seq": seq, "bids": bids, "asks": asks})

    def _publish_orders(self, engine: MatchingEngine) -> None:
        """Deletes and in-place changes, then orders that (re)joined a queue, in queue order."""
        book = engine.book
        dirty, book.dirty = book.dirty, {}
        if not dirty:
            return
        changes: list[dict[str, object]] = []
        joined = []
        for order_id, what in dirty.items():
            if what == REMOVED:
                changes.append({"action": "delete", "order_id": order_id})
            elif what == CHANGED:
                o = book.orders[order_id]
                body = self._order(order_id, o.side, o.price, o.remaining)
                changes.append({"action": "change"} | body)
            else:
                joined.append(book.orders[order_id])
        changes += [
            {"action": "add"} | self._order(o.order_id, o.side, o.price, o.remaining)
            for o in sorted(joined, key=lambda o: o.arrival)
        ]
        update = {"type": "l3_update", "symbol": self.spec.symbol, "seq": engine.last_seq}
        self._broadcast_l3(update | {"changes": changes})

    def _broadcast_l3(self, body: dict[str, object]) -> None:
        self._l3_seq += 1
        message = msgspec.json.encode(body | {"feed_seq": self._l3_seq}).decode()
        for subscriber in list(self._orders):
            self._send(subscriber, message)

    def _broadcast_incremental(self, body: dict[str, object]) -> None:
        self._feed_seq += 1
        message = msgspec.json.encode(body | {"feed_seq": self._feed_seq}).decode()
        for subscriber in list(self._incremental):
            self._send(subscriber, message)

    def _render(self, levels: _Levels) -> list[list[object]]:
        spec = self.spec
        return [[spec.price(p), spec.qty(q), orders] for p, (q, orders) in levels.items()]

    def _event_message(self, e: Event) -> str:
        body = {"symbol": self.spec.symbol} | render_event(self.spec, e)
        return msgspec.json.encode(body).decode()

    def _bbo_message(self, seq: int, best: Depth) -> str:
        def touch(levels: list[DepthLevel]) -> list[object] | None:
            return self._render(_levels(levels))[0] if levels else None

        head = {"type": "bbo", "symbol": self.spec.symbol, "seq": seq}
        return msgspec.json.encode(
            head | {"bid": touch(best.bids), "ask": touch(best.asks)}
        ).decode()

    def _publish_accounts(self, events: list[Event]) -> None:
        spec = self.spec
        for e in events:
            if self._lifecycle and not isinstance(
                e, Trade | OrderTriggered | ModeChanged | RulesChanged
            ):
                group = self._lifecycle.get(e.account)
                if group:
                    self._broadcast(self._event_message(e), group)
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

    def _broadcast(self, message: str, group: set[Subscriber]) -> None:
        for subscriber in list(group):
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
