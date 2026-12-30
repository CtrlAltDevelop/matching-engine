"""Order options: minimum quantity, sliding, slippage, linked orders, if-touched and the rest."""

from __future__ import annotations

import msgspec
import pytest
from helpers import Submit, cancel, limit, market

from matching_engine.domain import (
    MarketMode,
    NewOrder,
    OrderOptions,
    OrderType,
    SelfTradePrevention,
    SequencedCommand,
    SetMode,
    Side,
    TimeInForce,
)
from matching_engine.engine import MatchingEngine
from matching_engine.events import (
    CancelReason,
    Event,
    OrderAccepted,
    OrderCancelled,
    OrderReduced,
    OrderRejected,
    OrderTriggered,
    RejectReason,
    Trade,
)

BUY, SELL = Side.BUY, Side.SELL


def but(o: NewOrder, **changes: object) -> NewOrder:
    return msgspec.structs.replace(o, **changes)


def reason(events: list[Event]) -> RejectReason | None:
    return next((e.reason for e in events if isinstance(e, OrderRejected)), None)


def fills(events: list[Event]) -> list[tuple[int, int]]:
    return [(e.price, e.qty) for e in events if isinstance(e, Trade)]


def cancelled(events: list[Event]) -> list[tuple[int, CancelReason]]:
    return [(e.order_id, e.reason) for e in events if isinstance(e, OrderCancelled)]


# -- minimum quantity -----------------------------------------------------------


def test_min_qty_fills_at_least_that_much_or_nothing(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, SELL, 100, 3, account=2))
    submit(limit(2, SELL, 101, 3, account=2))
    order = but(limit(3, BUY, 100, 10), options=OrderOptions(min_qty=4))

    assert reason(submit(order)) is RejectReason.MIN_QUANTITY_NOT_FILLABLE
    assert len(engine.book) == 2
    events = submit(but(order, order_id=4, price=101))

    assert fills(events) == [(100, 3), (101, 3)]
    assert engine.book.orders[4].remaining == 4, "the remainder rests like any limit order"


def test_min_qty_stops_counting_at_an_own_order(submit: Submit) -> None:
    submit(limit(1, SELL, 100, 3, account=2))
    submit(limit(2, SELL, 100, 3, account=1))
    order = but(limit(3, BUY, 100, 10, account=1), options=OrderOptions(min_qty=4))

    assert reason(submit(order)) is RejectReason.MIN_QUANTITY_NOT_FILLABLE


# -- sliding post-only ----------------------------------------------------------


@pytest.mark.parametrize(("side", "other", "slid"), [(BUY, SELL, 99), (SELL, BUY, 101)])
def test_a_sliding_post_only_order_rests_one_tick_behind_the_touch(
    engine: MatchingEngine, submit: Submit, side: Side, other: Side, slid: int
) -> None:
    submit(limit(1, other, 100, 5, account=2))
    crossing = 105 if side is BUY else 95
    order = but(limit(2, side, crossing, 5, post_only=True), options=OrderOptions(slide=True))
    events = submit(order)

    accepted = events[0]
    assert isinstance(accepted, OrderAccepted)
    assert accepted.price == slid
    assert len(events) == 1
    assert engine.book.orders[2].price == slid
    # one that would not cross keeps its price
    submit(but(order, order_id=3, price=slid - 1 if side is BUY else slid + 1))
    assert engine.book.orders[3].price == (slid - 1 if side is BUY else slid + 1)


def test_a_slide_below_the_first_tick_is_rejected(submit: Submit) -> None:
    submit(limit(1, SELL, 1, 5, account=2))
    order = but(limit(2, BUY, 5, 5, post_only=True), options=OrderOptions(slide=True))

    assert reason(submit(order)) is RejectReason.POST_ONLY_WOULD_CROSS


# -- market to limit ------------------------------------------------------------


def market_to_limit(order_id: int, side: Side, qty: int, account: int = 1) -> NewOrder:
    return NewOrder(order_id, account, side, 0, qty, OrderType.MARKET_TO_LIMIT)


def test_market_to_limit_takes_the_best_level_and_rests_there(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, SELL, 100, 3, account=2))
    submit(limit(2, SELL, 101, 3, account=2))
    events = submit(market_to_limit(3, BUY, 5))

    accepted = events[0]
    assert isinstance(accepted, OrderAccepted)
    assert (accepted.order_type, accepted.price) == (OrderType.MARKET_TO_LIMIT, 100)
    assert fills(events) == [(100, 3)]
    assert (engine.book.best_bid(), engine.book.orders[3].remaining) == (100, 2)


