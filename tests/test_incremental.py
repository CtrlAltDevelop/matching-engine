"""The opt-in incremental L2 feed."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_gateway import order, settings

from matching_engine.gateway import create_app

FEED = "/markets/BTC-USDT/ws?feed=incremental"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path, depth_levels=2))) as c:
        yield c


def apply(book: dict[str, dict[str, list[Any]]], message: dict[str, Any]) -> None:
    for side in ("bids", "asks"):
        for price, qty, orders in message[side]:
            if orders:
                book[side][price] = [price, qty, orders]
            else:
                del book[side][price]


def view(book: dict[str, dict[str, list[Any]]]) -> dict[str, list[list[Any]]]:
    return {
        side: sorted(levels.values(), key=lambda lvl: float(lvl[0]), reverse=side == "bids")
        for side, levels in book.items()
    }


def test_applying_the_updates_rebuilds_the_depth(client: TestClient) -> None:
    order(client, side="buy", price="99", quantity="1")
    with client.websocket_connect(FEED) as ws:
        snapshot = ws.receive_json()
        order(client, side="buy", price="100", quantity="1")  # new best level
        order(client, side="buy", price="101", quantity="1")  # pushes 99 out of the top 2
        order(client, account=2, side="sell", price="101", quantity="1")  # 99 comes back
        messages = [ws.receive_json() for _ in range(4)]
    depth = client.get("/markets/BTC-USDT/depth", params={"levels": 2}).json()

    assert (snapshot["type"], snapshot["seq"]) == ("l2_snapshot", 1)
    assert snapshot["bids"] == [["99.00", "1.000", 1]]
    assert [m["type"] for m in messages] == ["l2_update", "l2_update", "trade", "l2_update"]
    assert [m["feed_seq"] for m in messages] == [snapshot["feed_seq"] + i for i in range(1, 5)]
    assert ["99.00", "0.000", 0] in messages[1]["bids"]
    book: dict[str, dict[str, list[Any]]] = {"bids": {}, "asks": {}}
    for message in (snapshot, *messages):
        if message["type"] != "trade":
            apply(book, message)
    assert view(book) == {"bids": depth["bids"], "asks": depth["asks"]}


def test_an_unchanged_book_sends_nothing_and_a_late_joiner_starts_current(
    client: TestClient,
) -> None:
    with client.websocket_connect(FEED) as first:
        first.receive_json()
        client.delete("/markets/BTC-USDT/orders/99", params={"account": 1})  # changes nothing
        order(client, side="buy", price="99", quantity="1")
        update = first.receive_json()
        with client.websocket_connect(FEED) as second:
            snapshot = second.receive_json()
            order(client, side="buy", price="99", quantity="1")
            next_first, next_second = first.receive_json(), second.receive_json()

    assert (update["seq"], update["feed_seq"]) == (2, 1)
    assert snapshot["feed_seq"] == 1
    assert snapshot["bids"] == [["99.00", "1.000", 1]]
    assert next_first == next_second
    assert next_first["feed_seq"] == 2


def test_an_unknown_feed_is_refused(client: TestClient) -> None:
    with (
        pytest.raises(WebSocketDisconnect) as refused,
        client.websocket_connect("/markets/BTC-USDT/ws?feed=l3") as ws,
    ):
        ws.receive_json()

    assert refused.value.code == 1008
