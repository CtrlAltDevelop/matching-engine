"""Order options, order checks, reductions, stop amends, batches, rates and the order socket."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_gateway import order, settings

from matching_engine.gateway import Settings, create_app, orders
from matching_engine.gateway.limits import RateLimiter
from matching_engine.gateway.schemas import DAY_NS

ORDERS = "/markets/BTC-USDT/orders"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path, account_api=True))) as c:
        yield c


def reject(body: dict[str, Any]) -> str | None:
    return next((e["reason"] for e in body["events"] if e["type"] == "order_rejected"), None)


# -- options --------------------------------------------------------------------


def test_order_options_reach_the_engine_and_the_answer(client: TestClient) -> None:
    order(client, account=2, side="sell", price="100", quantity="1")
    order(client, account=2, side="sell", price="101", quantity="1")

    too_much = order(client, side="buy", price="100", quantity="3", min_quantity="2").json()
    slid = order(
        client, side="buy", price="100", quantity="1", post_only=True, post_only_slide=True
    ).json()
    bounded = order(
        client, side="buy", type="market", quantity="5", max_slippage="0.50", account=3
    ).json()
    rest = order(client, side="buy", type="market_to_limit", quantity="2", account=3).json()

    assert reject(too_much) == "min_quantity_not_fillable"
    assert slid["events"][0]["price"] == "99.99"
    assert slid["events"][0]["post_only_slide"] is True
    assert (bounded["filled_quantity"], bounded["status"]) == ("1.000", "cancelled")
    assert bounded["events"][0]["max_slippage"] == "0.50"
    assert rest["status"] == "partially_filled"
    assert client.get("/markets").json()[0]["best_bid"] == "101.00"


def test_a_bracket_of_linked_orders(client: TestClient) -> None:
    order(client, account=2, side="buy", price="100", quantity="5")
    take = {"side": "sell", "price": "110", "quantity": "1", "oco_group": 9}
    stop = {"side": "sell", "type": "market", "quantity": "1", "stop_price": "95", "oco_group": 9}
    take_id, stop_id = (order(client, **leg).json()["order_id"] for leg in (take, stop))

    order(client, account=3, side="buy", price="110", quantity="1")

    state = client.get(f"{ORDERS}/{stop_id}", params={"account": 1}).json()
    assert state["status"] == "cancelled"
    assert client.get(f"{ORDERS}/{take_id}", params={"account": 1}).json()["status"] == "filled"


def test_an_if_touched_order_is_pending_until_the_price_gets_there(client: TestClient) -> None:
    order(client, account=2, side="buy", price="100", quantity="5")
    body = {"side": "sell", "type": "market", "quantity": "1", "stop_price": "110"}
    assert order(client, **body, if_touched=True).json()["status"] == "pending"

    order(client, account=2, side="sell", price="110", quantity="1")
    fired = order(client, account=3, side="buy", price="110", quantity="1").json()
    assert "order_triggered" in [e["type"] for e in fired["events"]]


def test_a_day_order_ends_at_midnight_utc(client: TestClient) -> None:
    body = order(client, side="buy", price="1", quantity="1", time_in_force="day").json()

    [accepted] = body["events"]
    assert accepted["tif"] == "gtc"
    assert accepted["expire_at"] % DAY_NS == 0
    assert 0 < accepted["expire_at"] - accepted["ts"] <= DAY_NS


@pytest.mark.parametrize(
    "body",
    [
        {"type": "market", "time_in_force": "day"},
        {"price": "1", "time_in_force": "day", "expire_at": 5},
        {"price": "1", "min_quantity": "0.0001"},
        {"type": "market_to_limit", "price": "1"},
        {"price": "1", "oco_group": 0},
        {"type": "market", "max_slippage": "0.001"},
    ],
)
def test_impossible_requests_never_reach_the_log(client: TestClient, body: dict[str, Any]) -> None:
    assert order(client, side="buy", quantity="1", **body).status_code == 422
    assert client.get("/markets").json()[0]["last_seq"] == 0


# -- checks ---------------------------------------------------------------------


def test_a_check_answers_without_placing(client: TestClient) -> None:
    order(client, account=2, side="sell", price="100", quantity="1")
    good = {"account": 1, "side": "buy", "price": "100", "quantity": "1"}

    assert client.post(f"{ORDERS}/check", json=good).json() == {"ok": True, "reason": None}
    assert client.post(f"{ORDERS}/check", json=good | {"post_only": True}).json() == {
        "ok": False,
        "reason": "post_only_would_cross",
    }
    assert client.post(f"{ORDERS}/check", json=good | {"price": "0.001"}).status_code == 422
    assert client.get("/markets").json()[0]["last_seq"] == 1


# -- changing orders ------------------------------------------------------------


def test_an_order_can_be_reduced_down_to_nothing(client: TestClient) -> None:
    oid = order(client, side="buy", price="1", quantity="3").json()["order_id"]
    url = f"{ORDERS}/{oid}/reduce"

    first = client.post(url, params={"account": 1}, json={"quantity": "1"}).json()
    last = client.post(url, params={"account": 1}, json={"quantity": "9"}).json()
    gone = client.post(url, params={"account": 1}, json={"quantity": "1"}).json()

    assert (first["status"], first["events"][0]["remaining"]) == ("reduced", "2.000")
    assert last["status"] == "cancelled"
    assert (gone["status"], reject(gone)) == ("rejected", "unknown_order")
    assert client.post(url, params={"account": 1}, json={"quantity": "0"}).status_code == 422


def test_a_stop_can_be_amended(client: TestClient) -> None:
    body = {"side": "sell", "type": "market", "quantity": "1", "stop_price": "95"}
    oid = order(client, **body).json()["order_id"]
    url = f"/markets/BTC-USDT/stops/{oid}"

    amended = client.patch(url, params={"account": 1}, json={"stop_price": "90"}).json()

    assert amended["status"] == "amended"
    assert amended["events"][0]["stop_price"] == "90.00"
    state = client.get(f"{ORDERS}/{oid}", params={"account": 1}).json()
    assert (state["stop_price"], state["quantity"]) == ("90.00", "1.000")
    assert client.patch(url, params={"account": 1}, json={}).status_code == 422
    other = client.patch(url, params={"account": 2}, json={"quantity": "1"}).json()
    assert (other["status"], reject(other)) == ("rejected", "not_order_owner")


def test_a_stop_amend_that_changes_nothing_is_refused(client: TestClient) -> None:
    oid = order(client, side="buy", type="market", quantity="1", stop_price="110").json()[
        "order_id"
    ]

    for body in ({}, {"price": None}):
        reply = client.patch(f"/markets/BTC-USDT/stops/{oid}", params={"account": 1}, json=body)
        assert reply.status_code == 422


def test_a_post_only_amend(client: TestClient) -> None:
    order(client, account=2, side="sell", price="100", quantity="1")
    oid = order(client, side="buy", price="90", quantity="1").json()["order_id"]
    body = {"price": "100", "quantity": "1", "post_only": True}

    refused = client.patch(f"{ORDERS}/{oid}", params={"account": 1}, json=body).json()

    assert (refused["status"], reject(refused)) == ("rejected", "post_only_would_cross")


def test_a_batch_of_cancels_reports_each_one(client: TestClient) -> None:
    ids = [order(client, side="buy", price="1", quantity="1").json()["order_id"] for _ in "ab"]
    items = [{"order_id": i, "account": 1} for i in [*ids, 99]]

    body = client.post("/markets/BTC-USDT/batch/cancel", json={"orders": items}).json()

    assert [r["status"] for r in body["results"]] == ["cancelled", "cancelled", "rejected"]
    assert client.post("/markets/BTC-USDT/batch/cancel", json={"orders": []}).status_code == 422


# -- rates ----------------------------------------------------------------------


def test_an_account_over_its_rate_is_told_when_to_come_back(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, rate_limit=2))) as c:
        replies = [order(c, side="buy", price="1", quantity="1") for _ in range(4)]
        assert [r.status_code for r in replies[:2]] == [200, 200]
        assert replies[-1].status_code == 429
        assert replies[-1].headers["retry-after"] == "1"
        assert order(c, account=2, side="buy", price="1", quantity="1").status_code == 200
        oid = replies[0].json()["order_id"]
        assert c.delete(f"{ORDERS}/{oid}", params={"account": 1}).status_code == 200, (
            "a cancel is always let through"
        )


def test_a_batch_turned_away_costs_no_account_its_rate(tmp_path: Path) -> None:
    new = {"side": "buy", "price": "1", "quantity": "1"}
    with TestClient(create_app(settings(tmp_path, rate_limit=2))) as c:
        flood = {"orders": [{"account": 2, **new}] * 50}  # passes, then owes 25 seconds
        assert c.post("/markets/BTC-USDT/batch/orders", json=flood).status_code == 200
        for _ in range(3):
            batch = {"orders": [{"account": a, **new} for a in (1, 2)]}
            assert c.post("/markets/BTC-USDT/batch/orders", json=batch).status_code == 429

        assert [order(c, account=1, **new).status_code for _ in range(2)] == [200, 200]


def test_the_rate_limiter_pays_back_over_time() -> None:
    now = [100.0]
    limiter = RateLimiter(10, clock=lambda: now[0])

    assert [limiter.wait(1, 1) for _ in range(10)] == [0] * 10
    assert 0 < limiter.wait(1, 1) <= 0.11
    now[0] += 0.5
    assert limiter.wait(1, 5) == 0
    assert limiter.wait(1, 1) > 0
    now[0] += 2
    assert limiter.wait(1, 100) == 0, "a big batch passes once nothing is owed"
    assert limiter.wait(1, 1) > 8


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ME_QUEUE_MAX", "0"),
        ("ME_BATCH_MAX", "0"),
        ("ME_SNAPSHOT_EVERY", "-1"),
        ("ME_DEPTH_LEVELS", "0"),
        ("ME_SUBSCRIBER_QUEUE", "0"),
        ("ME_RATE_LIMIT", "-1"),
        ("ME_MARKETS", "A:1:1,A:0.1:1"),
        ("ME_MARKETS", "A:inf:1"),
        ("ME_MARKETS", "A:1:nan"),
    ],
)
def test_a_setting_that_cannot_work_stops_startup(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=r"ME_|invalid market spec"):
        Settings.from_env({name: value})


# -- the order socket -----------------------------------------------------------

WS = "/markets/BTC-USDT/orders/ws"
NEW = {"account": 1, "side": "buy", "price": "1", "quantity": "1"}


def test_orders_over_a_socket_get_the_answers_rest_gives(client: TestClient) -> None:
    with client.websocket_connect(WS) as ws:
        ws.send_json({"op": "place", "id": "a", "order": NEW})
        placed = ws.receive_json()
        oid = placed["result"]["order_id"]
        change = {"order_id": oid, "account": 1}
        ws.send_json({"op": "amend", "id": 2, **change, "price": "2", "quantity": "1"})
        amended = ws.receive_json()
        ws.send_json({"op": "cancel", "id": 3, **change})
        cancelled = ws.receive_json()

    assert (placed["id"], placed["status"], placed["result"]["status"]) == ("a", 200, "resting")
    assert (amended["id"], amended["result"]["status"]) == (2, "replaced")
    assert (cancelled["id"], cancelled["result"]["status"]) == (3, "cancelled")


def test_a_client_can_send_without_waiting(client: TestClient) -> None:
    with client.websocket_connect(WS) as ws:
        for i in range(250):  # more than may be in flight at once
            ws.send_json({"op": "place", "id": i, "order": NEW})
        replies = {r["id"]: r["result"]["order_id"] for r in (ws.receive_json() for _ in "x" * 250)}

    assert [replies[i] for i in range(250)] == list(range(1, 251)), "sequenced as sent"


@pytest.mark.parametrize(
    ("message", "status", "echoed"),
    [
        ('{"op": "place", "id": 7, "order": {}}', 422, 7),
        ('{"op": "fly", "id": "x"}', 422, "x"),
        ("not json", 422, None),
        ("[1]", 422, None),
        (
            '{"op": "place", "id": 8, "order": {"account": 1, "side": "buy", "price": "0.001",'
            ' "quantity": "1"}}',
            422,
            8,
        ),
    ],
)
def test_a_bad_message_is_answered_and_the_socket_stays(
    client: TestClient, message: str, status: int, echoed: object
) -> None:
    with client.websocket_connect(WS) as ws:
        ws.send_text(message)
        reply = ws.receive_json()
        ws.send_json({"op": "place", "id": 1, "order": NEW})
        assert ws.receive_json()["status"] == 200

    assert (reply["status"], reply["id"]) == (status, echoed)
    assert reply["error"]


def test_a_fault_is_answered_and_the_socket_stays(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> None:
        raise RuntimeError("secret detail")

    with client.websocket_connect(WS) as ws:
        with monkeypatch.context() as patched:
            patched.setattr(orders, "cancel", broken)
            ws.send_json({"op": "cancel", "id": 5, "order_id": 1, "account": 1})
            reply = ws.receive_json()
        ws.send_json({"op": "place", "id": 6, "order": NEW})
        assert ws.receive_json()["status"] == 200

    assert reply == {"id": 5, "status": 500, "error": "internal error"}


def test_the_order_socket_refuses_binary_and_unknown_markets(client: TestClient) -> None:
    with client.websocket_connect(WS) as ws:
        ws.send_bytes(b"\x00")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1003
    with (
        pytest.raises(WebSocketDisconnect) as refused,
        client.websocket_connect("/markets/NOPE/orders/ws") as ws,
    ):
        ws.receive_json()
    assert refused.value.code == 1008


def test_what_was_sent_before_leaving_still_counts(client: TestClient) -> None:
    with client.websocket_connect(WS) as ws:
        for i in range(20):
            ws.send_json({"op": "place", "id": i, "order": NEW})

    assert client.get("/markets").json()[0]["last_seq"] == 20
