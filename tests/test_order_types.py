"""Iceberg, good-till-date and trailing-stop orders, and the call auction."""

from __future__ import annotations

import random
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Submit, cancel, limit, replace

from matching_engine.domain import (
    Command,
    ExpireOrders,
    MarketMode,
    NewOrder,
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
    OrderCancelled,
    OrderRejected,
    OrderTriggered,
    RejectReason,
    Trade,
)
from matching_engine.gateway import Settings, create_app
from matching_engine.market import MarketSpec
from matching_engine.snapshot import encode_snapshot, read_snapshot, write_snapshot
from matching_engine.wal import SegmentReader, SegmentWriter

BUY, SELL = Side.BUY, Side.SELL


def iceberg(order_id: int, side: Side, price: int, qty: int, peak: int, account: int) -> NewOrder:
    return NewOrder(order_id, account, side, price, qty, display_qty=peak)


def gtd(order_id: int, expire_at: int, account: int = 1) -> NewOrder:
    return NewOrder(order_id, account, BUY, 90, 5, expire_at=expire_at)


def trailing(order_id: int, side: Side, trail: int, account: int = 9) -> NewOrder:
    return NewOrder(order_id, account, side, 0, 1, OrderType.MARKET, TimeInForce.IOC, trail=trail)


def trades(events: list[Event]) -> list[Trade]:
    return [e for e in events if isinstance(e, Trade)]


def reason(events: list[Event]) -> RejectReason:
    assert isinstance(events[0], OrderRejected)
    return events[0].reason


def trade_at(submit: Submit, price: int, order_id: int) -> list[Event]:
    submit(limit(order_id, SELL, price, 1, account=50))
    return submit(limit(order_id + 1, BUY, price, 1, account=51))


def test_an_iceberg_shows_one_slice_and_refills_at_the_back(
    submit: Submit, engine: MatchingEngine
) -> None:
    submit(iceberg(1, SELL, 100, 25, 10, account=2))
    submit(limit(2, SELL, 100, 5, account=3))
    assert engine.book.depth().asks[0].qty == 15

    events = submit(limit(3, BUY, 100, 12, account=4))

    assert [(t.maker_order_id, t.qty, t.maker_remaining) for t in trades(events)] == [
        (1, 10, 10),
        (2, 2, 3),
    ]
    assert [e.order_id for e in engine.book.entries()] == [2, 1]
    assert engine.book.depth().asks[0].qty == 13


def test_fill_or_kill_counts_the_hidden_lots(submit: Submit) -> None:
    submit(iceberg(1, SELL, 100, 25, 5, account=2))

    events = submit(limit(2, BUY, 100, 25, account=3, tif=TimeInForce.FOK))

    assert sum(t.qty for t in trades(events)) == 25
    assert trades(events)[-1].maker_remaining == 0


def test_fill_or_kill_cannot_reach_hidden_lots_behind_its_own_order(submit: Submit) -> None:
    submit(iceberg(1, SELL, 100, 25, 5, account=2))
    submit(limit(2, SELL, 100, 1, account=3))

    events = submit(limit(3, BUY, 100, 6, account=3, tif=TimeInForce.FOK))

    assert reason(events) is RejectReason.FOK_NOT_FILLABLE


def test_cancel_and_amend_work_on_the_whole_iceberg(submit: Submit, engine: MatchingEngine) -> None:
    submit(iceberg(1, SELL, 100, 25, 10, account=1))
    submit(replace(1, 100, 4))
    assert (engine.book.orders[1].remaining, engine.book.orders[1].hidden) == (4, 0)
    submit(replace(1, 101, 30))
    assert (engine.book.orders[1].remaining, engine.book.orders[1].hidden) == (10, 20)

    cancelled = submit(cancel(1))[0]

    assert isinstance(cancelled, OrderCancelled)
    assert cancelled.remaining == 30


def test_an_iceberg_cannot_be_cut_into_endless_slices(submit: Submit) -> None:
    assert reason(submit(iceberg(1, SELL, 100, 10_000, 1, 1))) is RejectReason.INVALID_QUANTITY
    assert reason(submit(iceberg(2, SELL, 100, 5, 6, 1))) is RejectReason.INVALID_QUANTITY


