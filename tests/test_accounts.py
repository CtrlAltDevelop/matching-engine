"""Account-scoped gateway features: off unless ME_ACCOUNT_API is set."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_gateway import order, settings

from matching_engine.gateway import Settings, create_app

FEED = "/markets/BTC-USDT/accounts/{}/ws"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path, account_api=True))) as c:
        yield c


def test_the_account_api_is_off_by_default(tmp_path: Path) -> None:
    assert Settings.from_env({}).account_api is False
    assert Settings.from_env({"ME_ACCOUNT_API": "1"}).account_api is True
    with (
        TestClient(create_app(settings(tmp_path))) as c,
        pytest.raises(WebSocketDisconnect),
        c.websocket_connect(FEED.format(1)) as ws,
    ):
        ws.receive_json()


def test_the_account_feed_reports_only_that_accounts_fills(client: TestClient) -> None:
    order(client, account=2, side="sell", price="100", quantity="1")
    with client.websocket_connect(FEED.format(2)) as maker:
        assert maker.receive_json() == {
            "type": "subscribed",
            "symbol": "BTC-USDT",
            "account": 2,
            "seq": 1,
        }
        order(client, account=3, side="sell", price="200", quantity="1")  # not ours
        order(client, account=1, side="buy", price="100", quantity="0.4")
        fill = maker.receive_json()

    del fill["ts"]
    assert fill == {
        "type": "fill",
        "symbol": "BTC-USDT",
        "account": 2,
        "seq": 3,
        "trade_id": 1,
        "order_id": 1,
        "side": "sell",
        "liquidity": "maker",
        "price": "100.00",
        "qty": "0.400",
        "remaining": "0.600",
    }


def test_the_account_feed_reports_a_triggered_stop(client: TestClient) -> None:
    order(client, account=1, side="buy", price="101", quantity="1", stop_price="100")
    order(client, account=2, side="sell", price="100", quantity="1")
    with client.websocket_connect(FEED.format(1)) as ws:
        ws.receive_json()
        order(client, account=3, side="buy", price="100", quantity="1")
        message = ws.receive_json()

    assert (message["type"], message["order_id"], message["seq"]) == ("order_triggered", 1, 3)


ORDERS = "/markets/BTC-USDT/orders"


def status_of(client: TestClient, order_id: int, account: int = 1) -> dict[str, object]:
    response = client.get(f"{ORDERS}/{order_id}", params={"account": account})
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


def test_open_orders_include_parked_stops_and_only_that_account(client: TestClient) -> None:
    order(client, side="buy", price="90", quantity="2")
    order(client, account=2, side="buy", price="91", quantity="1")
    order(client, side="sell", type="market", quantity="1", stop_price="50")

    body = client.get(ORDERS, params={"account": 1}).json()

    assert body == {
        "symbol": "BTC-USDT",
        "seq": 3,
        "orders": [
            {
                "order_id": 1,
                "status": "resting",
                "side": "buy",
                "price": "90.00",
                "stop_price": None,
                "quantity": "2.000",
            },
            {
                "order_id": 3,
                "status": "pending",
                "side": "sell",
                "price": None,
                "stop_price": "50.00",
                "quantity": "1.000",
            },
        ],
    }


def test_status_follows_an_order_until_it_is_closed(client: TestClient) -> None:
    order(client, side="buy", price="90", quantity="2")  # 1
    order(client, account=2, side="sell", price="90", quantity="0.5")  # 2: fills at once
    assert status_of(client, 1)["status"] == "resting"
    assert status_of(client, 1)["quantity"] == "1.500"
    assert status_of(client, 2, account=2)["status"] == "filled"

    client.delete(f"{ORDERS}/1", params={"account": 1})
    client.delete(f"{ORDERS}/1", params={"account": 1})  # rejected: must not overwrite
    cancelled = status_of(client, 1)
    assert (cancelled["status"], cancelled["quantity"]) == ("cancelled", "1.500")

    order(client, side="buy", price="90", quantity="1", time_in_force="fok")  # 5
    assert status_of(client, 5)["status"] == "rejected"


def test_another_accounts_order_looks_unknown(client: TestClient) -> None:
    order(client, side="buy", price="90", quantity="2")
    order(client, side="buy", price="90", quantity="1", time_in_force="fok")

    for order_id in (1, 2, 99):
        assert client.get(f"{ORDERS}/{order_id}", params={"account": 2}).status_code == 404


def test_open_orders_survive_a_restart(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, account_api=True))) as first:
        order(first, side="buy", price="90", quantity="2")
    with TestClient(create_app(settings(tmp_path, account_api=True))) as second:
        assert status_of(second, 1)["status"] == "resting"


def test_order_queries_are_off_by_default(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path))) as c:
        order(c, side="buy", price="90", quantity="2")
        assert c.get(ORDERS, params={"account": 1}).status_code in {404, 405}
        assert c.get(f"{ORDERS}/1", params={"account": 1}).status_code in {404, 405}
