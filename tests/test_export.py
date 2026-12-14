"""``matching-engine export``: the log as JSON lines, without touching it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_recovery import FLOW, Market, reference

from matching_engine.cli import main
from matching_engine.domain import CancelAll, NewOrder, Side


def export(
    capsys: pytest.CaptureFixture[str], root: Path, *flags: str
) -> tuple[int, list[dict[str, Any]]]:
    code = main(["export", str(root), *flags])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_every_record_is_one_line_and_nothing_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    live = Market(tmp_path)
    live.run([NewOrder(1, 7, Side.BUY, 100, 5), CancelAll(7)])
    live.close()
    with next((tmp_path / "wal").glob("*.wal")).open("ab") as f:
        f.write(b"\x01\x02")  # a torn tail must be left in place
    before = files(tmp_path)

    code, lines = export(capsys, tmp_path)

    assert code == 0
    assert files(tmp_path) == before
    assert lines[0] == {
        "seq": 1,
        "ts": 1,
        "command": {
            "type": "new",
            "order_id": 1,
            "account": 7,
            "side": "buy",
            "price": 100,
            "qty": 5,
            "order_type": "limit",
            "tif": "gtc",
            "post_only": False,
            "stp": "cancel_taker",
            "stop_price": 0,
            "client_order_id": "",
        },
    }
    assert lines[1]["command"] == {"type": "cancel_all", "account": 7}
    assert len(lines) == 2


def test_events_are_replayed_and_from_seq_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    live = Market(tmp_path)
    live.run(FLOW[:300])
    live.close()

    _, lines = export(capsys, tmp_path, "--events", "--from-seq", "201")

    assert [line["seq"] for line in lines] == list(range(201, 301))
    trades = [e for line in lines for e in line["events"] if e["type"] == "trade"]
    assert trades[-1]["trade_id"] == reference(FLOW[:300]).next_trade_id - 1


def test_pruned_history_gets_events_from_the_oldest_snapshot_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    live = Market(tmp_path, keep_snapshots=1)
    for start in (0, 500, 1_000):
        live.run(FLOW[start : start + 500])
        live.checkpoint()
    live.run(FLOW[1_500:1_600])
    live.close()

    code, lines = export(capsys, tmp_path, "--events")

    assert code == 0
    assert [line["seq"] for line in lines] == list(range(1_501, 1_601))
    assert all("events" in line for line in lines)


def test_damage_and_a_missing_directory_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nope"
    assert export(capsys, missing)[0] == 1
    assert not missing.exists()

    (tmp_path / "wal").mkdir()
    (tmp_path / "wal" / f"{1:020d}.wal").write_bytes(b"garbage!garbage!")
    assert export(capsys, tmp_path)[0] == 1


def test_it_says_when_earlier_history_has_been_pruned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    live = Market(tmp_path)
    live.run(FLOW[:100])
    live.checkpoint()  # with a single snapshot, everything before it is pruned
    live.close()

    code, lines = export(capsys, tmp_path)

    assert (code, lines) == (0, [])
    assert "records before seq 101 have been pruned" in caplog.text
