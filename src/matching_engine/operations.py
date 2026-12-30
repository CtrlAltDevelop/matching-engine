"""Engine commands off the hot path: stop amends, reductions and operator controls.

Each function applies one command to an engine and returns its events, under
the same rules as :class:`~matching_engine.engine.MatchingEngine`: no clock, no
randomness, no I/O.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec

from matching_engine.book import RestingOrder
from matching_engine.domain import (
    MAX_INT64,
    AmendStop,
    BlockAccount,
    CancelAll,
    CancelAllAfter,
    CancelMarket,
    CancelOrder,
    Command,
    ExpireOrders,
    MarketMode,
    MarketRules,
    NewOrder,
    OrderType,
    ReduceOrder,
    ReplaceOrder,
    SetMode,
    SetRules,
    TimeInForce,
)
from matching_engine.events import (
    AccountBlocked,
    CancelReason,
    CancelTimerSet,
    Event,
    ModeChanged,
    OrderCancelled,
    OrderReduced,
    OrderRejected,
    RejectReason,
    RulesChanged,
    StopAmended,
    Trade,
)
from matching_engine.stops import trail_level

if TYPE_CHECKING:
    from matching_engine.engine import MatchingEngine

_BPS = 10_000
# Commands that change no order by themselves, or are an operator's: allowed in every mode.
_ANY_MODE = (SetMode, ExpireOrders, CancelAllAfter, CancelMarket, BlockAccount, SetRules)


def apply(engine: MatchingEngine, cmd: Command, seq: int, ts: int) -> list[Event]:
    if type(cmd) is ReduceOrder:
        return _reduce(engine, cmd, seq, ts)
    if type(cmd) is AmendStop:
        return _amend_stop(engine, cmd, seq, ts)
    if type(cmd) is CancelAllAfter:
        return _cancel_all_after(engine, cmd, seq, ts)
    if type(cmd) is CancelMarket:
        ids = [(e.order_id, e.account) for e in engine.book.entries()]
        ids += [(o.order_id, o.account) for o in engine.stops.values()]
        return [
            e
            for order_id, account in ids
            for e in engine._cancel(CancelOrder(order_id, account), seq, ts, CancelReason.OPERATOR)
        ]
    if type(cmd) is BlockAccount:
        return _block(engine, cmd, seq, ts)
    if type(cmd) is SetRules:
        return _set_rules(engine, cmd, seq, ts)
    assert type(cmd) is ExpireOrders
    return []


def _reduce(engine: MatchingEngine, cmd: ReduceOrder, seq: int, ts: int) -> list[Event]:
    order = engine.book.orders.get(cmd.order_id)
    reason = None
    if order is None:
        reason = RejectReason.UNKNOWN_ORDER
    elif order.account != cmd.account:
        reason = RejectReason.NOT_ORDER_OWNER
    elif cmd.qty <= 0:
        reason = RejectReason.INVALID_QUANTITY
    if order is None or reason is not None:
        reason = reason or RejectReason.UNKNOWN_ORDER
        return [OrderRejected(seq, ts, cmd.order_id, cmd.account, reason)]
    left = order.remaining + order.hidden - cmd.qty
    if left <= 0:
        return engine._cancel(CancelOrder(cmd.order_id, cmd.account), seq, ts)
    engine.book.reduce(order, left)
    return [
        OrderReduced(seq, ts, cmd.order_id, cmd.account, cmd.qty, left, CancelReason.USER),
    ]


def _amend_stop(engine: MatchingEngine, cmd: AmendStop, seq: int, ts: int) -> list[Event]:
    def reject(reason: RejectReason) -> list[Event]:
        return [OrderRejected(seq, ts, cmd.order_id, cmd.account, reason)]

    stop = engine.stops.get(cmd.order_id)
    if stop is None:
        return reject(RejectReason.UNKNOWN_ORDER)
    if stop.account != cmd.account:
        return reject(RejectReason.NOT_ORDER_OWNER)
    if cmd.stop_price if stop.trail else cmd.trail:  # see AmendStop: one or the other
        return reject(RejectReason.INVALID_OPTIONS)
    amended = msgspec.structs.replace(
        stop,
        stop_price=cmd.stop_price or stop.stop_price,
        price=cmd.price or stop.price,
        qty=cmd.qty or stop.qty,
        trail=cmd.trail or stop.trail,
    )
    last = engine.last_trade_price
    if cmd.trail and last:
        fresh = msgspec.structs.replace(amended, stop_price=0)
        amended = msgspec.structs.replace(fresh, stop_price=trail_level(fresh, last))
    reason = engine._validate(amended, ts)
    # a duplicate of itself, and that is the last thing checked
    if reason is not None and reason is not RejectReason.DUPLICATE_ORDER_ID:
        return reject(reason)
    engine.stops.amend(amended)
    a = amended
    return [
        StopAmended(seq, ts, a.order_id, a.account, a.stop_price, a.price, a.qty, a.trail),
    ]


def _cancel_all_after(
    engine: MatchingEngine, cmd: CancelAllAfter, seq: int, ts: int
) -> list[Event]:
    if cmd.deadline and not ts < cmd.deadline <= MAX_INT64:
        return [OrderRejected(seq, ts, 0, cmd.account, RejectReason.INVALID_EXPIRY)]
    controls = engine._use_controls()
    if cmd.deadline:
        controls.timers[cmd.account] = cmd.deadline
    else:
        controls.timers.pop(cmd.account, None)
    controls.refresh()
    return [CancelTimerSet(seq, ts, cmd.account, cmd.deadline)]


def _block(engine: MatchingEngine, cmd: BlockAccount, seq: int, ts: int) -> list[Event]:
    controls = engine._use_controls()
    events: list[Event] = [AccountBlocked(seq, ts, cmd.account, cmd.blocked)]
    if not cmd.blocked:
        controls.blocked.pop(cmd.account, None)
        return events
    controls.blocked[cmd.account] = None
    return events + engine._cancel_all(CancelAll(cmd.account), seq, ts, CancelReason.OPERATOR)


def _set_rules(engine: MatchingEngine, cmd: SetRules, seq: int, ts: int) -> list[Event]:
    if not valid_rules(cmd.rules):
        return [OrderRejected(seq, ts, 0, 0, RejectReason.INVALID_RULES)]
    controls = engine._use_controls()
    controls.rules = cmd.rules
    controls.window_price = controls.window_start = 0
    return [RulesChanged(seq, ts, cmd.rules)]


def valid_rules(r: MarketRules) -> bool:
    numbers = (
        r.max_open_orders,
        r.min_price,
        r.max_price,
        r.breaker_bps,
        r.breaker_window,
        r.breaker_pause,
    )
    return (
        all(0 <= n <= MAX_INT64 for n in numbers)
        and (not r.max_price or r.min_price <= r.max_price)
        and (not r.breaker_bps or r.breaker_window > 0)
        and r.breaker_mode is not MarketMode.OPEN
    )


def check_options(engine: MatchingEngine, o: NewOrder) -> RejectReason | None:
    """Whether an order's options fit together and with the order."""
    options = o.options
    assert options is not None
    parked = o.stop_price or o.trail
    if options.min_qty:
        if not 0 < options.min_qty <= o.qty:
            return RejectReason.INVALID_QUANTITY
        if o.post_only or o.tif is TimeInForce.FOK:
            return RejectReason.INVALID_OPTIONS
    if options.slide and not o.post_only:
        return RejectReason.INVALID_OPTIONS
    if options.max_slippage and (
        not 0 < options.max_slippage <= MAX_INT64 or o.order_type is not OrderType.MARKET
    ):
        return RejectReason.INVALID_OPTIONS
    if options.if_touched and (not o.stop_price or o.trail):
        return RejectReason.INVALID_OPTIONS
    if options.oco:
        if not 0 < options.oco <= MAX_INT64:
            return RejectReason.INVALID_OPTIONS
        controls = engine.controls
        group = controls.groups.get((o.account, options.oco), {}) if controls else {}
        # Two on the book could both fill in one sweep, before either is cancelled.
        if not parked and any(i in engine.book.orders for i in group):
            return RejectReason.INVALID_OPTIONS
    return None


