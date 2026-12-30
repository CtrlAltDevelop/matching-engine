"""The Prometheus text endpoint."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from test_gateway import order, settings

from matching_engine.gateway import create_app


def samples(text: str) -> dict[str, float]:
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    return {name: float(value) for name, value in (line.rsplit(" ", 1) for line in lines)}


def test_metrics_report_what_each_market_has_done(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path))) as c:
        order(c, account=2, side="sell", price="100", quantity="2")
        order(c, side="buy", price="100", quantity="1")
        order(c, side="buy", price="90", quantity="1", time_in_force="fok")
        order(c, side="buy", price="80", quantity="1", stop_price="500")
        with c.websocket_connect("/markets/BTC-USDT/ws") as ws:
            ws.receive_json()
            response = c.get("/metrics")

    assert response.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert response.text.endswith("\n")
    values = samples(response.text)
    btc = '{market="BTC-USDT"}'
    assert values[f"me_commands_total{btc}"] == 4
    assert values[f"me_trades_total{btc}"] == 1
    assert values[f"me_rejects_total{btc}"] == 1
    assert values[f"me_batches_total{btc}"] == 4
    assert values[f"me_last_seq{btc}"] == 4
    assert values[f"me_resting_orders{btc}"] == 1
    assert values[f"me_parked_stops{btc}"] == 1
    assert values[f"me_queue_depth{btc}"] == 0
    assert values[f"me_subscribers{btc}"] == 1
    assert values[f"me_subscribers_dropped_total{btc}"] == 0
    assert values[f"me_market_failed{btc}"] == 0
    assert values['me_commands_total{market="ETH-USDT"}'] == 0
    assert values['me_commit_seconds_count{market="BTC-USDT"}'] == 4
    assert values['me_commit_seconds_bucket{market="BTC-USDT",le="+Inf"}'] == 4
    assert values['me_commit_seconds_sum{market="BTC-USDT"}'] > 0
    for name in {key.split("{")[0] for key in values}:
        if name.startswith("me_commit_seconds_"):
            continue  # a histogram declares its name once, for all of its series
        assert f"# HELP {name} " in response.text
        assert f"# TYPE {name} " in response.text
    assert "# TYPE me_commit_seconds histogram" in response.text
