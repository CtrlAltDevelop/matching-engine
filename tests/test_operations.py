"""Stop amends, reductions, timers and the controls an operator has over a market."""

from __future__ import annotations

import msgspec
import pytest
from helpers import Submit, cancel, limit, market, replace
from test_order_options import but, cancelled, fills, oco, reason

from matching_engine.domain import (
    AmendStop,
    BlockAccount,
    CancelAll,
    CancelAllAfter,
    CancelMarket,
    Command,
    ExpireOrders,
    MarketMode,
    MarketRules,
    ReduceOrder,
    ReplaceOrder,
    SequencedCommand,
    SetMode,
    SetRules,
    Side,
    TimeInForce,
)
from matching_engine.engine import MatchingEngine
from matching_engine.events import (
    AccountBlocked,
    CancelReason,
    CancelTimerSet,
    Event,
    ModeChanged,
    OrderReduced,
    OrderTriggered,
    RejectReason,
    StopAmended,
)

BUY, SELL = Side.BUY, Side.SELL


def at(engine: MatchingEngine, ts: int, command: Command) -> list[Event]:
    return engine.process(SequencedCommand(engine.last_seq + 1, ts, command))


def triggered(events: list[Event]) -> list[int]:
    return [e.order_id for e in events if isinstance(e, OrderTriggered)]


# -- stops ----------------------------------------------------------------------


def test_a_parked_stop_can_be_amended_and_fires_at_its_new_price(submit: Submit) -> None:
    submit(limit(1, BUY, 100, 9, account=2))
    submit(limit(2, BUY, 95, 9, account=2))
    submit(but(limit(3, SELL, 80, 5), stop_price=90))

    events = submit(AmendStop(3, 1, stop_price=95, price=85, qty=2))
    assert events == [StopAmended(4, 4000, 3, 1, 95, 85, 2, 0)]
    assert not triggered(submit(market(5, SELL, 1, account=3)))
    submit(cancel(1, account=2))
    fired = submit(market(7, SELL, 1, account=3))

    assert triggered(fired) == [3]
    assert fills(fired) == [(95, 1), (95, 2)]


def test_an_amend_that_reaches_the_market_fires_at_once(submit: Submit) -> None:
    submit(limit(1, BUY, 100, 9, account=2))
    submit(market(2, SELL, 1, account=3))
    submit(but(market(3, SELL, 5), stop_price=90))

    assert triggered(submit(AmendStop(3, 1, stop_price=100))) == [3]


def test_a_new_trail_is_measured_from_the_last_trade(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, BUY, 100, 9, account=2))
    submit(market(2, SELL, 1, account=3))
    submit(but(market(3, SELL, 5), trail=10))
    assert engine.stops.orders[3].stop_price == 90
    submit(AmendStop(3, 1, trail=20))

    assert engine.stops.orders[3].stop_price == 80


@pytest.mark.parametrize(
    ("command", "why"),
    [
        (AmendStop(9, 1, qty=1), RejectReason.UNKNOWN_ORDER),
        (AmendStop(1, 2, qty=1), RejectReason.NOT_ORDER_OWNER),
        (AmendStop(1, 1, trail=1), RejectReason.INVALID_OPTIONS),
        (AmendStop(1, 1, qty=-1), RejectReason.INVALID_QUANTITY),
        (AmendStop(1, 1, stop_price=-1), RejectReason.INVALID_PRICE),
    ],
)
def test_a_bad_stop_amend_changes_nothing(
    engine: MatchingEngine, submit: Submit, command: AmendStop, why: RejectReason
) -> None:
    submit(but(limit(1, SELL, 80, 5), stop_price=90))
    parked = engine.stops.orders[1]

    assert reason(submit(command)) is why
    assert engine.stops.orders[1] == parked


# -- amending and reducing ------------------------------------------------------


def test_a_post_only_amend_that_would_cross_leaves_the_order_alone(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, SELL, 100, 5, account=2))
    submit(limit(2, BUY, 90, 5))

    crossing = ReplaceOrder(2, 1, 100, 5, post_only=True)
    assert reason(submit(crossing)) is RejectReason.POST_ONLY_WOULD_CROSS
    assert engine.book.orders[2].price == 90
    assert reason(submit(ReplaceOrder(2, 1, 99, 5, post_only=True))) is None
    assert engine.book.orders[2].price == 99