def test_market_to_limit_needs_a_price_to_take(submit: Submit) -> None:
    assert reason(submit(market_to_limit(1, BUY, 5))) is RejectReason.NO_LIQUIDITY
    ioc = but(market_to_limit(2, BUY, 5), tif=TimeInForce.IOC)
    assert reason(submit(ioc)) is RejectReason.INVALID_TIME_IN_FORCE
    stop = but(market_to_limit(3, BUY, 5), stop_price=100)
    assert reason(submit(stop)) is RejectReason.INVALID_OPTIONS


# -- slippage -------------------------------------------------------------------


@pytest.mark.parametrize(("side", "other", "step"), [(BUY, SELL, 1), (SELL, BUY, -1)])
def test_a_market_order_stops_at_its_slippage(
    submit: Submit, side: Side, other: Side, step: int
) -> None:
    for i in range(4):
        submit(limit(i + 1, other, 100 + i * step, 1, account=2))
    events = submit(but(market(5, side, 10), options=OrderOptions(max_slippage=2)))

    assert fills(events) == [(100, 1), (100 + step, 1), (100 + 2 * step, 1)]
    assert cancelled(events) == [(5, CancelReason.UNFILLED)]


def test_slippage_bounds_a_stop_when_it_fires(submit: Submit) -> None:
    submit(limit(1, BUY, 100, 1, account=2))
    submit(limit(2, BUY, 90, 5, account=2))
    submit(limit(3, BUY, 80, 5, account=2))
    stop = but(market(4, SELL, 10), stop_price=100, options=OrderOptions(max_slippage=5))
    submit(stop)
    events = submit(market(5, SELL, 1, account=3))

    assert fills(events) == [(100, 1), (90, 5)], "80 is more than 5 past 90"


# -- one cancels other ----------------------------------------------------------


def oco(o: NewOrder, group: int = 7, **options: object) -> NewOrder:
    return but(o, options=msgspec.structs.replace(OrderOptions(oco=group), **options))


def test_a_fill_cancels_the_linked_stop(engine: MatchingEngine, submit: Submit) -> None:
    submit(oco(limit(1, SELL, 110, 5)))
    submit(oco(but(market(2, SELL, 5), stop_price=90)))
    events = submit(limit(3, BUY, 110, 1, account=2))

    assert fills(events) == [(110, 1)]
    assert cancelled(events) == [(2, CancelReason.LINKED)]
    assert engine.book.orders[1].remaining == 4, "the order that traded stays"
    assert engine.controls is None, "nothing left to watch"


def test_a_triggered_stop_cancels_the_linked_order_before_it_matches(submit: Submit) -> None:
    submit(limit(1, BUY, 90, 1, account=2))
    submit(limit(2, BUY, 89, 9, account=2))
    submit(oco(limit(3, SELL, 110, 5)))
    submit(oco(but(market(4, SELL, 5), stop_price=90)))
    events = submit(market(5, SELL, 1, account=3))

    kinds = [type(e) for e in events]
    assert kinds.index(OrderTriggered) < kinds.index(OrderCancelled) < len(kinds) - 1
    assert cancelled(events) == [(3, CancelReason.LINKED)]
    assert fills(events) == [(90, 1), (89, 5)]


def test_two_linked_stops_hit_by_one_trade_fire_once(submit: Submit) -> None:
    submit(limit(1, BUY, 90, 1, account=2))
    submit(limit(2, BUY, 89, 50, account=2))
    submit(oco(but(market(3, SELL, 5), stop_price=95)))
    submit(oco(but(market(4, SELL, 5), stop_price=94)))
    events = submit(market(5, SELL, 1, account=3))

    assert [e.order_id for e in events if isinstance(e, OrderTriggered)] == [3]
    assert cancelled(events) == [(4, CancelReason.LINKED)]


def test_only_one_of_a_group_may_be_on_the_book(submit: Submit) -> None:
    submit(oco(limit(1, SELL, 110, 5)))

    assert reason(submit(oco(limit(2, SELL, 111, 5)))) is RejectReason.INVALID_OPTIONS
    assert reason(submit(oco(limit(3, SELL, 111, 5, account=2)))) is None, "groups are per account"
    submit(cancel(1))
    assert reason(submit(oco(limit(5, SELL, 111, 5)))) is None, "a cancelled order leaves its group"


