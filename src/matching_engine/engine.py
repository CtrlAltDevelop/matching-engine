"""The matching engine for one market.

Single-threaded and deterministic by construction: no clock, no randomness,
no I/O. Its only input is a :class:`SequencedCommand` and its only output is
the list of events that command caused, so the same log replayed into a fresh
engine produces the same events and the same book, every time.
"""

from __future__ import annotations

import heapq
from collections import OrderedDict

import msgspec

from matching_engine import auction, operations
from matching_engine.book import (
    CHANGED,
    BookSide,
    OrderBook,
    PriceLevel,
    RestingOrder,
)
from matching_engine.controls import Controls
from matching_engine.domain import (
    MAX_ICEBERG_SLICES,
    MAX_INT64,
    BlockAccount,
    CancelAll,
    CancelAllAfter,
    CancelMarket,
    CancelOrder,
    Command,
    ExpireOrders,
    MarketMode,
    NewOrder,
    OrderType,
    ReduceOrder,
    ReplaceOrder,
    SelfTradePrevention,
    SequencedCommand,
    SetMode,
    SetRules,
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
from matching_engine.state import ClientOrder, EngineState, hash_state
from matching_engine.stops import StopBook, trail_level

# A market order crosses every level: compare its "limit key" as +infinity.
_NO_LIMIT = MAX_INT64


_OPEN = MarketMode.OPEN  # bound once: an enum member lookup costs on the hot path
# Commands that change no order by themselves, or are an operator's: allowed in every mode.
_ANY_MODE = (SetMode, ExpireOrders, CancelAllAfter, CancelMarket, BlockAccount, SetRules)
_MIN_EXPIRY_CAP = 1_024
# How many client order ids a market remembers, oldest dropped first. Replay depends on it,
# so it is part of the log format, not a setting.
CLIENT_ID_WINDOW = 100_000


class SequenceError(ValueError):
    """A command arrived with a sequence number that is not the next one."""


class MatchingEngine:
    __slots__ = (
        "_expiries",
        "_expiry_cap",
        "book",
        "client_orders",
        "controls",
        "last_seq",
        "last_trade_price",
        "leading",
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
        self._expiry_cap = _MIN_EXPIRY_CAP  # past this size, gone orders are swept out
        self.controls: Controls | None = None  # None while no control is in use
        # How many events process() last returned that time caused, not the command: they
        # come first (orders that expired, a timed mode that ended).
        self.leading = 0

    def next_expiry(self) -> int:
        """When something is next due by itself, 0 if nothing is.

        That is the earliest good-till-date order, cancel timer or end of a timed
        mode. While halted, only the last counts: the rest waits.
        """
        controls = self.controls
        if self.mode is MarketMode.HALTED:
            return controls.reopen_at if controls is not None else 0
        expiries = self._expiries
        while expiries and not self._is_live(expiries[0]):
            heapq.heappop(expiries)
        due = expiries[0][0] if expiries else 0
        if controls is not None and controls.due:
            return min(due, controls.due) if due else controls.due
        return due

    def _expires(self, expire_at: int, order_id: int) -> None:
        if not expire_at:
            return
        heapq.heappush(self._expiries, (expire_at, order_id))
        if len(self._expiries) > self._expiry_cap:
            self._expiries = list(set(filter(self._is_live, self._expiries)))
            heapq.heapify(self._expiries)
            self._expiry_cap = max(_MIN_EXPIRY_CAP, 2 * len(self._expiries))

    def _is_live(self, entry: tuple[int, int]) -> bool:
        """Whether a heap entry still belongs to an open order with that date."""
        when, order_id = entry
        order = self.stops.orders.get(order_id) or self.book.orders.get(order_id)
        return order is not None and order.expire_at == when

    def _use_controls(self) -> Controls:
        if self.controls is None:
            self.controls = Controls()
        return self.controls

    def _account_of(self, order_id: int) -> int | None:
        order = self.stops.orders.get(order_id) or self.book.orders.get(order_id)
        return None if order is None else order.account

    def _open_orders(self, account: int) -> int:
        return self.book.count_of(account) + self.stops.count_of(account)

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
        if state.controls is not None:
            engine.controls = Controls(state.controls)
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
            None if self.controls is None else self.controls.export(),
        )

    def state_hash(self) -> str:
        """A fingerprint of the full engine state, queue order included.

        Two engines with the same hash hold the same orders at the same queue
        positions and will react identically to any future command, which is
        what the replay and recovery tests compare.
        """
        return hash_state(self.export_state())

    def process(self, sc: SequencedCommand) -> list[Event]:
        """Apply one command and return everything it caused, in order."""
        seq = sc.seq
        if seq <= self.last_seq:
            raise SequenceError(f"seq {seq} is not after {self.last_seq}")
        self.last_seq = seq
        self.leading = 0
        cmd = sc.command
        key = None
        if type(cmd) is NewOrder and cmd.client_order_id:
            key = (cmd.account, cmd.client_order_id)
            if key in self.client_orders:
                reason = RejectReason.DUPLICATE_CLIENT_ORDER_ID
                return [OrderRejected(seq, sc.ts, cmd.order_id, cmd.account, reason)]
        expired: list[Event] | None = None  # no list per command: it would feed the GC
        if self.mode is not _OPEN or self.controls is not None:
            expired, why = operations.gate(self, cmd, seq, sc.ts)
            self.leading = len(expired)
            if why is not None:
                return [*expired, why]
        elif self._expiries and self._expiries[0][0] <= sc.ts:
            expired = self._expire(seq, sc.ts)
            self.leading = len(expired)
        if type(cmd) is NewOrder:
            events = (
                self._park_stop(cmd, seq, sc.ts)
                if cmd.stop_price or cmd.trail
                else self._new_order(cmd, seq, sc.ts)
            )
            if cmd.options is not None and cmd.options.oco and type(events[0]) is OrderAccepted:
                self._use_controls().link(cmd.account, cmd.options.oco, cmd.order_id)
        elif type(cmd) is CancelOrder:
            events = self._cancel(cmd, seq, sc.ts)
        elif type(cmd) is ReplaceOrder:
            events = self._replace(cmd, seq, sc.ts)
        elif type(cmd) is CancelAll:
            events = self._cancel_all(cmd, seq, sc.ts)
        elif type(cmd) is SetMode:
            events, due = self._set_mode(cmd, seq, sc.ts)
            expired = (expired or []) + due
            self.leading = len(expired)
        else:
            events = operations.apply(self, cmd, seq, sc.ts)
        if self.controls is not None:
            operations.settle(self, events, 0, seq, sc.ts)
        if self.stops.orders and self._stops_fire():
            self._trigger_stops(events, seq, sc.ts)
        if key is not None:
            assert type(cmd) is NewOrder
            self.client_orders[key] = ClientOrder(cmd, list(events))
            if len(self.client_orders) > CLIENT_ID_WINDOW:
                self.client_orders.popitem(last=False)
        if self.controls is not None and not self.controls.in_use():
            self.controls = None
        return expired + events if expired else events

    def check(self, o: NewOrder, ts: int) -> RejectReason | None:
        """Why ``o`` would be rejected if it were the next command, or ``None``. Changes nothing."""
        if o.client_order_id and (o.account, o.client_order_id) in self.client_orders:
            return RejectReason.DUPLICATE_CLIENT_ORDER_ID
        refused = None if self.mode is _OPEN else self._refused_by_mode(o, 0, ts)
        if refused is not None:
            return refused.reason
        why = None if self.controls is None else operations.refused(self, o)
        if why is not None:
            return why
        parked = o.stop_price or o.trail
        events = (self._park_stop if parked else self._new_order)(o, 0, ts, dry=True)
        first = events[0] if events else None
        return first.reason if type(first) is OrderRejected else None

    def _stops_fire(self) -> bool:
        """Never while an auction collects or its book is still crossed, nor on a closed market.

        A mode set without ``hold_stops`` keeps the behaviour logs from before 0.5 replay with.
        """
        if self.mode is not _OPEN and (
            self.mode is MarketMode.AUCTION
            or (self.controls is not None and self.controls.hold_stops)
        ):
            return False
        return not self.book.crossed()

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
        controls = self.controls
        if controls is not None and 0 < controls.due <= ts:
            for account in [a for a, deadline in controls.timers.items() if deadline <= ts]:
                del controls.timers[account]
                events += self._cancel_all(CancelAll(account), seq, ts, CancelReason.TIMER)
            controls.refresh()
        return events

    def _set_mode(self, cmd: SetMode, seq: int, ts: int) -> tuple[list[Event], list[Event]]:
        """Change mode; reopening expires what came due while halted, then uncrosses."""
        closed = cmd.mode is not MarketMode.OPEN
        if cmd.until and not (closed and ts < cmd.until <= MAX_INT64):
            return [OrderRejected(seq, ts, 0, 0, RejectReason.INVALID_EXPIRY)], []
        self.mode = cmd.mode
        if self.controls is not None or cmd.until or cmd.hold_stops:
            controls = self._use_controls()
            controls.reopen_at = cmd.until
            controls.hold_stops = cmd.hold_stops and closed
            controls.window_price = controls.window_start = 0
            controls.refresh()
        due = self._expire(seq, ts)
        if self.controls is not None:
            operations.settle(self, due, 0, seq, ts)
        events: list[Event] = [ModeChanged(seq, ts, cmd.mode)]
        if cmd.mode is MarketMode.OPEN and self.book.crossed():
            auction.uncross(self, events, seq, ts)
        return events, due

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
        if isinstance(cmd, _ANY_MODE) or self.mode is MarketMode.AUCTION:
            return None
        if self.mode is MarketMode.HALTED:
            reason = RejectReason.MARKET_HALTED
        elif isinstance(cmd, CancelOrder | CancelAll | ReduceOrder):
            return None
        else:
            reason = RejectReason.CANCEL_ONLY
        order_id = 0 if isinstance(cmd, CancelAll) else cmd.order_id
        return OrderRejected(seq, ts, order_id, cmd.account, reason)

    def _park_stop(self, o: NewOrder, seq: int, ts: int, *, dry: bool = False) -> list[Event]:
        reason = self._validate(o, ts)
        if reason is None and o.post_only:  # a stop is a taker when it fires
            reason = RejectReason.INVALID_TIME_IN_FORCE
        if reason is not None:
            return [OrderRejected(seq, ts, o.order_id, o.account, reason)]
        if dry:
            return []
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
                o.options,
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
                if o.order_id not in self.stops.orders:
                    continue  # its group's other order fired first
                self.stops.remove(o)
                events.append(OrderTriggered(seq, ts, o.order_id, o.account))
                if self.controls is not None:  # cancel linked orders before this one matches
                    events += operations.release(self, o.order_id, seq, ts)
                live = msgspec.structs.replace(
                    o,
                    stop_price=0,
                    trail=0,
                    # an IOC or FOK stop could only expire while parked
                    expire_at=o.expire_at if o.tif is TimeInForce.GTC else 0,
                    options=o.options
                    and msgspec.structs.replace(o.options, oco=0, if_touched=False),
                )
                mark = len(events)
                events.extend(self._new_order(live, seq, ts, announce=False))
                if self.controls is not None:
                    operations.settle(self, events, mark, seq, ts)
                    if not self._stops_fire():
                        return  # the breaker closed the market: the rest stay parked

    def _new_order(
        self, o: NewOrder, seq: int, ts: int, *, announce: bool = True, dry: bool = False
    ) -> list[Event]:
        """Match and rest ``o``. A ``dry`` run stops after the checks and returns no events."""
        reason = self._validate(o, ts)
        if reason is None and self.mode is MarketMode.AUCTION:
            if (
                o.order_type is OrderType.LIMIT
                and o.tif is TimeInForce.GTC
                and not o.post_only
                and not (o.options is not None and o.options.min_qty)
            ):
                if dry:
                    return []
                events: list[Event] = [self._accepted(o, o.order_type, seq, ts)]
                auction.collect(self, o, events, seq, ts)
                return events
            reason = RejectReason.NOT_ALLOWED_IN_AUCTION
        if reason is not None:
            return [OrderRejected(seq, ts, o.order_id, o.account, reason)]

        order_type = o.order_type
        opposite = self.book.opposite(o.side)
        if order_type is OrderType.LIMIT:
            limit_key = opposite.key(o.price)
        else:
            o, limit_key, reason = self._market_limit(o, opposite)
        if reason is None and (o.post_only or o.tif is TimeInForce.FOK or o.options is not None):
            o, reason = self._admit(o, opposite, limit_key)
            if o.post_only:  # it may have slid
                limit_key = opposite.key(o.price)
        if reason is not None:
            return [OrderRejected(seq, ts, o.order_id, o.account, reason)]
        if dry:
            return []

        events = []
        if announce:
            events.append(self._accepted(o, order_type, seq, ts))
        remaining = self._match(o, opposite, limit_key, events, seq, ts)
        if remaining:
            if o.order_type is OrderType.LIMIT and o.tif is TimeInForce.GTC:
                self._rest(o, remaining)
            else:
                events.append(
                    OrderCancelled(seq, ts, o.order_id, o.account, remaining, CancelReason.UNFILLED)
                )
        return events

    def _market_limit(
        self, o: NewOrder, opposite: BookSide
    ) -> tuple[NewOrder, int, RejectReason | None]:
        """How far a market order may reach, and the limit order a market-to-limit becomes."""
        best = opposite.best()
        controls = self.controls
        if o.order_type is OrderType.MARKET_TO_LIMIT:
            if best is None:
                return o, 0, RejectReason.NO_LIQUIDITY
            if controls is not None and not controls.allows(best.price):
                return o, 0, RejectReason.PRICE_OUTSIDE_LIMITS
            o = msgspec.structs.replace(o, order_type=OrderType.LIMIT, price=best.price)
            return o, opposite.key(best.price), None
        limit_key = _NO_LIMIT
        if o.options is not None and o.options.max_slippage and best is not None:
            limit_key = opposite.key(best.price) + o.options.max_slippage
        if controls is not None:
            rules = controls.rules
            bound = rules.max_price if o.side is Side.BUY else rules.min_price
            if bound:
                limit_key = min(limit_key, opposite.key(bound))
        return o, limit_key, None

    def _admit(
        self, o: NewOrder, opposite: BookSide, limit_key: int
    ) -> tuple[NewOrder, RejectReason | None]:
        """Conditions on what the order would do right now. A sliding order comes back repriced."""
        options = o.options
        if o.post_only:
            if opposite.best_key > limit_key:
                return o, None
            if options is None or not options.slide:
                return o, RejectReason.POST_ONLY_WOULD_CROSS
            # keys grow away from the best price, so one tick less is one tick behind it
            price = (opposite.best_key - 1) * opposite.sign
            if not 0 < price <= MAX_INT64 or (
                self.controls is not None and not self.controls.allows(price)
            ):
                return o, RejectReason.POST_ONLY_WOULD_CROSS
            return msgspec.structs.replace(o, price=price), None
        if o.tif is TimeInForce.FOK and not self._can_fill(o, o.qty, opposite, limit_key):
            return o, RejectReason.FOK_NOT_FILLABLE
        if (
            options is not None
            and options.min_qty
            and not self._can_fill(o, options.min_qty, opposite, limit_key)
        ):
            return o, RejectReason.MIN_QUANTITY_NOT_FILLABLE
        return o, None

    def _accepted(self, o: NewOrder, order_type: OrderType, seq: int, ts: int) -> OrderAccepted:
        return OrderAccepted(
            seq,
            ts,
            o.order_id,
            o.account,
            o.side,
            order_type,
            o.tif,
            o.price,
            o.qty,
            0,
            o.display_qty,
            o.expire_at,
            o.trail,
            o.options,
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

    def _validate(self, o: NewOrder, ts: int) -> RejectReason | None:
        if not 0 < o.qty <= MAX_INT64:
            return RejectReason.INVALID_QUANTITY
        if o.order_type is OrderType.LIMIT:
            if not 0 < o.price <= MAX_INT64:
                return RejectReason.INVALID_PRICE
            if self.controls is not None and not self.controls.allows(o.price):
                return RejectReason.PRICE_OUTSIDE_LIMITS
        elif o.price != 0:
            return RejectReason.INVALID_PRICE
        elif (o.tif is TimeInForce.GTC) is (o.order_type is OrderType.MARKET):
            # market has nothing to rest at, so IOC or FOK; market-to-limit always rests
            return RejectReason.INVALID_TIME_IN_FORCE
        elif o.order_type is OrderType.MARKET_TO_LIMIT and (o.post_only or o.stop_price or o.trail):
            return RejectReason.INVALID_OPTIONS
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
        if o.options is not None:
            reason = operations.check_options(self, o)
            if reason is not None:
                return reason
        if o.order_id in self.book.orders or o.order_id in self.stops.orders:
            return RejectReason.DUPLICATE_ORDER_ID
        return None

    def _can_fill(self, o: NewOrder, needed: int, opposite: BookSide, limit_key: int) -> bool:
        """Whether ``needed`` lots of ``o`` would fill right now. Reads, never mutates.

        FOK must be all-or-nothing, so it is decided before the first fill
        rather than by unwinding trades afterwards. The walk mirrors what
        ``_match`` would do with the same order's self-trade policy: an own
        order either stops matching or is skipped (it would be cancelled).
        """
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
        levels = opposite.levels
        account, stp = o.account, o.stp
        remaining = o.qty
        while remaining:
            key = opposite.best_key
            if key > limit_key:  # an empty side's is beyond any limit
                break
            level = levels[key]
            maker = level.head
            assert maker is not None  # empty levels are removed eagerly
            if maker.account == account and stp is not SelfTradePrevention.NONE:
                if stp is SelfTradePrevention.DECREMENT:
                    remaining = operations.decrement(self, o, maker, remaining, events, seq, ts)
                    continue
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

    def _cancel_all(
        self, c: CancelAll, seq: int, ts: int, why: CancelReason = CancelReason.USER
    ) -> list[Event]:
        # Priority order, not dict order: a restored engine must emit the same event list.
        ids = [
            o.order_id
            for o in self.book.orders_of(c.account)
            if (c.side is None or o.side is c.side)
            and o.price >= c.min_price
            and (not c.max_price or o.price <= c.max_price)
        ]
        if not (c.min_price or c.max_price):
            stops = self.stops.of(c.account)
            ids += [o.order_id for o in stops if c.side is None or o.side is c.side]
        events: list[Event] = []
        for order_id in ids:
            events += self._cancel(CancelOrder(order_id, c.account), seq, ts, why)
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
        elif (
            r.price != order.price
            and self.controls is not None
            and not self.controls.allows(r.price)
        ):
            reason = RejectReason.PRICE_OUTSIDE_LIMITS
        elif r.post_only:
            opposite = self.book.opposite(order.side)
            if self.mode is MarketMode.AUCTION:
                reason = RejectReason.NOT_ALLOWED_IN_AUCTION
            elif opposite.best_key <= opposite.key(r.price):
                reason = RejectReason.POST_ONLY_WOULD_CROSS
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
            auction.collect(self, o, events, seq, ts)
            return events
        opposite = self.book.opposite(o.side)
        remaining = self._match(o, opposite, opposite.key(o.price), events, seq, ts)
        if remaining:
            self._rest(o, remaining)
        return events
