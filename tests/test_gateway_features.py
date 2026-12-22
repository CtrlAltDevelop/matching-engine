"""Batches, client-id routes, cancel on disconnect, the L3 feed, history and the ticker."""

from __future__ import annotations

import random
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from matching_engine.gateway import Settings, create_app
from matching_engine.market import MarketSpec

BTC = MarketSpec("BTC-USDT", Decimal("0.01"), Decimal("0.001"))
ORDERS = "/markets/BTC-USDT/orders"
BATCH = "/markets/BTC-USDT/batch/orders"


def settings(root: Path, **overrides: Any) -> Settings:
    return Settings(data_dir=root, markets=(BTC,), fsync=False, **overrides)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path, account_api=True))) as c:
        yield c


def new(side: str, price: str, quantity: str = "1", **extra: Any) -> dict[str, Any]:
    return {"account": 1, "side": side, "price": price, "quantity": quantity, **extra}


def open_orders(client: TestClient, account: int = 1) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = client.get(f"{ORDERS}?account={account}").json()["orders"]
    return out


def test_a_batch_places_and_amends_in_request_order(client: TestClient) -> None:
    placed = client.post(BATCH, json={"orders": [new("buy", "10"), new("buy", "11")]}).json()
    assert [r["order_id"] for r in placed["results"]] == [1, 2]

    amends = [
        {"order_id": 1, "account": 1, "price": "12", "quantity": "2"},
        {"order_id": 2, "account": 7, "price": "12", "quantity": "2"},
    ]
    amended = client.patch(BATCH, json={"orders": amends}).json()

    assert [r["status"] for r in amended["results"]] == ["replaced", "rejected"]


@pytest.mark.parametrize(
    "orders",
    [[], [new("buy", "10"), new("buy", "10.001")], [new("buy", "10")] * 101],
    ids=["empty", "one off-grid item", "too many"],
)
def test_a_bad_batch_sequences_nothing(client: TestClient, orders: list[dict[str, Any]]) -> None:
    resp = client.post(BATCH, json={"orders": orders})

    assert resp.status_code == 422
    assert client.get("/markets").json()[0]["last_seq"] == 0


def test_a_batch_that_does_not_fit_the_queue_is_refused_whole(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, queue_max=1))) as client:
        resp = client.post(BATCH, json={"orders": [new("buy", "10")] * 2})

        assert resp.status_code == 503
        assert client.get("/markets").json()[0]["last_seq"] == 0


def test_orders_can_be_amended_and_cancelled_by_client_id(client: TestClient) -> None:
    client.post(ORDERS, json=new("buy", "10", client_order_id="a"))
    url = "/markets/BTC-USDT/client-orders/a"

    assert client.patch(f"{url}?account=2", json={"price": "9", "quantity": "1"}).status_code == 404
    amended = client.patch(f"{url}?account=1", json={"price": "9", "quantity": "2"}).json()
    cancelled = client.delete(f"{url}?account=1").json()

    assert amended["status"] == "replaced"
    assert (cancelled["status"], cancelled["order_id"]) == ("cancelled", 1)


def test_orders_are_cancelled_when_the_last_guarding_socket_closes(client: TestClient) -> None:
    url = "/markets/BTC-USDT/accounts/1/ws?cancel_on_disconnect=true"
    client.post(ORDERS, json=new("buy", "10"))
    with client.websocket_connect(url) as first:
        first.receive_json()
        with client.websocket_connect(url) as second:
            second.receive_json()
        time.sleep(0.1)
        assert len(open_orders(client)) == 1  # the first still guards it
    deadline = time.monotonic() + 5
    while open_orders(client) and time.monotonic() < deadline:
        time.sleep(0.02)

    assert open_orders(client) == []


def test_an_ordinary_account_socket_leaves_orders_alone(client: TestClient) -> None:
    client.post(ORDERS, json=new("buy", "10"))
    with client.websocket_connect("/markets/BTC-USDT/accounts/1/ws") as ws:
        ws.receive_json()
    time.sleep(0.1)

    assert len(open_orders(client)) == 1


