"""The matching engine for one market.

Single-threaded and deterministic by construction: no clock, no randomness,
no I/O. Its only input is a :class:`SequencedCommand` and its only output is
the list of events that command caused, so the same log replayed into a fresh
engine produces the same events and the same book, every time.
"""

from __future__ import annotations

import hashlib
import heapq
import struct
from collections import OrderedDict

import msgspec

from matching_engine.auction import clearing_price
from matching_engine.book import (
    CHANGED,
    BookEntry,
    BookSide,
    OrderBook,
    PriceLevel,
    RestingOrder,
)
from matching_engine.domain import (
    MAX_ICEBERG_SLICES,
    MAX_INT64,
    CancelAll,
    CancelOrder,
    Command,
    ExpireOrders,
    MarketMode,
    NewOrder,
    OrderType,
    ReplaceOrder,
    SelfTradePrevention,
    SequencedCommand,
    SetMode,
    Side,
    TimeInForce,
)
from matching_engine.events import (
    CancelReason,
    Event,
    ModeChanged,
    OrderAccepted,
    OrderCancelled,
    OrderRejected,
    OrderReplaced,
    OrderTriggered,
    RejectReason,
    Trade,
)
from matching_engine.stops import StopBook, trail_level

# A market order crosses every level: compare its "limit key" as +infinity.
_NO_LIMIT = MAX_INT64


_HASH_COUNTERS = struct.Struct("<QQq")
_HASH_ORDER = struct.Struct("<QQ?qq")
_TIF_ORDER = tuple(TimeInForce)
_STP_ORDER = tuple(SelfTradePrevention)
_OPEN = MarketMode.OPEN  # bound once: an enum member lookup costs on the hot path
# How many client order ids a market remembers, oldest dropped first. Replay depends on it,
# so it is part of the log format, not a setting.
CLIENT_ID_WINDOW = 100_000
_HASH_STOP = struct.Struct("<QQ?qqqBBB")
# Iceberg and good-till-date fields, hashed only when set so older hashes still match.
_HASH_EXTRA = struct.Struct("<qqq")


class SequenceError(ValueError):
    """A command arrived with a sequence number that is not the next one."""


class ClientOrder(msgspec.Struct, frozen=True):
    """What a client order id first did, so a retry can be given the same answer."""

    order: NewOrder
    events: list[Event]


class EngineState(msgspec.Struct, frozen=True):
    """Everything needed to rebuild an engine: counters plus the book in priority order."""

    last_seq: int
    next_trade_id: int
    orders: list[BookEntry]
    last_trade_price: int = 0  # 0: nothing has traded yet, so no stop can trigger
    stops: list[NewOrder] = []  # parked stop orders, in arrival order
    client_orders: list[ClientOrder] = []  # oldest first
    mode: MarketMode = MarketMode.OPEN


