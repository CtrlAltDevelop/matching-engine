"""Mass cancel: everything one account has open, under one seq and one WAL record."""

from __future__ import annotations

from pathlib import Path

import msgspec
from fastapi.testclient import TestClient
from helpers import Submit, limit
from test_gateway import order, settings

from matching_engine.domain import CancelAll, SequencedCommand, Side
from matching_engine.engine import MatchingEngine
from matching_engine.events import OrderCancelled
from matching_engine.gateway import create_app
from matching_engine.journal import Journal
from matching_engine.wal import decode, encode


def test_the_wal_round_trips_a_mass_cancel() -> None:
    sc = SequencedCommand(7, 70, CancelAll(3))

    assert decode(encode(sc)[8:]) == sc


def test_it_removes_only_that_accounts_orders_and_stops(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, Side.SELL, 110, 5))
    submit(limit(2, Side.BUY, 90, 5, account=2))
    submit(limit(3, Side.BUY, 95, 5))
    submit(msgspec.structs.replace(limit(4, Side.BUY, 120, 1), stop_price=115))
    restored = MatchingEngine.restore(engine.export_state())

    events = submit(CancelAll(1))

    assert [(e.order_id, e.seq) for e in events if isinstance(e, OrderCancelled)] == [
        (3, 5),
        (1, 5),
        (4, 5),
    ]
    assert len(events) == 3
    assert list(engine.book.orders) == [2]
    assert not engine.stops
    assert restored.process(SequencedCommand(5, 5000, CancelAll(1))) == events
    assert submit(CancelAll(1)) == []


def test_the_route_cancels_and_the_result_survives_a_restart(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, account_api=True)
    with TestClient(create_app(app_settings)) as c:
        order(c, side="buy", price="90", quantity="1")
        order(c, account=2, side="buy", price="91", quantity="1")
        order(c, side="sell", price="110", quantity="1")
        body = c.delete("/markets/BTC-USDT/orders", params={"account": 1}).json()
        status = c.get("/markets/BTC-USDT/orders/1", params={"account": 1}).json()

    assert (body["seq"], body["cancelled"]) == (4, [1, 3])
    assert [e["type"] for e in body["events"]] == ["order_cancelled"] * 2
    assert status["status"] == "cancelled"
    engine, _ = Journal(tmp_path / "BTC-USDT", fsync=False).recover()
    assert list(engine.book.orders) == [2]


def test_the_route_is_off_by_default(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path))) as c:
        order(c, side="buy", price="90", quantity="1")
        response = c.delete("/markets/BTC-USDT/orders", params={"account": 1})

        assert response.status_code in {404, 405}
        assert c.get("/markets").json()[0]["best_bid"] == "90.00"
