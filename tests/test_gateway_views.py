"""Read-only routes and feeds: auctions, estimates, paging, fills, queues and drop copies."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_gateway import order, settings

from matching_engine.domain import Side
from matching_engine.events import Trade
from matching_engine.gateway import create_app
from matching_engine.gateway.history import MINUTE_NS, TradeHistory

TOKEN = "test-admin-token-0123456789"
AUTH = {"authorization": f"Bearer {TOKEN}"}
BTC = "/markets/BTC-USDT"
ADMIN = "/admin/markets/BTC-USDT"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path, account_api=True, admin_token=TOKEN))) as c:
        yield c


def get(client: TestClient, path: str, **params: Any) -> Any:
    response = client.get(f"{BTC}{path}", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def set_mode(client: TestClient, mode: str, **extra: Any) -> Any:
    return client.post(f"{ADMIN}/mode", json={"mode": mode, **extra}, headers=AUTH)


def trade(client: TestClient, price: str, quantity: str = "1") -> None:
    order(client, account=2, side="sell", price=price, quantity=quantity)
    order(client, account=1, side="buy", price=price, quantity=quantity)


def _print(trade_id: int, ts: int, price: int) -> Trade:
    return Trade(
        seq=trade_id,
        ts=ts,
        trade_id=trade_id,
        price=price,
        qty=1,
        taker_side=Side.BUY,
        maker_order_id=1,
        maker_account=1,
        taker_order_id=2,
        taker_account=2,
        maker_remaining=0,
        taker_remaining=0,
    )


# -- public views ---------------------------------------------------------------


def test_an_auction_shows_where_it_would_clear(client: TestClient) -> None:
    set_mode(client, "auction", reopen_after=3600)
    before = get(client, "/auction")
    order(client, account=1, side="buy", price="102", quantity="3")
    order(client, account=2, side="sell", price="100", quantity="2")

    body = get(client, "/auction")

    assert (before["indicative_price"], before["indicative_volume"]) == (None, "0.000")
    assert (body["mode"], body["indicative_volume"]) == ("auction", "2.000")
    assert (body["imbalance_side"], body["imbalance"]) == ("buy", "1.000")
    assert body["reopens_at"] > 0
    set_mode(client, "open")
    [printed] = get(client, "/trades")["trades"]
    assert (printed["price"], printed["qty"]) == (body["indicative_price"], "2.000")


def test_an_estimate_is_what_the_market_order_then_costs(client: TestClient) -> None:
    order(client, account=2, side="sell", price="100", quantity="1")
    order(client, account=2, side="sell", price="103", quantity="5")

    body = get(client, "/estimate", side="buy", quantity="3")

    assert body["complete"] is True
    assert (body["filled_quantity"], body["worst_price"]) == ("3.000", "103.00")
    assert float(body["average_price"]) == 102.0
    assert float(body["notional"]) == 306.0
    thin = get(client, "/estimate", side="buy", quantity="50")
    assert (thin["complete"], thin["filled_quantity"]) == (False, "6.000")
    empty = get(client, "/estimate", side="sell", quantity="1")
    assert (empty["average_price"], empty["worst_price"]) == (None, None)
    bad = client.get(f"{BTC}/estimate", params={"side": "buy", "quantity": "0"})
    assert bad.status_code == 422


def test_depth_can_be_grouped_without_improving_any_price(client: TestClient) -> None:
    for side, price in [("buy", "99.10"), ("buy", "99.90"), ("sell", "100.10"), ("sell", "101")]:
        order(client, side=side, price=price, quantity="1")

    body = get(client, "/depth", group="1")

    assert body["bids"] == [["99.00", "2.000", 2]]
    assert body["asks"] == [["101.00", "2.000", 2]]
    assert client.get(f"{BTC}/depth", params={"group": "0.001"}).status_code == 422
    assert client.get(f"{BTC}/depth", params={"group": "0"}).status_code == 422


def test_trades_can_be_paged_both_ways(client: TestClient) -> None:
    for _ in range(7):
        trade(client, "100")

    def ids(**params: int) -> list[int]:
        return [t["trade_id"] for t in get(client, "/trades", **params)["trades"]]

    assert ids(limit=3) == [5, 6, 7]
    assert ids(limit=3, before=5) == [2, 3, 4]
    assert ids(limit=3, after=0) == [1, 2, 3]
    assert ids(limit=3, after=5) == [6, 7]
    assert ids(after=7) == ids(before=1) == []
    assert ids(after=2, before=5) == [3, 4]


def test_paging_works_once_old_trades_have_been_dropped() -> None:
    history = TradeHistory(trades_kept=5)
    history.record(_print(i, 0, 1) for i in range(1, 21))

    assert [t.trade_id for t in history.recent(3, after=4)] == [16, 17, 18]
    assert history.recent(3, before=10) == []


def test_candles_can_be_bounded_in_time() -> None:
    history = TradeHistory()
    history.record(_print(i, i * MINUTE_NS, 100 + i) for i in range(1, 11))

    def starts(width: int, *bounds: int) -> list[int]:
        found = history.candles(width * MINUTE_NS, 100, *(b * MINUTE_NS for b in bounds))
        return [c.start // MINUTE_NS for c in found]

    assert starts(1, 3, 6) == [3, 4, 5]
    assert starts(5, 5, 10) == [5]
    assert starts(5) == [0, 5, 10]
    whole = history.candles(5 * MINUTE_NS, 100, 5 * MINUTE_NS, 10 * MINUTE_NS)
    assert whole[0].trades == 5, "a candle is never cut short by the range"


def test_the_candle_route_takes_a_range(client: TestClient) -> None:
    trade(client, "100")
    [candle] = get(client, "/candles")["candles"]
    start = candle["start_ts"]

    assert get(client, "/candles", start=start)["candles"] == [candle]
    assert get(client, "/candles", start=start + 1)["candles"] == []
    assert get(client, "/candles", end=start)["candles"] == []


# -- account views --------------------------------------------------------------


def test_an_account_sees_its_own_fills(client: TestClient) -> None:
    trade(client, "100")
    order(client, account=3, side="sell", price="101", quantity="1")
    order(client, account=2, side="buy", price="101", quantity="1")

    mine = get(client, "/fills", account=2)["fills"]

    assert [(f["trade_id"], f["side"], f["liquidity"], f["price"]) for f in mine] == [
        (1, "sell", "maker", "100.00"),
        (2, "buy", "taker", "101.00"),
    ]
    assert [f["trade_id"] for f in get(client, "/fills", account=2, after=1)["fills"]] == [2]
    assert [f["trade_id"] for f in get(client, "/fills", account=2, limit=1)["fills"]] == [2]
    older = get(client, "/fills", account=1, limit=1)["fills"]
    assert [f["trade_id"] for f in older] == [1], "others' trades do not count towards the limit"
    assert get(client, "/fills", account=9)["fills"] == []


def test_a_self_trade_is_two_fills(client: TestClient) -> None:
    for side in ("buy", "sell"):
        order(client, side=side, price="1", quantity="1", self_trade_prevention="none")

    fills = get(client, "/fills", account=1)["fills"]
    assert [(f["order_id"], f["liquidity"]) for f in fills] == [(1, "maker"), (2, "taker")]


def test_queue_position_moves_up_as_orders_ahead_go(client: TestClient) -> None:
    order(client, account=2, side="buy", price="100", quantity="2")
    order(client, account=3, side="buy", price="100", quantity="3")
    oid = order(client, side="buy", price="100", quantity="1").json()["order_id"]

    first = get(client, f"/orders/{oid}/queue", account=1)
    order(client, account=4, side="sell", price="100", quantity="2.5")
    then = get(client, f"/orders/{oid}/queue", account=1)

    assert (first["orders_ahead"], first["quantity_ahead"]) == (2, "5.000")
    assert (then["orders_ahead"], then["quantity_ahead"]) == (1, "2.500")
    for account, missing in ((2, oid), (1, 99)):
        url = f"{BTC}/orders/{missing}/queue"
        assert client.get(url, params={"account": account}).status_code == 404


def test_an_order_can_be_looked_up_by_client_id(client: TestClient) -> None:
    placed = order(client, side="buy", price="1", quantity="1", client_order_id="mine").json()

    found = get(client, "/client-orders/mine", account=1)

    assert (found["order_id"], found["status"]) == (placed["order_id"], "resting")
    url = f"{BTC}/client-orders/mine"
    assert client.get(url, params={"account": 2}).status_code == 404


def test_a_mass_cancel_can_be_filtered(client: TestClient) -> None:
    for side, price in [("buy", "90"), ("buy", "95"), ("sell", "105")]:
        order(client, side=side, price=price, quantity="1")

    gone = client.delete(f"{BTC}/orders", params={"account": 1, "side": "buy", "min_price": "95"})
    bad = client.delete(f"{BTC}/orders", params={"account": 1, "min_price": "0.001"})

    upside_down = client.delete(
        f"{BTC}/orders", params={"account": 1, "min_price": "105", "max_price": "90"}
    )

    assert gone.json()["cancelled"] == [2]
    assert bad.status_code == 422
    assert upside_down.status_code == 422, "not a 200 that cancelled nothing"
    left = get(client, "/orders", account=1)["orders"]
    assert [o["order_id"] for o in left] == [1, 3]


def test_the_cancel_timer_route(client: TestClient) -> None:
    order(client, side="buy", price="1", quantity="1")
    url = f"{BTC}/cancel-after"

    armed = client.post(url, params={"account": 1}, json={"seconds": 1}).json()
    off = client.post(url, params={"account": 1}, json={"seconds": 0}).json()
    assert armed["deadline"] > 0
    assert off["deadline"] is None
    with client.websocket_connect(f"{BTC}/accounts/1/ws?events=all") as ws:
        ws.receive_json()
        client.post(url, params={"account": 1}, json={"seconds": 1})
        messages = [ws.receive_json() for _ in range(2)]

    assert [m["type"] for m in messages] == ["cancel_timer_set", "order_cancelled"]
    assert messages[1]["reason"] == "timer"


# -- feeds ----------------------------------------------------------------------


def test_the_trade_feed_carries_only_trades(client: TestClient) -> None:
    with client.websocket_connect(f"{BTC}/ws?feed=trades") as ws:
        assert ws.receive_json()["type"] == "subscribed"
        trade(client, "100")
        trade(client, "101")
        messages = [ws.receive_json() for _ in range(2)]

    assert [(m["type"], m["price"]) for m in messages] == [("trade", "100.00"), ("trade", "101.00")]
    assert "maker_account" not in messages[0]


def test_the_bbo_feed_speaks_only_when_the_touch_changes(client: TestClient) -> None:
    order(client, side="buy", price="100", quantity="1")
    with client.websocket_connect(f"{BTC}/ws?feed=bbo") as ws:
        first = ws.receive_json()
        order(client, side="buy", price="99", quantity="1")  # behind the touch
        order(client, side="sell", price="101", quantity="2")
        second = ws.receive_json()

    assert (first["type"], first["bid"], first["ask"]) == ("bbo", ["100.00", "1.000", 1], None)
    assert (second["seq"], second["ask"]) == (3, ["101.00", "2.000", 1])


def test_an_account_can_follow_everything_about_its_orders(client: TestClient) -> None:
    with (
        client.websocket_connect(f"{BTC}/accounts/1/ws?events=all") as everything,
        client.websocket_connect(f"{BTC}/accounts/1/ws") as fills,
    ):
        everything.receive_json()
        fills.receive_json()
        oid = order(client, side="buy", price="100", quantity="2").json()["order_id"]
        order(client, account=2, side="sell", price="100", quantity="1")
        client.delete(f"{BTC}/orders/{oid}", params={"account": 1})
        seen = [everything.receive_json() for _ in range(3)]
        trade_only = fills.receive_json()

    assert [m["type"] for m in seen] == ["order_accepted", trade_only["type"], "order_cancelled"]
    assert seen[2]["reason"] == "user"
    assert {m["symbol"] for m in seen} == {"BTC-USDT"}


def test_the_drop_copy_carries_every_event_and_needs_the_token(client: TestClient) -> None:
    for headers in ({}, {"authorization": "Bearer wrong"}):
        with (
            pytest.raises(WebSocketDisconnect) as refused,
            client.websocket_connect(f"{ADMIN}/events", headers=headers) as ws,
        ):
            ws.receive_json()
        assert refused.value.code == 1008
    with client.websocket_connect(f"{ADMIN}/events", headers=AUTH) as ws:
        ws.receive_json()
        trade(client, "100")
        set_mode(client, "halted")
        messages = [ws.receive_json() for _ in range(4)]

    assert [m["type"] for m in messages] == [
        "order_accepted",
        "order_accepted",
        "trade",
        "mode_changed",
    ]
    assert (messages[2]["maker_account"], messages[2]["taker_account"]) == (2, 1)


# -- operators ------------------------------------------------------------------


def test_every_operator_route_needs_the_token(client: TestClient) -> None:
    for method, path in [
        ("GET", "/controls"),
        ("PUT", "/rules"),
        ("DELETE", "/orders"),
        ("PUT", "/blocks/1"),
        ("DELETE", "/blocks/1"),
    ]:
        assert client.request(method, f"{ADMIN}{path}", json={}).status_code == 401


def test_rules_can_be_set_read_and_cleared(client: TestClient) -> None:
    rules = {
        "max_open_orders": 5,
        "min_price": "10.00",
        "max_price": "200.00",
        "breaker": {"percent": "5", "window_seconds": 60, "mode": "auction", "pause_seconds": 30},
    }
    body = client.put(f"{ADMIN}/rules", json=rules, headers=AUTH).json()
    assert body["rules"] == rules
    assert client.get(f"{ADMIN}/controls", headers=AUTH).json()["rules"] == rules
    assert reject_reason(order(client, side="buy", price="9", quantity="1").json()) == (
        "price_outside_limits"
    )
    assert client.put(f"{ADMIN}/rules", json={}, headers=AUTH).json()["rules"] == {}
    assert order(client, side="buy", price="9", quantity="1").json()["status"] == "resting"
    for bad in ({"min_price": "5", "max_price": "1"}, {"breaker": {"percent": "0.001"}}):
        assert client.put(f"{ADMIN}/rules", json=bad, headers=AUTH).status_code == 422


def reject_reason(body: dict[str, Any]) -> Any:
    return body["events"][0].get("reason")


def test_the_breaker_pauses_the_market_and_it_reopens_by_itself(client: TestClient) -> None:
    breaker = {"percent": "5", "window_seconds": 3600, "pause_seconds": 1}
    client.put(f"{ADMIN}/rules", json={"breaker": breaker}, headers=AUTH)
    trade(client, "100")
    with client.websocket_connect(f"{ADMIN}/events", headers=AUTH) as ws:
        ws.receive_json()
        trade(client, "110")
        assert client.get("/markets").json()[0]["mode"] == "halted"
        modes = [m["mode"] for m in (ws.receive_json() for _ in range(5)) if "mode" in m]

    assert modes == ["halted", "open"]


def test_blocking_an_account_and_letting_it_back(client: TestClient) -> None:
    order(client, side="buy", price="1", quantity="1")

    blocked = client.put(f"{ADMIN}/blocks/1", headers=AUTH).json()

    assert (blocked["blocked"], blocked["cancelled"]) == (True, [1])
    assert client.get(f"{ADMIN}/controls", headers=AUTH).json()["blocked_accounts"] == [1]
    refused = order(client, side="buy", price="1", quantity="1").json()
    assert reject_reason(refused) == "account_blocked"
    client.delete(f"{ADMIN}/blocks/1", headers=AUTH)
    assert order(client, side="buy", price="1", quantity="1").json()["status"] == "resting"


def test_a_purge_empties_the_market(client: TestClient) -> None:
    for account in (1, 2):
        order(client, account=account, side="buy", price="1", quantity="1")
    set_mode(client, "halted")

    assert client.delete(f"{ADMIN}/orders", headers=AUTH).json()["cancelled"] == 2
    assert get(client, "/depth")["bids"] == []


def test_a_timed_halt_reopens_and_an_open_market_takes_no_timer(client: TestClient) -> None:
    assert set_mode(client, "open", reopen_after=5).status_code == 422
    with client.websocket_connect(f"{ADMIN}/events", headers=AUTH) as ws:
        ws.receive_json()
        set_mode(client, "halted", reopen_after=1)
        assert client.get(f"{ADMIN}/controls", headers=AUTH).json()["reopens_at"] > 0
        assert [ws.receive_json()["mode"] for _ in range(2)] == ["halted", "open"]


def test_closing_an_auction_through_the_gateway_does_not_trade(client: TestClient) -> None:
    order(client, account=2, side="buy", price="100", quantity="5")
    order(client, account=3, side="sell", price="100", quantity="1")
    set_mode(client, "auction")
    order(client, side="sell", type="market", quantity="1", stop_price="100")

    set_mode(client, "halted")

    assert len(get(client, "/trades")["trades"]) == 1
