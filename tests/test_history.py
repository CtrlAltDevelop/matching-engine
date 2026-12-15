"""Recent public trades and candles."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from test_gateway import order, settings

from matching_engine.domain import Side
from matching_engine.events import Trade
from matching_engine.gateway import create_app
from matching_engine.gateway.history import Candle, TradeHistory

MINUTE = 60 * 10**9


def trade(trade_id: int, minute: float, price: int, qty: int) -> Trade:
    ts = int(minute * MINUTE)
    return Trade(trade_id, ts, trade_id, price, qty, Side.BUY, 1, 1, 2, 2, 0, 0)


def test_candles_group_trades_by_interval() -> None:
    history = TradeHistory()
    history.record(
        [trade(1, 0.1, 100, 2), trade(2, 0.9, 120, 1), trade(3, 0.95, 90, 1), trade(4, 7, 95, 5)]
    )

    one = history.candles(MINUTE, limit=10)
    five = history.candles(5 * MINUTE, limit=10)
    hour = history.candles(60 * MINUTE, limit=10)

    assert one == [
        Candle(0, 100, 120, 90, 90, 4, 3),
        Candle(7 * MINUTE, 95, 95, 95, 95, 5, 1),
    ], "a minute without trades has no candle"
    assert [c.start for c in five] == [0, 5 * MINUTE]
    assert hour == [Candle(0, 100, 120, 90, 95, 9, 4)]
    assert history.candles(MINUTE, limit=1) == one[-1:]


def test_history_is_bounded() -> None:
    history = TradeHistory(trades_kept=2, minutes_kept=2)
    history.record([trade(i, i, 100 + i, 1) for i in range(1, 5)])

    assert [t.trade_id for t in history.recent(10)] == [3, 4]
    assert [t.trade_id for t in history.recent(1)] == [4]
    assert len(history.candles(MINUTE, limit=10)) == 2


def test_the_routes_render_decimals_and_no_accounts(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path))) as c:
        order(c, account=2, side="sell", price="100", quantity="2")
        order(c, side="buy", price="100", quantity="0.5")
        order(c, side="buy", price="100", quantity="1")
        trades = c.get("/markets/BTC-USDT/trades").json()
        candles = c.get("/markets/BTC-USDT/candles", params={"interval": "1d"}).json()
        bad = c.get("/markets/BTC-USDT/candles", params={"interval": "2m"})

    assert [(t["trade_id"], t["price"], t["qty"]) for t in trades["trades"]] == [
        (1, "100.00", "0.500"),
        (2, "100.00", "1.000"),
    ]
    assert set(trades["trades"][0]) == {"trade_id", "seq", "ts", "price", "qty", "taker_side"}
    (candle,) = candles["candles"]
    assert candle["start_ts"] % (24 * 60 * MINUTE) == 0
    assert (candle["open"], candle["close"], candle["volume"], candle["trades"]) == (
        "100.00",
        "100.00",
        "1.500",
        2,
    )
    assert bad.status_code == 422