def gate(
    engine: MatchingEngine, cmd: Command, seq: int, ts: int
) -> tuple[list[Event], OrderRejected | None]:
    """On a market that is closed or has controls: what time did, then any refusal."""
    controls = engine.controls
    timed: list[Event] = []
    if controls is not None and 0 < controls.due <= ts:
        timed = _timed_events(engine, seq, ts)
    if engine.mode is not MarketMode.OPEN:
        closed = refused_by_mode(engine, cmd, seq, ts)
        if closed is not None:
            return timed, closed
    if engine._expiries and engine._expiries[0][0] <= ts:
        expired = engine._expire(seq, ts)
        if controls is not None:
            settle(engine, expired, 0, seq, ts)  # an expired order leaves its group
        timed += expired
    if controls is None:
        return timed, None
    why = refused(engine, cmd)
    if why is None:
        return timed, None
    assert isinstance(cmd, NewOrder | ReplaceOrder | AmendStop)
    return timed, OrderRejected(seq, ts, cmd.order_id, cmd.account, why)


def _timed_events(engine: MatchingEngine, seq: int, ts: int) -> list[Event]:
    """What the clock alone brings about by ``ts``: timers, and a timed mode's end."""
    controls = engine.controls
    assert controls is not None
    if not 0 < controls.reopen_at <= ts:
        events = engine._expire(seq, ts)
        settle(engine, events, 0, seq, ts)
        return events
    events, due = engine._set_mode(SetMode(MarketMode.OPEN), seq, ts)
    events = due + events
    settle(engine, events, 0, seq, ts)
    if engine.stops.orders and engine._stops_fire():
        engine._trigger_stops(events, seq, ts)
    return events


