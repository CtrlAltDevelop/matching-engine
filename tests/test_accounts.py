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
