"""Halt and cancel-only modes, and the admin route that sets them."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import msgspec
import pytest
from fastapi.testclient import TestClient
from helpers import Submit, cancel, limit, replace
from test_gateway import order, settings

from matching_engine.domain import CancelAll, MarketMode, SequencedCommand, SetMode, Side
from matching_engine.engine import MatchingEngine
from matching_engine.events import Event, ModeChanged, OrderRejected, RejectReason
from matching_engine.gateway import Settings, create_app
from matching_engine.snapshot import encode_snapshot, read_snapshot
from matching_engine.wal import decode, encode

TOKEN = "test-admin-token-0123456789"
MODE = "/admin/markets/BTC-USDT/mode"


def reasons(events: list[Event]) -> list[RejectReason]:
    return [e.reason for e in events if isinstance(e, OrderRejected)]


@pytest.mark.parametrize("mode", list(MarketMode))
def test_the_wal_round_trips_a_mode_change(mode: MarketMode) -> None:
    sc = SequencedCommand(1, 10, SetMode(mode))

    assert decode(encode(sc)[8:]) == sc


def test_cancel_only_allows_nothing_but_cancels(engine: MatchingEngine, submit: Submit) -> None:
    submit(limit(1, Side.BUY, 100, 5))
    submit(limit(2, Side.BUY, 99, 5))

    assert submit(SetMode(MarketMode.CANCEL_ONLY)) == [ModeChanged(3, 3000, MarketMode.CANCEL_ONLY)]
    assert reasons(submit(limit(4, Side.SELL, 100, 1))) == [RejectReason.CANCEL_ONLY]
    assert reasons(submit(replace(1, 100, 1))) == [RejectReason.CANCEL_ONLY]
    stop = msgspec.structs.replace(limit(6, Side.BUY, 100, 1), stop_price=101)
    assert reasons(submit(stop)) == [RejectReason.CANCEL_ONLY]
    assert not reasons(submit(cancel(1)))
    assert not reasons(submit(CancelAll(1)))
    assert not engine.book.orders


def test_halted_refuses_cancels_too_and_reopening_restores_trading(
    engine: MatchingEngine, submit: Submit
) -> None:
    submit(limit(1, Side.BUY, 100, 5))
    submit(SetMode(MarketMode.HALTED))

    for command in (limit(3, Side.SELL, 100, 1), cancel(1), CancelAll(1), replace(1, 100, 1)):
        assert reasons(submit(command)) == [RejectReason.MARKET_HALTED]
    assert list(engine.book.orders) == [1]

    submit(SetMode(MarketMode.OPEN))
    assert not reasons(submit(limit(8, Side.SELL, 100, 1)))


def test_the_mode_is_part_of_the_state(
    engine: MatchingEngine, submit: Submit, tmp_path: Path
) -> None:
    open_hash = engine.state_hash()
    submit(SetMode(MarketMode.HALTED))
    path = tmp_path / "s.snap"
    path.write_bytes(encode_snapshot(engine, 1000))

    restored, _ = read_snapshot(path)

    assert restored.mode is MarketMode.HALTED
    assert restored.state_hash() == engine.state_hash()
    restored.mode = MarketMode.OPEN
    assert restored.state_hash() != engine.state_hash()
    assert open_hash != engine.state_hash()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path, admin_token=TOKEN))) as c:
        yield c


def set_mode(client: TestClient, mode: str, token: str = TOKEN) -> httpx2.Response:
    return client.post(MODE, json={"mode": mode}, headers={"authorization": f"Bearer {token}"})


def test_the_admin_route_needs_the_token(client: TestClient) -> None:
    for headers in ({}, {"authorization": "Bearer wrong"}, {"authorization": TOKEN}):
        response = client.post(MODE, json={"mode": "halted"}, headers=headers)
        assert response.status_code == 401
    assert client.post(MODE, json={"mode": "bogus"}).status_code == 401, "auth comes first"
    assert client.get("/markets").json()[0]["mode"] == "open"


def test_the_admin_route_is_off_without_a_token(tmp_path: Path) -> None:
    assert Settings.from_env({}).admin_token == ""
    assert Settings.from_env({"ME_ADMIN_TOKEN": TOKEN}).admin_token == TOKEN
    assert TOKEN not in repr(settings(tmp_path, admin_token=TOKEN))
    with TestClient(create_app(settings(tmp_path))) as c:
        assert set_mode(c, "halted").status_code == 404


@pytest.mark.parametrize("token", ["short", "has a space in it, long enough", "é" * 20])
def test_a_weak_token_stops_startup(token: str) -> None:
    with pytest.raises(ValueError, match="ME_ADMIN_TOKEN"):
        Settings.from_env({"ME_ADMIN_TOKEN": token})


def test_a_halt_survives_a_restart(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, admin_token=TOKEN)
    with TestClient(create_app(app_settings)) as first:
        assert set_mode(first, "halted").json() == {
            "symbol": "BTC-USDT",
            "mode": "halted",
            "seq": 1,
        }
    with TestClient(create_app(app_settings)) as second:
        body: dict[str, Any] = order(second, side="buy", price="1", quantity="1").json()
        metrics = second.get("/metrics").text
        set_mode(second, "open")
        reopened = order(second, side="buy", price="1", quantity="1").json()

    assert (body["status"], body["events"][0]["reason"]) == ("rejected", "market_halted")
    assert 'me_market_mode{market="BTC-USDT"} 2' in metrics
    assert 'me_market_mode{market="ETH-USDT"} 0' in metrics
    assert reopened["status"] == "resting"


def test_a_refused_order_does_not_use_up_its_client_order_id(client: TestClient) -> None:
    body = {"side": "buy", "price": "1", "quantity": "1", "client_order_id": "a"}
    set_mode(client, "cancel_only")
    refused = order(client, **body).json()
    set_mode(client, "open")
    accepted = order(client, **body).json()

    assert refused["status"] == "rejected"
    assert (accepted["status"], accepted["duplicate"]) == ("resting", False)