def test_cancelling_a_linked_order_leaves_the_others(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(oco(limit(1, SELL, 110, 5)))
    submit(oco(but(market(2, SELL, 5), stop_price=90)))

    assert cancelled(submit(cancel(2))) == [(2, CancelReason.USER)]
    assert list(engine.book.orders) == [1]


# -- if touched -----------------------------------------------------------------


def test_an_if_touched_order_fires_on_the_other_side_of_its_price(submit: Submit) -> None:
    submit(limit(1, BUY, 100, 10, account=2))
    submit(limit(2, SELL, 120, 10, account=2))
    touched = OrderOptions(if_touched=True)
    submit(but(market(3, SELL, 1), stop_price=110, options=touched))  # take profit
    submit(but(market(4, BUY, 1), stop_price=90, options=touched))  # buy the dip

    assert not any(isinstance(e, OrderTriggered) for e in submit(market(5, SELL, 1, account=3)))
    rise = submit(market(6, BUY, 1, account=3))
    assert [e.order_id for e in rise if isinstance(e, OrderTriggered)] == [3]
    submit(cancel(1, account=2))
    submit(limit(8, BUY, 90, 10, account=2))
    fall = submit(market(9, SELL, 1, account=3))
    assert [e.order_id for e in fall if isinstance(e, OrderTriggered)] == [4]


# -- decrement ------------------------------------------------------------------


@pytest.mark.parametrize(("maker_qty", "left"), [(3, 5), (12, 4)])
def test_decrement_takes_the_smaller_quantity_off_both(
    engine: MatchingEngine, submit: Submit, maker_qty: int, left: int
) -> None:
    submit(limit(1, SELL, 100, maker_qty))
    events = submit(limit(2, BUY, 100, 8, stp=SelfTradePrevention.DECREMENT))

    cut = min(maker_qty, 8)
    gone, stays = (1, 2) if maker_qty < 8 else (2, 1)
    assert not fills(events)
    assert cancelled(events) == [(gone, CancelReason.SELF_TRADE)]
    reduced = [e for e in events if isinstance(e, OrderReduced)]
    assert [(e.order_id, e.qty, e.remaining) for e in reduced] == [(stays, cut, left)]
    assert {i: o.remaining for i, o in engine.book.orders.items()} == {stays: left}


def test_decrement_in_an_auction(engine: MatchingEngine, submit: Submit) -> None:
    submit(limit(1, SELL, 100, 3))
    submit(SetMode(MarketMode.AUCTION))
    submit(limit(3, BUY, 101, 8, stp=SelfTradePrevention.DECREMENT))

    assert {i: o.remaining for i, o in engine.book.orders.items()} == {3: 5}


# -- options that do not fit ----------------------------------------------------


@pytest.mark.parametrize(
    "order",
    [
        but(limit(1, BUY, 100, 5, post_only=True), options=OrderOptions(min_qty=1)),
        but(limit(1, BUY, 100, 5, tif=TimeInForce.FOK), options=OrderOptions(min_qty=1)),
        but(limit(1, BUY, 100, 5), options=OrderOptions(slide=True)),
        but(limit(1, BUY, 100, 5), options=OrderOptions(max_slippage=1)),
        but(market(1, BUY, 5), options=OrderOptions(max_slippage=-1)),
        but(limit(1, BUY, 100, 5), options=OrderOptions(if_touched=True)),
        but(limit(1, BUY, 100, 5), trail=1, options=OrderOptions(if_touched=True)),
        but(limit(1, BUY, 100, 5), options=OrderOptions(oco=-1)),
    ],
)
def test_options_that_do_not_fit_the_order_are_rejected(submit: Submit, order: NewOrder) -> None:
    assert reason(submit(order)) is RejectReason.INVALID_OPTIONS


@pytest.mark.parametrize("min_qty", [-1, 6])
def test_min_qty_must_be_within_the_order(submit: Submit, min_qty: int) -> None:
    order = but(limit(1, BUY, 100, 5), options=OrderOptions(min_qty=min_qty))
    assert reason(submit(order)) is RejectReason.INVALID_QUANTITY


# -- checking without placing ---------------------------------------------------


def test_check_says_what_process_would_and_changes_nothing(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, SELL, 100, 3, account=2))
    submit(but(limit(2, BUY, 90, 1), client_order_id="used"))
    before = engine.state_hash()
    orders = [
        limit(3, BUY, 100, 3),
        limit(3, BUY, 100, 3, post_only=True),
        limit(3, BUY, 100, 9, tif=TimeInForce.FOK),
        but(limit(3, BUY, 100, 9), options=OrderOptions(min_qty=4)),
        but(limit(3, BUY, 100, 9), client_order_id="used"),
        but(limit(3, BUY, 100, 9), stop_price=120),
        but(limit(3, BUY, 100, 9), stop_price=-1),
        limit(2, BUY, 100, 9),
    ]

    for order in orders:
        expected = MatchingEngine.restore(engine.export_state()).process(
            SequencedCommand(3, 3000, order)
        )
        assert engine.check(order, 3000) is reason(expected), order
    assert engine.state_hash() == before
    submit(SetMode(MarketMode.HALTED))
    assert engine.check(limit(5, BUY, 1, 1), 9000) is RejectReason.MARKET_HALTED
    submit(SetMode(MarketMode.AUCTION))
    assert engine.check(limit(5, BUY, 1, 1), 9000) is None
    assert engine.check(market(5, BUY, 1), 9000) is RejectReason.NOT_ALLOWED_IN_AUCTION