def test_an_expired_order_cannot_trade(submit: Submit, engine: MatchingEngine) -> None:
    submit(gtd(1, expire_at=2_500))  # the fixture stamps ts = seq * 1000
    submit(limit(2, BUY, 80, 1))

    events = submit(limit(3, SELL, 90, 5, account=2))  # ts 3000

    assert isinstance(events[0], OrderCancelled)
    assert (events[0].order_id, events[0].reason) == (1, CancelReason.EXPIRED)
    assert not trades(events)


def test_the_expire_command_clears_a_quiet_market(submit: Submit, engine: MatchingEngine) -> None:
    submit(gtd(1, expire_at=1_500))
    assert engine.next_expiry() == 1_500

    events = submit(ExpireOrders())

    assert [type(e) for e in events] == [OrderCancelled]
    assert len(engine.book) == 0
    assert engine.next_expiry() == 0


def test_expiry_waits_out_a_halt(submit: Submit, engine: MatchingEngine) -> None:
    submit(gtd(1, expire_at=2_500))
    submit(SetMode(MarketMode.HALTED))
    assert submit(ExpireOrders()) == []
    assert len(engine.book) == 1

    events = submit(SetMode(MarketMode.OPEN))

    assert any(isinstance(e, OrderCancelled) for e in events)
    assert len(engine.book) == 0


def test_a_past_expiry_is_rejected(submit: Submit) -> None:
    assert reason(submit(gtd(1, expire_at=1))) is RejectReason.INVALID_EXPIRY


def test_a_trailing_sell_follows_the_price_up_and_fires_on_the_way_down(
    submit: Submit, engine: MatchingEngine
) -> None:
    submit(trailing(1, SELL, trail=10))
    trade_at(submit, 100, 10)
    trade_at(submit, 130, 12)
    trade_at(submit, 125, 14)
    parked = engine.stops.get(1)
    assert parked is not None
    assert parked.stop_price == 120

    events = trade_at(submit, 120, 16)

    assert any(isinstance(e, OrderTriggered) for e in events)
    assert len(engine.stops) == 0


def test_a_trailing_buy_follows_the_price_down(submit: Submit, engine: MatchingEngine) -> None:
    trade_at(submit, 100, 10)
    submit(trailing(1, BUY, trail=5))
    trade_at(submit, 80, 12)
    parked = engine.stops.get(1)
    assert parked is not None
    assert parked.stop_price == 85


def test_an_auction_collects_without_matching_then_uncrosses_at_one_price(
    submit: Submit, engine: MatchingEngine
) -> None:
    submit(SetMode(MarketMode.AUCTION))
    submit(limit(1, BUY, 102, 10, account=1))
    submit(limit(2, BUY, 101, 5, account=2))
    submit(limit(3, SELL, 99, 8, account=3))
    submit(limit(4, SELL, 101, 6, account=4))
    assert engine.book.crossed()

    events = submit(SetMode(MarketMode.OPEN))

    assert {t.price for t in trades(events)} == {101}
    assert sum(t.qty for t in trades(events)) == 14
    assert not engine.book.crossed()
    assert engine.last_trade_price == 101


def test_an_auction_takes_only_resting_limit_orders(submit: Submit) -> None:
    submit(SetMode(MarketMode.AUCTION))

    market = submit(NewOrder(1, 1, BUY, 0, 1, OrderType.MARKET, TimeInForce.IOC))
    ioc = submit(limit(2, BUY, 100, 1, tif=TimeInForce.IOC))

    assert reason(market) is RejectReason.NOT_ALLOWED_IN_AUCTION
    assert reason(ioc) is RejectReason.NOT_ALLOWED_IN_AUCTION


@pytest.mark.parametrize(
    ("stp", "left"),
    [
        (SelfTradePrevention.CANCEL_TAKER, [1]),
        (SelfTradePrevention.CANCEL_MAKER, [2]),
        (SelfTradePrevention.CANCEL_BOTH, []),
        (SelfTradePrevention.NONE, [1, 2]),
    ],
)
def test_self_trade_prevention_applies_as_auction_orders_arrive(
    submit: Submit, engine: MatchingEngine, stp: SelfTradePrevention, left: list[int]
) -> None:
    submit(SetMode(MarketMode.AUCTION))
    submit(limit(1, BUY, 100, 5))

    submit(limit(2, SELL, 100, 5, stp=stp))

    assert sorted(engine.book.orders) == left