def test_reducing_keeps_priority_and_cannot_go_below_nothing(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, BUY, 100, 10))
    submit(limit(2, BUY, 100, 10, account=2))

    assert submit(ReduceOrder(1, 1, 4)) == [
        OrderReduced(3, 3000, 1, 1, 4, 6, CancelReason.USER),
    ]
    assert [e.order_id for e in engine.book.entries()] == [1, 2]
    assert cancelled(submit(ReduceOrder(1, 1, 6))) == [(1, CancelReason.USER)]
    assert reason(submit(ReduceOrder(1, 1, 1))) is RejectReason.UNKNOWN_ORDER
    assert reason(submit(ReduceOrder(2, 1, 1))) is RejectReason.NOT_ORDER_OWNER
    assert reason(submit(ReduceOrder(2, 2, 0))) is RejectReason.INVALID_QUANTITY


def test_reducing_an_iceberg_takes_from_its_reserve_first(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(but(limit(1, BUY, 100, 10), display_qty=3))
    submit(ReduceOrder(1, 1, 5))

    order = engine.book.orders[1]
    assert (order.remaining, order.hidden) == (3, 2)


# -- mass cancels ---------------------------------------------------------------


def test_a_mass_cancel_can_be_narrowed(engine: MatchingEngine, submit: Submit) -> None:
    for i, (side, price) in enumerate([(BUY, 90), (BUY, 95), (SELL, 105), (SELL, 110)], start=1):
        submit(limit(i, side, price, 1))
    submit(but(market(5, SELL, 1), stop_price=50))
    submit(limit(6, BUY, 95, 1, account=2))

    assert cancelled(submit(CancelAll(1, min_price=95, max_price=105))) == [
        (2, CancelReason.USER),
        (3, CancelReason.USER),
    ]
    assert cancelled(submit(CancelAll(1, SELL))) == [
        (4, CancelReason.USER),
        (5, CancelReason.USER),
    ]
    assert sorted(engine.book.orders) == [1, 6]


def test_an_operator_can_empty_a_halted_market(engine: MatchingEngine, submit: Submit) -> None:
    submit(limit(1, BUY, 90, 1))
    submit(limit(2, SELL, 110, 1, account=2))
    submit(but(market(3, SELL, 1), stop_price=50))
    submit(SetMode(MarketMode.HALTED))

    events = submit(CancelMarket())

    assert cancelled(events) == [(i, CancelReason.OPERATOR) for i in (1, 2, 3)]
    assert not len(engine.book)
    assert not len(engine.stops)


# -- cancel-all-after -----------------------------------------------------------


def test_the_cancel_timer_fires_once_and_can_be_pushed_back(engine: MatchingEngine) -> None:
    at(engine, 10, limit(1, BUY, 90, 1))
    at(engine, 11, but(market(2, SELL, 1), stop_price=50))
    at(engine, 12, limit(3, BUY, 90, 1, account=2))
    assert at(engine, 20, CancelAllAfter(1, 100)) == [CancelTimerSet(4, 20, 1, 100)]
    at(engine, 90, CancelAllAfter(1, 200))
    assert engine.next_expiry() == 200
    assert not cancelled(at(engine, 199, ExpireOrders()))

    events = at(engine, 200, limit(8, BUY, 80, 1, account=2))

    assert cancelled(events) == [(1, CancelReason.TIMER), (2, CancelReason.TIMER)]
    assert engine.leading == 2, "the caller of order 8 did not cause those"
    assert engine.next_expiry() == 0
    assert sorted(engine.book.orders) == [3, 8]


def test_the_cancel_timer_can_be_turned_off_and_must_be_in_the_future(
    engine: MatchingEngine,
) -> None:
    at(engine, 10, limit(1, BUY, 90, 1))
    at(engine, 11, CancelAllAfter(1, 100))
    at(engine, 12, CancelAllAfter(1, 0))
    assert not cancelled(at(engine, 500, ExpireOrders()))
    assert reason(at(engine, 501, CancelAllAfter(1, 501))) is RejectReason.INVALID_EXPIRY


def test_a_timer_that_passes_during_a_halt_acts_when_the_market_reopens(
    engine: MatchingEngine,
) -> None:
    at(engine, 10, limit(1, BUY, 90, 1))
    at(engine, 11, CancelAllAfter(1, 100))
    at(engine, 12, SetMode(MarketMode.HALTED))
    assert not cancelled(at(engine, 150, ExpireOrders()))
    assert engine.next_expiry() == 0

    assert cancelled(at(engine, 160, SetMode(MarketMode.OPEN))) == [(1, CancelReason.TIMER)]


# -- modes ----------------------------------------------------------------------


@pytest.mark.parametrize("closed", [MarketMode.HALTED, MarketMode.CANCEL_ONLY])
def test_closing_an_auction_does_not_fire_the_stops_it_held(
    submit: Submit, closed: MarketMode
) -> None:
    submit(limit(1, BUY, 100, 5, account=2))
    submit(market(2, SELL, 1, account=3))
    submit(SetMode(MarketMode.AUCTION))
    submit(but(market(4, SELL, 2), stop_price=100))

    assert submit(SetMode(closed, hold_stops=True)) == [ModeChanged(5, 5000, closed)]
    assert not triggered(submit(cancel(99)))
    assert triggered(submit(SetMode(MarketMode.OPEN, hold_stops=True))) == [4]


def test_a_timed_mode_ends_by_itself(engine: MatchingEngine) -> None:
    at(engine, 10, limit(1, SELL, 100, 5))
    at(engine, 11, SetMode(MarketMode.AUCTION, until=100))
    at(engine, 12, limit(3, BUY, 101, 5, account=2))
    assert engine.next_expiry() == 100

    events = at(engine, 100, limit(4, BUY, 90, 1, account=2))

    assert events[0] == ModeChanged(4, 100, MarketMode.OPEN)
    assert fills(events[: engine.leading]) == [(100, 5)], "the auction cleared first"
    assert engine.mode is MarketMode.OPEN
    assert list(engine.book.orders) == [4]


def test_a_timed_halt_lets_the_command_that_ends_it_through(engine: MatchingEngine) -> None:
    at(engine, 10, SetMode(MarketMode.HALTED, until=100))
    assert reason(at(engine, 99, limit(2, BUY, 1, 1))) is RejectReason.MARKET_HALTED
    assert reason(at(engine, 100, limit(3, BUY, 1, 1))) is None


@pytest.mark.parametrize(
    "command",
    [SetMode(MarketMode.HALTED, until=5), SetMode(MarketMode.OPEN, until=500)],
)
def test_a_timed_mode_needs_a_closed_mode_and_a_future_time(
    engine: MatchingEngine, command: SetMode
) -> None:
    assert reason(at(engine, 10, command)) is RejectReason.INVALID_EXPIRY
    assert engine.mode is MarketMode.OPEN


# -- blocks and rules -----------------------------------------------------------


def test_a_blocked_account_loses_its_orders_and_cannot_place_more(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, BUY, 90, 1))
    submit(but(market(2, SELL, 1), stop_price=50))
    submit(limit(3, BUY, 90, 1, account=2))

    events = submit(BlockAccount(1, True))

    assert events[0] == AccountBlocked(4, 4000, 1, True)
    assert cancelled(events) == [(1, CancelReason.OPERATOR), (2, CancelReason.OPERATOR)]
    refused = but(limit(5, BUY, 90, 1), client_order_id="a")
    assert reason(submit(refused)) is RejectReason.ACCOUNT_BLOCKED
    assert reason(submit(limit(6, BUY, 90, 1, account=2))) is None
    submit(BlockAccount(1, False))
    assert reason(submit(but(refused, order_id=8))) is None, "the refusal kept its id unused"
    assert engine.controls is None