def decrement(
    engine: MatchingEngine,
    o: NewOrder,
    maker: RestingOrder,
    remaining: int,
    events: list[Event],
    seq: int,
    ts: int,
) -> int:
    """Take the smaller open quantity off both orders; return what is left of ``o``."""
    why = CancelReason.SELF_TRADE
    total = maker.remaining + maker.hidden
    cut = min(total, remaining)
    if cut == total:
        events += engine._cancel(CancelOrder(maker.order_id, maker.account), seq, ts, why)
    else:
        engine.book.reduce(maker, total - cut)
        left = total - cut
        events.append(OrderReduced(seq, ts, maker.order_id, maker.account, cut, left, why))
    left = remaining - cut
    if left:
        events.append(OrderReduced(seq, ts, o.order_id, o.account, cut, left, why))
    else:
        events.append(OrderCancelled(seq, ts, o.order_id, o.account, cut, why))
    return left


def refused_by_mode(
    engine: MatchingEngine, cmd: Command, seq: int, ts: int
) -> OrderRejected | None:
    """The rejection for a command the current mode does not allow, else ``None``."""
    if isinstance(cmd, _ANY_MODE) or engine.mode is MarketMode.AUCTION:
        return None
    if engine.mode is MarketMode.HALTED:
        reason = RejectReason.MARKET_HALTED
    elif isinstance(cmd, CancelOrder | CancelAll | ReduceOrder):
        return None
    else:
        reason = RejectReason.CANCEL_ONLY
    order_id = 0 if isinstance(cmd, CancelAll) else cmd.order_id
    return OrderRejected(seq, ts, order_id, cmd.account, reason)


def refused(engine: MatchingEngine, cmd: Command) -> RejectReason | None:
    """Why the market's controls turn a command away, if they do."""
    if not isinstance(cmd, NewOrder | ReplaceOrder | AmendStop):
        return None
    controls = engine.controls
    assert controls is not None
    if cmd.account in controls.blocked:
        return RejectReason.ACCOUNT_BLOCKED
    limit = controls.rules.max_open_orders
    if limit and isinstance(cmd, NewOrder):
        can_stay = cmd.tif is TimeInForce.GTC or cmd.stop_price or cmd.trail
        if can_stay and engine._open_orders(cmd.account) >= limit:
            return RejectReason.TOO_MANY_OPEN_ORDERS
    return None


def settle(engine: MatchingEngine, events: list[Event], start: int, seq: int, ts: int) -> None:
    """React to ``events[start:]``: cancel linked orders, then trip the breaker if due.

    What it causes is appended to ``events``.
    """
    controls = engine.controls
    assert controls is not None
    i = start
    while controls.groups and i < len(events):  # grows as linked orders are cancelled
        e = events[i]
        i += 1
        if type(e) is Trade:
            for order_id in (e.maker_order_id, e.taker_order_id):
                events += release(engine, order_id, seq, ts)
        elif type(e) is OrderCancelled:
            controls.unlink(e.order_id)
    if controls.rules.breaker_bps and engine.mode is MarketMode.OPEN:
        _check_breaker(engine, events, start, seq, ts)


def release(engine: MatchingEngine, order_id: int, seq: int, ts: int) -> list[Event]:
    """``order_id`` traded or triggered: cancel the other orders of its group."""
    assert engine.controls is not None
    return [
        e
        for linked in engine.controls.dissolve(order_id)
        if (account := engine._account_of(linked)) is not None
        for e in engine._cancel(CancelOrder(linked, account), seq, ts, CancelReason.LINKED)
    ]


def _check_breaker(
    engine: MatchingEngine, events: list[Event], start: int, seq: int, ts: int
) -> None:
    prices = [e.price for e in events[start:] if type(e) is Trade]
    if not prices:
        return
    controls = engine.controls
    assert controls is not None
    rules = controls.rules
    if not controls.window_price or ts - controls.window_start >= rules.breaker_window:
        controls.window_price, controls.window_start = prices[0], ts
    first = controls.window_price
    if abs(prices[-1] - first) * _BPS <= rules.breaker_bps * first:
        return
    engine.mode = rules.breaker_mode
    controls.hold_stops = rules.breaker_mode is not MarketMode.AUCTION
    controls.reopen_at = ts + rules.breaker_pause if rules.breaker_pause else 0
    controls.window_price = controls.window_start = 0
    controls.refresh()
    events.append(ModeChanged(seq, ts, engine.mode))
