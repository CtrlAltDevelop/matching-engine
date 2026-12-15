"""Client order ids: a retry after a timeout must not place a second order."""

from __future__ import annotations

from pathlib import Path

import msgspec
import pytest
from fastapi.testclient import TestClient
from helpers import Submit, limit
from test_gateway import order, settings

from matching_engine import engine as engine_module
from matching_engine.domain import NewOrder, SequencedCommand, Side
from matching_engine.engine import MatchingEngine
from matching_engine.events import OrderRejected, RejectReason
from matching_engine.gateway import create_app
from matching_engine.snapshot import encode_snapshot, read_snapshot
from matching_engine.wal import decode, encode


def with_id(order_id: int, client_order_id: str, *, account: int = 1) -> NewOrder:
    base = limit(order_id, Side.BUY, 100, 5, account=account)
    return msgspec.structs.replace(base, client_order_id=client_order_id)


@pytest.mark.parametrize("stop_price", [0, 90])
def test_the_wal_keeps_the_client_order_id(stop_price: int) -> None:
    command = msgspec.structs.replace(with_id(1, "x" * 36), stop_price=stop_price)
    sc = SequencedCommand(1, 10, command)

    assert decode(encode(sc)[8:]) == sc


def test_an_oversized_client_order_id_is_never_written() -> None:
    with pytest.raises(ValueError, match="client_order_id"):
        encode(SequencedCommand(1, 10, with_id(1, "x" * 37)))


def test_the_engine_rejects_a_repeat_per_account(engine: MatchingEngine, submit: Submit) -> None:
    submit(with_id(1, "a"))

    repeat = submit(with_id(2, "a"))
    other_account = submit(with_id(3, "a", account=2))

    assert repeat == [OrderRejected(2, 2000, 2, 1, RejectReason.DUPLICATE_CLIENT_ORDER_ID)]
    assert not isinstance(other_account[0], OrderRejected)
    assert len(engine.book) == 2


def test_only_the_newest_ids_are_remembered(
    submit: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine_module, "CLIENT_ID_WINDOW", 2)
    for i, cid in enumerate("abc", start=1):
        submit(with_id(i, cid))

    assert not isinstance(submit(with_id(4, "a"))[0], OrderRejected), "evicted"
    assert isinstance(submit(with_id(5, "c"))[0], OrderRejected)


def test_a_snapshot_keeps_the_ids(engine: MatchingEngine, submit: Submit, tmp_path: Path) -> None:
    submit(with_id(1, "a"))
    path = tmp_path / "s.snap"
    path.write_bytes(encode_snapshot(engine, 1000))

    restored, _ = read_snapshot(path)

    assert restored.client_orders == engine.client_orders
    assert restored.state_hash() == engine.state_hash()


def test_a_retry_returns_the_original_answer_even_after_a_restart(tmp_path: Path) -> None:
    body = {"side": "buy", "price": "100", "quantity": "1", "client_order_id": "retry-me"}
    with TestClient(create_app(settings(tmp_path))) as first:
        order(first, account=2, side="sell", price="100", quantity="0.4")
        original = order(first, **body).json()
        repeat = order(first, **body).json()
    with TestClient(create_app(settings(tmp_path))) as second:
        later = order(second, **body).json()
        depth = second.get("/markets/BTC-USDT/depth").json()

    assert original["duplicate"] is False
    assert original["status"] == "partially_filled"
    assert repeat == later == {**original, "duplicate": True}
    assert depth["bids"] == [["100.00", "0.600", 1]], "one order, not three"


@pytest.mark.parametrize("bad", ["", "x" * 37, "no spaces", "é"])
def test_a_malformed_client_order_id_is_a_422(tmp_path: Path, bad: str) -> None:
    with TestClient(create_app(settings(tmp_path))) as c:
        response = order(c, side="buy", price="1", quantity="1", client_order_id=bad)

    assert response.status_code == 422


@pytest.mark.parametrize(
    "guess",
    [{"price": "1"}, {"side": "sell"}, {"quantity": "2"}, {"post_only": True}],
)
def test_a_reused_id_with_a_different_order_reveals_nothing(
    tmp_path: Path, guess: dict[str, object]
) -> None:
    body = {"side": "buy", "price": "100", "quantity": "1", "client_order_id": "1"}
    with TestClient(create_app(settings(tmp_path))) as c:
        original = order(c, **body).json()
        other = order(c, **{**body, **guess}).json()

    assert (other["status"], other["duplicate"]) == ("rejected", False)
    assert other["order_id"] != original["order_id"]
    assert [e["reason"] for e in other["events"]] == ["duplicate_client_order_id"]
