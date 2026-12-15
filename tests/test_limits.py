"""Gateway price bands and maximum order size."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_gateway import order, settings

from matching_engine.gateway import Settings, create_app


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    limits = settings(tmp_path, price_band_pct=Decimal(10), max_order_qty={"BTC-USDT": Decimal(5)})
    with TestClient(create_app(limits)) as c:
        yield c


def trade_at_100(client: TestClient) -> None:
    order(client, account=8, side="sell", price="100", quantity="1")
    order(client, account=9, side="buy", price="100", quantity="1")


def test_limits_are_off_by_default_and_read_from_the_environment() -> None:
    assert Settings.from_env({}).price_band_pct is None
    assert Settings.from_env({}).max_order_qty == {}
    parsed = Settings.from_env(
        {"ME_PRICE_BAND_PCT": "2.5", "ME_MAX_ORDER_QTY": "BTC-USDT:10, ETH-USDT:100"}
    )
    assert parsed.price_band_pct == Decimal("2.5")
    assert parsed.max_order_qty == {"BTC-USDT": Decimal(10), "ETH-USDT": Decimal(100)}


@pytest.mark.parametrize(
    "env",
    [
        {"ME_PRICE_BAND_PCT": "0"},
        {"ME_PRICE_BAND_PCT": "NaN"},
        {"ME_PRICE_BAND_PCT": "ten"},
        {"ME_MAX_ORDER_QTY": "10"},
        {"ME_MAX_ORDER_QTY": "BTC-USDT:x"},
    ],
)
def test_a_bad_limit_stops_startup(env: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="ME_"):
        Settings.from_env(env)


@pytest.mark.parametrize("qty", [{"DOGE-USDT": Decimal(1)}, {"BTC-USDT": Decimal("0.0001")}])
def test_a_size_limit_that_cannot_apply_stops_startup(
    tmp_path: Path, qty: dict[str, Decimal]
) -> None:
    with (
        pytest.raises(ValueError, match="ME_MAX_ORDER_QTY"),
        TestClient(create_app(settings(tmp_path, max_order_qty=qty))),
    ):
        pass


def test_an_oversized_order_or_amend_is_refused(client: TestClient) -> None:
    assert order(client, side="buy", price="100", quantity="5.001").status_code == 422
    assert order(client, side="buy", price="100", quantity="5").status_code == 200
    amend = client.patch(
        "/markets/BTC-USDT/orders/1", params={"account": 1}, json={"price": "100", "quantity": "6"}
    )
    assert amend.status_code == 422


def test_a_price_outside_the_band_is_refused_once_there_is_a_trade(client: TestClient) -> None:
    assert order(client, account=3, side="buy", price="1", quantity="1").status_code == 200
    trade_at_100(client)

    assert order(client, side="buy", price="110", quantity="1").status_code == 200
    assert order(client, side="buy", price="110.01", quantity="1").status_code == 422
    assert order(client, side="sell", price="89.99", quantity="1").status_code == 422
    amend = client.patch(
        "/markets/BTC-USDT/orders/1", params={"account": 3}, json={"price": "50", "quantity": "1"}
    )
    assert amend.status_code == 422


def test_a_stop_limit_is_banded_around_its_stop_price(client: TestClient) -> None:
    trade_at_100(client)

    far = order(client, side="buy", price="201", quantity="1", stop_price="200")
    wild = order(client, side="buy", price="300", quantity="1", stop_price="200")

    assert (far.status_code, wild.status_code) == (200, 422)


def test_a_retry_is_answered_even_after_the_price_moved_away(client: TestClient) -> None:
    body = {"side": "buy", "price": "50", "quantity": "1", "client_order_id": "a"}
    order(client, **body)
    trade_at_100(client)

    assert order(client, **body).json()["duplicate"] is True


def test_an_order_can_be_shrunk_after_the_market_left_its_price_behind(
    client: TestClient,
) -> None:
    order(client, account=3, side="buy", price="50", quantity="2")
    trade_at_100(client)

    amend = client.patch(
        "/markets/BTC-USDT/orders/1", params={"account": 3}, json={"price": "50", "quantity": "1"}
    )

    assert amend.json()["status"] == "replaced"
