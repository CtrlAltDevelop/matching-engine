"""Stopping the gateway when one of its markets cannot stop cleanly."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_gateway import order, settings

from matching_engine.gateway import create_app
from matching_engine.journal import Journal


def test_one_market_failing_to_stop_does_not_cost_the_others_their_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = Journal.checkpoint

    def failing(self: Journal, blob: bytes, seq: int) -> None:
        if self.root.name == "BTC-USDT":
            raise OSError(28, "No space left on device")
        checkpoint(self, blob, seq)

    client = TestClient(create_app(settings(tmp_path)))
    client.__enter__()
    order(client, side="buy", price="1", quantity="1")
    body = {"account": 1, "side": "buy", "price": "1", "quantity": "1"}
    client.post("/markets/ETH-USDT/orders", json=body)
    monkeypatch.setattr(Journal, "checkpoint", failing)
    with pytest.raises(OSError, match="No space"):
        client.__exit__()

    assert list((tmp_path / "ETH-USDT" / "snapshots").glob("*.snap"))
    monkeypatch.undo()
    with TestClient(create_app(settings(tmp_path))) as again:  # nothing lost, nothing locked
        assert [m["last_seq"] for m in again.get("/markets").json()] == [1, 1]