def test_the_open_order_cap_counts_stops_and_spares_orders_that_cannot_rest(
    submit: Submit,
) -> None:
    submit(SetRules(MarketRules(max_open_orders=2)))
    submit(limit(2, BUY, 90, 1))
    submit(but(market(3, SELL, 1), stop_price=50))

    assert reason(submit(limit(4, BUY, 90, 1))) is RejectReason.TOO_MANY_OPEN_ORDERS
    assert reason(submit(market(5, BUY, 1))) is None
    assert reason(submit(limit(6, BUY, 90, 1, account=2))) is None
    submit(cancel(3))
    assert reason(submit(limit(8, BUY, 90, 1))) is None


def test_price_limits_bind_limit_and_market_orders(engine: MatchingEngine, submit: Submit) -> None:
    submit(limit(1, SELL, 120, 5, account=2))
    submit(limit(2, SELL, 108, 1, account=2))
    submit(SetRules(MarketRules(min_price=90, max_price=110)))

    for price in (89, 111):
        assert reason(submit(limit(9, BUY, price, 1))) is RejectReason.PRICE_OUTSIDE_LIMITS
    swept = submit(market(6, BUY, 5))
    assert fills(swept) == [(108, 1)], "nothing trades at 120"
    assert reason(submit(limit(7, BUY, 100, 1))) is None
    assert reason(submit(replace(7, 111, 1))) is RejectReason.PRICE_OUTSIDE_LIMITS
    # an order that was there before may still be made smaller where it is
    assert reason(submit(replace(1, 120, 2, account=2))) is None
    assert engine.book.orders[1].remaining == 2