def test_the_l3_feed_rebuilds_the_book_in_queue_order(client: TestClient) -> None:
    rng = random.Random(3)
    book: dict[str, dict[int, Any]] = {}  # "side:price" -> order id -> order, in queue order

    def find(order_id: int) -> str | None:
        return next((k for k, level in book.items() if order_id in level), None)

    def apply(change: dict[str, Any]) -> None:
        key = find(change["order_id"])
        if change["action"] == "change":
            assert key is not None
            book[key][change["order_id"]] = change["qty"]
            return
        if key is not None:
            del book[key][change["order_id"]]
        if change["action"] == "add":
            level = book.setdefault(f"{change['side']}:{change['price']}", {})
            level[change["order_id"]] = change["qty"]

    for _ in range(20):  # something to snapshot
        client.post(ORDERS, json=new("buy", str(rng.randint(5, 9))))
    with client.websocket_connect("/markets/BTC-USDT/ws?feed=orders") as ws:
        for order in ws.receive_json()["orders"]:
            apply({"action": "add", **order})
        expected_seq = 1
        for _ in range(150):
            side = rng.choice(["buy", "sell"])
            price = str(rng.randint(7, 13))
            roll = rng.random()
            if roll < 0.2:
                client.delete(f"{ORDERS}/{rng.randint(1, 80)}?account=1")
            elif roll < 0.3:
                client.patch(
                    f"{ORDERS}/{rng.randint(1, 80)}?account=1",
                    json={"price": price, "quantity": "1"},
                )
            else:
                peak = {"display_quantity": "1"} if roll < 0.5 else {}
                account = rng.randint(1, 3)
                body = new(side, price, str(rng.randint(1, 4)), account=account, **peak)
                client.post(ORDERS, json=body)
        client.post(ORDERS, json=new("buy", "0.01", account=9))  # a marker to stop at
        while True:
            message = ws.receive_json()
            assert message["feed_seq"] == expected_seq
            expected_seq += 1
            changes = message.get("changes", [])
            for change in changes:
                apply(change)
            if any(c.get("price") == "0.01" for c in changes):
                break

    orders = client.get("/markets/BTC-USDT/book?limit=10000").json()["orders"]
    truth: dict[str, list[tuple[int, str]]] = {}
    for o in orders:
        truth.setdefault(f"{o['side']}:{o['price']}", []).append((o["order_id"], o["quantity"]))
    assert {k: list(v.items()) for k, v in book.items() if v} == truth


def _trade(client: TestClient, price: str, quantity: str = "1") -> None:
    client.post(ORDERS, json=new("sell", price, quantity, account=2))
    client.post(ORDERS, json=new("buy", price, quantity))


def test_the_ticker_summarises_the_last_day(client: TestClient) -> None:
    empty = client.get("/markets/BTC-USDT/ticker").json()
    assert (empty["last_price"], empty["open"], empty["trades"]) == (None, None, 0)
    for price in ("100", "120", "90"):
        _trade(client, price)

    ticker = client.get("/markets/BTC-USDT/ticker").json()

    assert (ticker["open"], ticker["high"], ticker["low"]) == ("100.00", "120.00", "90.00")
    assert (ticker["price_change"], ticker["price_change_percent"]) == ("-10.00", "-10.00")
    assert (ticker["volume"], ticker["trades"], ticker["last_price"]) == ("3.000", 3, "90.00")


@pytest.mark.parametrize("rebuild", [True, False])
def test_history_is_rebuilt_from_the_log_only_when_asked(tmp_path: Path, rebuild: bool) -> None:
    with TestClient(create_app(settings(tmp_path, rebuild_history=rebuild))) as client:
        _trade(client, "100")
        _trade(client, "101")
        before = client.get("/markets/BTC-USDT/trades").json()["trades"]

    with TestClient(create_app(settings(tmp_path, rebuild_history=rebuild))) as client:
        after = client.get("/markets/BTC-USDT/trades").json()["trades"]

    assert after == (before if rebuild else [])