def test_stops_wait_for_the_uncross(submit: Submit, engine: MatchingEngine) -> None:
    trade_at(submit, 100, 10)
    submit(SetMode(MarketMode.AUCTION))
    parked = submit(NewOrder(1, 9, BUY, 0, 1, OrderType.MARKET, TimeInForce.IOC, stop_price=90))
    assert not any(isinstance(e, OrderTriggered) for e in parked)

    events = submit(SetMode(MarketMode.OPEN))

    assert any(isinstance(e, OrderTriggered) for e in events)


def _random_command(rng: random.Random, seq: int) -> Command:
    roll = rng.random()
    if roll < 0.05:
        return SetMode(rng.choice(list(MarketMode)))
    if roll < 0.20:
        return cancel(rng.randint(1, seq), rng.randint(1, 4))
    if roll < 0.30:
        return replace(rng.randint(1, seq), rng.randint(95, 105), rng.randint(1, 40), 1)
    side = rng.choice((BUY, SELL))
    qty = rng.randint(1, 40)
    stp = rng.choice(list(SelfTradePrevention))
    account, price = rng.randint(1, 4), rng.randint(95, 105)
    expire_at = rng.choice((0, 0, (seq + rng.randint(1, 50)) * 1000))
    if roll < 0.40:
        return NewOrder(
            seq, account, side, 0, qty, OrderType.MARKET, TimeInForce.IOC, trail=rng.randint(1, 5)
        )
    tif = rng.choice((TimeInForce.GTC,) * 6 + (TimeInForce.IOC, TimeInForce.FOK))
    peak = rng.choice((0, 0, rng.randint(1, qty))) if tif is TimeInForce.GTC else 0
    if tif is not TimeInForce.GTC:
        expire_at = 0
    return NewOrder(
        seq, account, side, price, qty, tif=tif, stp=stp, display_qty=peak, expire_at=expire_at
    )


@pytest.mark.parametrize("seed", range(20))
def test_new_order_types_replay_through_the_log_and_snapshots(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    stream = [SequencedCommand(s, s * 1000, _random_command(rng, s)) for s in range(1, 601)]
    writer = SegmentWriter(tmp_path / "log.wal", fsync=False)
    for sc in stream:
        writer.append(sc)
    writer.close()
    assert list(SegmentReader(tmp_path / "log.wal")) == stream

    live = MatchingEngine()
    restored = MatchingEngine()
    for sc in stream:
        events = live.process(sc)
        assert restored.process(sc) == events, f"seq {sc.seq}"
        if live.mode is MarketMode.OPEN:
            assert not live.book.crossed()
        for level in (*live.book.bids, *live.book.asks):
            assert level.qty == sum(o.remaining for o in level)
            assert level.hidden == sum(o.hidden for o in level)
        if sc.seq % 37 == 0:
            write_snapshot(tmp_path / "s.snap", encode_snapshot(restored, sc.ts), fsync=False)
            restored, _ = read_snapshot(tmp_path / "s.snap")
    assert restored.state_hash() == live.state_hash()


def test_the_gateway_takes_the_new_order_fields(tmp_path: Path) -> None:
    spec = MarketSpec("BTC-USDT", Decimal("0.01"), Decimal("0.001"))
    settings = Settings(data_dir=tmp_path, markets=(spec,), fsync=False, account_api=True)
    with TestClient(create_app(settings)) as client:

        def post(**body: object) -> dict[str, Any]:
            url = "/markets/BTC-USDT/orders"
            out: dict[str, Any] = client.post(url, json={"account": 1, **body}).json()
            return out

        ice = post(side="sell", price="100", quantity="1", display_quantity="0.1")
        trail = post(side="sell", type="market", quantity="1", trail_offset="5")
        soon = post(side="buy", price="1", quantity="1", expire_at=time.time_ns() + 200_000_000)

        assert ice["events"][0]["display_qty"] == "0.100"
        assert client.get("/markets/BTC-USDT/depth").json()["asks"] == [["100.00", "0.100", 1]]
        assert trail["status"] == "pending"
        assert soon["status"] == "resting"
        url = f"/markets/BTC-USDT/orders/{soon['order_id']}?account=1"
        deadline = time.monotonic() + 5
        while client.get(url).json()["status"] == "resting" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert client.get(url).json()["status"] == "cancelled"