def test_the_breaker_halts_a_runaway_market_and_holds_its_stops(engine: MatchingEngine) -> None:
    rules = MarketRules(breaker_bps=500, breaker_window=1_000, breaker_pause=50)
    at(engine, 1, SetRules(rules))
    for i, price in enumerate((100, 95, 94, 80), start=2):
        at(engine, i, limit(i, BUY, price, 1, account=2))
    at(engine, 6, but(market(6, SELL, 5), stop_price=94))
    at(engine, 7, market(7, SELL, 1, account=3))
    assert engine.mode is MarketMode.OPEN
    at(engine, 8, market(8, SELL, 1, account=3))
    assert engine.mode is MarketMode.OPEN, "exactly 5% is not more than 5%"

    events = at(engine, 9, market(9, SELL, 1, account=3))

    assert events[-1] == ModeChanged(9, 9, MarketMode.HALTED)
    assert fills(events) == [(94, 1)], "the stop at 94 did not run into 80"
    assert not triggered(events)
    assert engine.next_expiry() == 59
    assert triggered(at(engine, 59, ExpireOrders())) == [6]


def test_the_breaker_interrupts_a_cascade_of_stops(engine: MatchingEngine) -> None:
    at(engine, 1, SetRules(MarketRules(breaker_bps=1_000, breaker_window=1_000)))
    for i, price in enumerate((100, 85, 60, 40), start=2):
        at(engine, i, limit(i, BUY, price, 1, account=2))
    at(engine, 6, but(market(6, SELL, 1), stop_price=100))
    at(engine, 7, but(market(7, SELL, 1), stop_price=99))

    events = at(engine, 8, market(8, SELL, 1, account=3))

    assert (triggered(events), fills(events)) == ([6], [(100, 1), (85, 1)])
    assert engine.mode is MarketMode.HALTED
    assert list(engine.stops.keys()) == [7]


def test_a_new_breaker_window_forgets_the_old_price(engine: MatchingEngine) -> None:
    at(engine, 1, SetRules(MarketRules(breaker_bps=500, breaker_window=100)))
    at(engine, 2, limit(2, BUY, 100, 1, account=2))
    at(engine, 3, limit(3, BUY, 80, 1, account=2))
    at(engine, 4, market(4, SELL, 1, account=3))
    at(engine, 104, market(5, SELL, 1, account=3))

    assert engine.mode is MarketMode.OPEN


@pytest.mark.parametrize(
    "rules",
    [
        MarketRules(max_open_orders=-1),
        MarketRules(min_price=10, max_price=5),
        MarketRules(breaker_bps=100),
        MarketRules(breaker_bps=100, breaker_window=1, breaker_mode=MarketMode.OPEN),
    ],
)
def test_impossible_rules_are_rejected(
    engine: MatchingEngine, submit: Submit, rules: MarketRules
) -> None:
    assert reason(submit(SetRules(rules))) is RejectReason.INVALID_RULES
    assert engine.controls is None


# -- housekeeping ---------------------------------------------------------------


def test_expiry_dates_of_gone_orders_do_not_pile_up(engine: MatchingEngine, submit: Submit) -> None:
    far = 10**15
    submit(but(limit(1, BUY, 50, 1), expire_at=far))
    for _ in range(3_000):
        seq = engine.last_seq + 1
        submit(but(limit(seq, BUY, 90, 1), expire_at=far))
        submit(replace(1, 50 + seq % 7, 1))
        submit(cancel(seq))

    assert len(engine._expiries) < 2_100
    assert cancelled(at(engine, far, ExpireOrders())) == [(1, CancelReason.EXPIRED)]


def test_a_gone_order_is_not_reported_as_due(engine: MatchingEngine, submit: Submit) -> None:
    submit(but(limit(1, BUY, 90, 1), expire_at=5_000))
    submit(but(limit(2, BUY, 90, 1), expire_at=9_000))
    submit(cancel(1))

    assert engine.next_expiry() == 9_000


def test_an_expired_linked_order_frees_its_place(engine: MatchingEngine) -> None:
    at(engine, 1, oco(but(limit(1, SELL, 110, 5), expire_at=50)))
    at(engine, 2, oco(but(limit(2, SELL, 80, 5), stop_price=90)))
    at(engine, 60, SetMode(MarketMode.CANCEL_ONLY, hold_stops=True))
    at(engine, 61, SetMode(MarketMode.OPEN))

    replacement = oco(limit(5, SELL, 111, 5, tif=TimeInForce.GTC))
    assert reason(at(engine, 62, replacement)) is None
    assert msgspec.structs.asdict(engine.export_state())["controls"].groups == [(1, 7, [2, 5])]