class MatchingEngine:
    __slots__ = (
        "_expiries",
        "book",
        "client_orders",
        "last_seq",
        "last_trade_price",
        "mode",
        "next_trade_id",
        "stops",
    )

    def __init__(self) -> None:
        self.book = OrderBook()
        self.last_seq = 0
        self.next_trade_id = 1
        self.last_trade_price = 0
        self.mode = MarketMode.OPEN
        self.stops = StopBook()  # triggered in arrival order
        self.client_orders: OrderedDict[tuple[int, str], ClientOrder] = OrderedDict()
        # (expire_at, order_id) heap. Entries of orders already gone are skipped when due.
        self._expiries: list[tuple[int, int]] = []

    def next_expiry(self) -> int:
        """When the earliest good-till-date order is due, 0 if there is none."""
        return self._expiries[0][0] if self._expiries else 0

    def _expires(self, expire_at: int, order_id: int) -> None:
        if expire_at:
            heapq.heappush(self._expiries, (expire_at, order_id))

    @classmethod
    def restore(cls, state: EngineState) -> MatchingEngine:
        """Rebuild an engine from :meth:`export_state`, queue positions included.

        Entries arrive best level first and oldest first within a level, so
        appending them in order recreates every FIFO queue exactly.
        """
        engine = cls()
        engine.last_seq = state.last_seq
        engine.next_trade_id = state.next_trade_id
        engine.last_trade_price = state.last_trade_price
        for stop in state.stops:
            engine.stops.add(stop)
            engine._expires(stop.expire_at, stop.order_id)
        engine.mode = state.mode
        engine.client_orders.update(
            ((c.order.account, c.order.client_order_id), c) for c in state.client_orders
        )
        add = engine.book.add
        for e in state.orders:
            add(
                RestingOrder(
                    e.order_id,
                    e.account,
                    e.side,
                    e.price,
                    e.qty,
                    e.hidden,
                    e.peak,
                    e.expire_at,
                )
            )
            engine._expires(e.expire_at, e.order_id)
        return engine

    def export_state(self) -> EngineState:
        return EngineState(
            self.last_seq,
            self.next_trade_id,
            list(self.book.entries()),
            self.last_trade_price,
            list(self.stops.values()),
            list(self.client_orders.values()),
            self.mode,
        )

    def state_hash(self) -> str:
        """A fingerprint of the full engine state, queue order included.

        Two engines with the same hash hold the same orders at the same queue
        positions and will react identically to any future command, which is
        what the replay and recovery tests compare.
        """
        digest = hashlib.blake2b(
            _HASH_COUNTERS.pack(self.last_seq, self.next_trade_id, self.last_trade_price),
            digest_size=32,
        )
        pack = _HASH_ORDER.pack
        for e in self.book.entries():
            digest.update(pack(e.order_id, e.account, e.side is Side.BUY, e.price, e.qty))
            if e.peak or e.expire_at:
                digest.update(_HASH_EXTRA.pack(e.hidden, e.peak, e.expire_at))
        for o in self.stops.values():
            digest.update(
                _HASH_STOP.pack(
                    o.order_id,
                    o.account,
                    o.side is Side.BUY,
                    o.stop_price,
                    o.price,
                    o.qty,
                    o.order_type is OrderType.MARKET,
                    _TIF_ORDER.index(o.tif),
                    _STP_ORDER.index(o.stp),
                )
            )
            if o.display_qty or o.expire_at or o.trail:
                digest.update(_HASH_EXTRA.pack(o.display_qty, o.expire_at, o.trail))
        if self.client_orders:  # skipped when empty, so older snapshots' hashes still match
            digest.update(msgspec.msgpack.encode(list(self.client_orders.values())))
        if self.mode is not MarketMode.OPEN:
            digest.update(self.mode.encode())
        return digest.hexdigest()

    def process(self, sc: SequencedCommand) -> list[Event]:
        """Apply one command and return everything it caused, in order."""
        seq = sc.seq
        if seq <= self.last_seq:
            raise SequenceError(f"seq {seq} is not after {self.last_seq}")
        self.last_seq = seq
        cmd = sc.command
        key = None
        if type(cmd) is NewOrder and cmd.client_order_id:
            key = (cmd.account, cmd.client_order_id)
            if key in self.client_orders:
                reason = RejectReason.DUPLICATE_CLIENT_ORDER_ID
                return [OrderRejected(seq, sc.ts, cmd.order_id, cmd.account, reason)]
        if self.mode is not _OPEN:
            refused = self._refused_by_mode(cmd, seq, sc.ts)
            if refused is not None:
                return [refused]
        expired: list[Event] | None = None  # no list per command: it would feed the GC
        if self._expiries and self._expiries[0][0] <= sc.ts:
            expired = self._expire(seq, sc.ts)
        if type(cmd) is NewOrder:
            events = (
                self._park_stop(cmd, seq, sc.ts)
                if cmd.stop_price or cmd.trail
                else self._new_order(cmd, seq, sc.ts)
            )
        elif type(cmd) is CancelOrder:
            events = self._cancel(cmd, seq, sc.ts)
        elif type(cmd) is CancelAll:
            events = self._cancel_all(cmd, seq, sc.ts)
        elif type(cmd) is SetMode:
            events, due = self._set_mode(cmd, seq, sc.ts)
            expired = (expired or []) + due
        elif type(cmd) is ReplaceOrder:
            events = self._replace(cmd, seq, sc.ts)
        else:
            assert type(cmd) is ExpireOrders
            events = []
        # Nothing fires while an auction collects, or while its book is still crossed.
        if self.stops.orders and self.mode is not MarketMode.AUCTION and not self.book.crossed():
            self._trigger_stops(events, seq, sc.ts)
        if key is not None:
            assert type(cmd) is NewOrder
            self.client_orders[key] = ClientOrder(cmd, list(events))
            if len(self.client_orders) > CLIENT_ID_WINDOW:
                self.client_orders.popitem(last=False)
        return expired + events if expired else events

    def _expire(self, seq: int, ts: int) -> list[Event]:
        """Remove what is due, earliest date first. A halted market keeps everything."""
        events: list[Event] = []
        if self.mode is MarketMode.HALTED:
            return events
        expiries = self._expiries
        while expiries and expiries[0][0] <= ts:
            when, order_id = heapq.heappop(expiries)
            due = self.stops.orders.get(order_id) or self.book.orders.get(order_id)
            if due is not None and due.expire_at == when:
                events += self._cancel(
                    CancelOrder(order_id, due.account), seq, ts, CancelReason.EXPIRED
                )
        return events

    def _set_mode(self, cmd: SetMode, seq: int, ts: int) -> tuple[list[Event], list[Event]]:
        """Change mode; reopening expires what came due while halted, then uncrosses."""
        self.mode = cmd.mode
        due = self._expire(seq, ts)
        events: list[Event] = [ModeChanged(seq, ts, cmd.mode)]
        if cmd.mode is MarketMode.OPEN and self.book.crossed():
            self._uncross(events, seq, ts)
        return events, due

    def _uncross(self, events: list[Event], seq: int, ts: int) -> None:
        """Trade everything that crosses at one clearing price, in priority order.

        Self-trade prevention was applied as the orders arrived. The order with
        the higher id is reported as the taker.
        """
        book = self.book
        price = clearing_price(book, self.last_trade_price)
        while (bid := book.bids.best()) and (ask := book.asks.best()):
            if bid.price < price or ask.price > price:
                return
            buy, sell = bid.head, ask.head
            assert buy is not None
            assert sell is not None
            fill = min(buy.remaining, sell.remaining)
            for order, level in ((buy, bid), (sell, ask)):
                self._fill(order, level, fill)
            taker, maker = (buy, sell) if buy.order_id > sell.order_id else (sell, buy)
            events.append(
                Trade(
                    seq,
                    ts,
                    self.next_trade_id,
                    price,
                    fill,
                    taker.side,
                    taker.order_id,
                    taker.account,
                    maker.order_id,
                    maker.account,
                    maker.remaining,
                    taker.remaining,
                )
            )
            self.next_trade_id += 1
            self.last_trade_price = price

    def _fill(self, order: RestingOrder, level: PriceLevel, qty: int) -> None:
        """Take ``qty`` from a resting order: remove it, refill it or leave the rest."""
        order.remaining -= qty
        level.qty -= qty
        if not order.remaining:
            if order.hidden:
                self.book.replenish(order)
            else:
                self.book.remove(order)
        elif self.book.dirty is not None:
            self.book.dirty.setdefault(order.order_id, CHANGED)

    def _refused_by_mode(self, cmd: Command, seq: int, ts: int) -> OrderRejected | None:
        """The rejection for a command the current mode does not allow, else ``None``."""
        if isinstance(cmd, SetMode | ExpireOrders) or self.mode is MarketMode.AUCTION:
            return None
        if self.mode is MarketMode.HALTED:
            reason = RejectReason.MARKET_HALTED
        elif isinstance(cmd, CancelOrder | CancelAll):
            return None
        else:
            reason = RejectReason.CANCEL_ONLY
        order_id = 0 if isinstance(cmd, CancelAll) else cmd.order_id
        return OrderRejected(seq, ts, order_id, cmd.account, reason)

    def _park_stop(self, o: NewOrder, seq: int, ts: int) -> list[Event]:
        reason = self._validate(o, ts)
        if reason is None and o.post_only:  # a stop is a taker when it fires
            reason = RejectReason.INVALID_TIME_IN_FORCE
        if reason is not None:
            return [OrderRejected(seq, ts, o.order_id, o.account, reason)]
        if o.trail and self.last_trade_price:
            o = msgspec.structs.replace(o, stop_price=trail_level(o, self.last_trade_price))
        self.stops.add(o)
        self._expires(o.expire_at, o.order_id)
        return [
            OrderAccepted(
                seq,
                ts,
                o.order_id,
                o.account,
                o.side,
                o.order_type,
                o.tif,
                o.price,
                o.qty,
                o.stop_price,
                o.display_qty,
                o.expire_at,
                o.trail,
            )
        ]

    def _trigger_stops(self, events: list[Event], seq: int, ts: int) -> None:
        """Submit every stop the last trade price has reached, until none are left.

        Stops fire in arrival order. A fired stop can trade, move the last
        price and hit more stops, so this loops; each pass removes at least
        one stop, so it terminates.
        """
        seen = 0
        while True:
            if self.stops.trailing:
                for event in events[seen:]:
                    if type(event) is Trade:
                        self.stops.ratchet(event.price)
                seen = len(events)
            hit = self.stops.hit(self.last_trade_price)
            if not hit:
                return
            for o in hit:
                self.stops.remove(o)
                events.append(OrderTriggered(seq, ts, o.order_id, o.account))
                live = msgspec.structs.replace(
                    o,
                    stop_price=0,
                    trail=0,
                    # an IOC or FOK stop could only expire while parked
                    expire_at=o.expire_at if o.tif is TimeInForce.GTC else 0,
                )
                events.extend(self._new_order(live, seq, ts, announce=False))

    def _new_order(self, o: NewOrder, seq: int, ts: int, *, announce: bool = True) -> list[Event]:
        reason = self._validate(o, ts)
        if reason is None and self.mode is MarketMode.AUCTION:
            if o.order_type is OrderType.LIMIT and o.tif is TimeInForce.GTC and not o.post_only:
                events: list[Event] = [self._accepted(o, seq, ts)]
                self._collect(o, events, seq, ts)
                return events
            reason = RejectReason.NOT_ALLOWED_IN_AUCTION
        if reason is not None:
            return [OrderRejected(seq, ts, o.order_id, o.account, reason)]

        opposite = self.book.opposite(o.side)
        limit_key = _NO_LIMIT if o.order_type is OrderType.MARKET else opposite.key(o.price)
        if o.post_only:
            if opposite.keys and opposite.keys[0] <= limit_key:
                reason = RejectReason.POST_ONLY_WOULD_CROSS
        elif o.tif is TimeInForce.FOK and not self._can_fill(o, opposite, limit_key):
            reason = RejectReason.FOK_NOT_FILLABLE
        if reason is not None:
            return [OrderRejected(seq, ts, o.order_id, o.account, reason)]

        events = []
        if announce:
            events.append(self._accepted(o, seq, ts))
        remaining = self._match(o, opposite, limit_key, events, seq, ts)
        if remaining:
            if o.order_type is OrderType.LIMIT and o.tif is TimeInForce.GTC:
                self._rest(o, remaining)
            else:
                events.append(
                    OrderCancelled(seq, ts, o.order_id, o.account, remaining, CancelReason.UNFILLED)
                )
        return events

    def _accepted(self, o: NewOrder, seq: int, ts: int) -> OrderAccepted:
        return OrderAccepted(
            seq,
            ts,
            o.order_id,
            o.account,
            o.side,
            o.order_type,
            o.tif,
            o.price,
            o.qty,
            0,
            o.display_qty,
            o.expire_at,
        )

    def _rest(self, o: NewOrder, qty: int) -> None:
        if not (o.display_qty or o.expire_at):  # the hot path
            self.book.add(RestingOrder(o.order_id, o.account, o.side, o.price, qty))
            return
        visible = min(o.display_qty, qty) if o.display_qty else qty
        hidden, peak = qty - visible, o.display_qty
        order = RestingOrder(
            o.order_id, o.account, o.side, o.price, visible, hidden, peak, o.expire_at
        )
        self.book.add(order)
        self._expires(o.expire_at, o.order_id)

    def _collect(self, o: NewOrder, events: list[Event], seq: int, ts: int) -> None:
        """Rest ``o`` in an auction, applying self-trade prevention as matching would."""
        stp = o.stp
        buy = o.side is Side.BUY
        own = [
            m
            for m in self.book.orders_of(o.account)
            if m.side is not o.side and (m.price <= o.price if buy else m.price >= o.price)
        ]
        if own and stp is not SelfTradePrevention.NONE:
            if stp is not SelfTradePrevention.CANCEL_TAKER:
                for m in own:
                    events += self._cancel(
                        CancelOrder(m.order_id, m.account), seq, ts, CancelReason.SELF_TRADE
                    )
            if stp is not SelfTradePrevention.CANCEL_MAKER:
                events.append(
                    OrderCancelled(seq, ts, o.order_id, o.account, o.qty, CancelReason.SELF_TRADE)
                )
                return
        self._rest(o, o.qty)

    def _validate(self, o: NewOrder, ts: int) -> RejectReason | None:
        if not 0 < o.qty <= MAX_INT64:
            return RejectReason.INVALID_QUANTITY
        if o.order_type is OrderType.MARKET:
            if o.price != 0:
                return RejectReason.INVALID_PRICE
            if o.tif is TimeInForce.GTC:  # nothing to rest at: market means IOC or FOK
                return RejectReason.INVALID_TIME_IN_FORCE
        elif not 0 < o.price <= MAX_INT64:
            return RejectReason.INVALID_PRICE
        if not 0 <= o.stop_price <= MAX_INT64:
            return RejectReason.INVALID_PRICE
        if o.post_only and o.tif is not TimeInForce.GTC:  # a maker-only order must rest
            return RejectReason.INVALID_TIME_IN_FORCE
        if not 0 <= o.trail <= MAX_INT64:
            return RejectReason.INVALID_PRICE
        if o.display_qty:
            if o.order_type is not OrderType.LIMIT or o.tif is not TimeInForce.GTC:
                return RejectReason.INVALID_TIME_IN_FORCE
            if not 0 < o.display_qty <= o.qty <= o.display_qty * MAX_ICEBERG_SLICES:
                return RejectReason.INVALID_QUANTITY
        if o.expire_at:
            # a stop may expire while parked; anything else must be able to rest
            if o.tif is not TimeInForce.GTC and not (o.stop_price or o.trail):
                return RejectReason.INVALID_TIME_IN_FORCE
            if not ts < o.expire_at <= MAX_INT64:
                return RejectReason.INVALID_EXPIRY
        if o.order_id in self.book.orders or o.order_id in self.stops.orders:
            return RejectReason.DUPLICATE_ORDER_ID
        return None

    def _can_fill(self, o: NewOrder, opposite: BookSide, limit_key: int) -> bool:
        """Whether ``o`` would fill completely right now. Reads, never mutates.

        FOK must be all-or-nothing, so it is decided before the first fill
        rather than by unwinding trades afterwards. The walk mirrors what
        ``_match`` would do with the same order's self-trade policy: an own
        order either stops matching or is skipped (it would be cancelled).
        """
        needed = o.qty
        stp, account = o.stp, o.account
        levels = opposite.levels
        for key in opposite.keys:
            if key > limit_key:
                return False
            level = levels[key]
            if stp is SelfTradePrevention.NONE:
                needed -= level.qty + level.hidden
            else:
                reserve = 0  # refills join the back of the queue, behind everything here
                for maker in level:
                    if maker.account != account:
                        needed -= maker.remaining
                        reserve += maker.hidden
                    elif stp is not SelfTradePrevention.CANCEL_MAKER:
                        return needed <= 0
                    if needed <= 0:
                        return True
                needed -= reserve
            if needed <= 0:
                return True
        return False

    def _match(
        self,
        o: NewOrder,
        opposite: BookSide,
        limit_key: int,
        events: list[Event],
        seq: int,
        ts: int,
    ) -> int:
        """Cross ``o`` against the opposite side; return what is left to handle.

        Always takes the head of the best level: price priority from the
        sorted keys, time priority from the FIFO queue. Fills print at the
        maker's price, so an aggressive limit gets price improvement.

        When self-trade prevention cancels the taker, the cancel event is
        emitted here and 0 is returned: there is nothing left to rest.
        """
        book = self.book
        keys, levels = opposite.keys, opposite.levels
        account, stp = o.account, o.stp
        remaining = o.qty
        while remaining and keys:
            key = keys[0]
            if key > limit_key:
                break
            level = levels[key]
            maker = level.head
            assert maker is not None  # empty levels are removed eagerly
            if maker.account == account and stp is not SelfTradePrevention.NONE:
                if stp is not SelfTradePrevention.CANCEL_TAKER:
                    book.remove(maker)
                    events.append(
                        OrderCancelled(
                            seq,
                            ts,
                            maker.order_id,
                            maker.account,
                            maker.remaining + maker.hidden,
                            CancelReason.SELF_TRADE,
                        )
                    )
                    if stp is SelfTradePrevention.CANCEL_MAKER:
                        continue
                events.append(
                    OrderCancelled(seq, ts, o.order_id, account, remaining, CancelReason.SELF_TRADE)
                )
                return 0

            fill = remaining if remaining < maker.remaining else maker.remaining
            remaining -= fill
            maker.remaining -= fill
            level.qty -= fill
            price = level.price
            if not maker.remaining:  # before the event: a refill keeps maker_remaining above 0
                if maker.hidden:
                    book.replenish(maker)
                else:
                    book.remove(maker)
            elif book.dirty is not None:
                book.dirty.setdefault(maker.order_id, CHANGED)
            trade_id = self.next_trade_id
            self.next_trade_id = trade_id + 1
            self.last_trade_price = price
            events.append(
                Trade(
                    seq,
                    ts,
                    trade_id,
                    price,
                    fill,
                    o.side,
                    o.order_id,
                    account,
                    maker.order_id,
                    maker.account,
                    maker.remaining,
                    remaining,
                )
            )
        return remaining

    def _cancel(
        self, c: CancelOrder, seq: int, ts: int, why: CancelReason = CancelReason.USER
    ) -> list[Event]:
        parked = self.stops.orders.get(c.order_id)
        if parked is not None:
            if parked.account != c.account:
                return [OrderRejected(seq, ts, c.order_id, c.account, RejectReason.NOT_ORDER_OWNER)]
            self.stops.remove(parked)
            return [OrderCancelled(seq, ts, parked.order_id, parked.account, parked.qty, why)]
        order = self.book.orders.get(c.order_id)
        if order is None:
            return [OrderRejected(seq, ts, c.order_id, c.account, RejectReason.UNKNOWN_ORDER)]
        if order.account != c.account:
            return [OrderRejected(seq, ts, c.order_id, c.account, RejectReason.NOT_ORDER_OWNER)]
        self.book.remove(order)
        remaining = order.remaining + order.hidden
        return [OrderCancelled(seq, ts, order.order_id, order.account, remaining, why)]

    def _cancel_all(self, c: CancelAll, seq: int, ts: int) -> list[Event]:
        # Priority order, not dict order: a restored engine must emit the same event list.
        ids = [o.order_id for o in self.book.orders_of(c.account)]
        ids += [o.order_id for o in self.stops.of(c.account)]
        events: list[Event] = []
        for order_id in ids:
            events += self._cancel(CancelOrder(order_id, c.account), seq, ts)
        return events

    def _replace(self, r: ReplaceOrder, seq: int, ts: int) -> list[Event]:
        order = self.book.orders.get(r.order_id)
        reason = None
        if order is None:
            reason = RejectReason.UNKNOWN_ORDER
        elif order.account != r.account:
            reason = RejectReason.NOT_ORDER_OWNER
        elif not 0 < r.qty <= MAX_INT64 or (order.peak and r.qty > order.peak * MAX_ICEBERG_SLICES):
            reason = RejectReason.INVALID_QUANTITY
        elif not 0 < r.price <= MAX_INT64:
            reason = RejectReason.INVALID_PRICE
        if reason is not None or order is None:
            return [
                OrderRejected(seq, ts, r.order_id, r.account, reason or RejectReason.UNKNOWN_ORDER)
            ]

        if r.price == order.price and r.qty <= order.remaining + order.hidden:
            self.book.reduce(order, r.qty)
            return [OrderReplaced(seq, ts, r.order_id, r.account, r.price, r.qty, True)]

        self.book.remove(order)
        events: list[Event] = [OrderReplaced(seq, ts, r.order_id, r.account, r.price, r.qty, False)]
        o = NewOrder(
            r.order_id,
            r.account,
            order.side,
            r.price,
            r.qty,
            display_qty=order.peak,
            expire_at=order.expire_at,
        )
        if self.mode is MarketMode.AUCTION:
            self._collect(o, events, seq, ts)
            return events
        opposite = self.book.opposite(o.side)
        remaining = self._match(o, opposite, opposite.key(o.price), events, seq, ts)
        if remaining:
            self._rest(o, remaining)
        return events
