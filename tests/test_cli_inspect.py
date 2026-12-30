"""``book``, ``trades`` and ``tail``: looking at a market's files without changing them."""

from __future__ import annotations

import csv
import io
import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from test_export import files
from test_recovery import FLOW, Market, reference

from matching_engine import cli
from matching_engine.domain import NewOrder, ReduceOrder, SequencedCommand, Side

type Capture = pytest.CaptureFixture[str]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    live = Market(tmp_path)
    live.journal.history_seconds = 3_600
    live.run(FLOW[:300])
    live.checkpoint()
    live.run(FLOW[300:500])
    live.close()
    return tmp_path


@pytest.mark.parametrize("seq", [None, 120, 400])
def test_book_shows_a_market_as_it_was(root: Path, capsys: Capture, seq: int | None) -> None:
    before = files(root)
    flags = [] if seq is None else ["--seq", str(seq)]

    assert cli.main(["book", str(root), "--levels", "3", *flags]) == 0

    body = json.loads(capsys.readouterr().out)
    expected = reference(FLOW[: seq or 500])
    assert (body["seq"], body["state_hash"]) == (seq or 500, expected.state_hash())
    assert body["bids"] == [[x.price, x.qty, x.orders] for x in expected.book.depth(3).bids]
    assert files(root) == before


def test_book_past_the_end_fails(root: Path, capsys: Capture) -> None:
    assert cli.main(["book", str(root), "--seq", "501"]) == 1
    assert "ends at seq 500" in capsys.readouterr().err


def test_trades_come_out_as_csv(tmp_path: Path, capsys: Capture) -> None:
    live = Market(tmp_path)
    live.run([NewOrder(1, 7, Side.SELL, 10_050, 5), NewOrder(2, 8, Side.BUY, 10_050, 2)])
    live.close()

    def rows(*flags: str) -> list[dict[str, str]]:
        assert cli.main(["trades", str(tmp_path), *flags]) == 0
        return list(csv.DictReader(io.StringIO(capsys.readouterr().out)))

    [raw] = rows()
    [decimal] = rows("--market", "BTC-USDT:0.01:0.001")

    assert (raw["price"], raw["qty"], raw["maker_account"]) == ("10050", "2", "7")
    assert (decimal["price"], decimal["qty"], decimal["maker_remaining"]) == (
        "100.50",
        "0.002",
        "0.003",
    )
    assert rows("--from-seq", "3") == []


@pytest.mark.parametrize("command", ["book", "trades"])
def test_a_missing_market_is_a_clean_failure(tmp_path: Path, capsys: Capture, command: str) -> None:
    assert cli.main([command, str(tmp_path / "nope"), *(["--seq", "1"] * (command == "book"))]) == 1
    assert "failed" in capsys.readouterr().err
    assert not (tmp_path / "nope").exists()


def test_tail_prints_what_a_running_market_writes(root: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-m", "matching_engine", "tail", str(root), "--from-seq=499", "--events"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        old = [json.loads(child.stdout.readline())["seq"] for _ in range(2)]
        live = Market(root)
        live.run([NewOrder(501, 1, Side.BUY, 1, 1)])
        new = json.loads(child.stdout.readline())
        live.close()
        if sys.platform != "win32":
            child.send_signal(signal.SIGINT)
            assert child.wait(timeout=10) == 0
    finally:
        child.kill()
        child.communicate()

    assert old == [499, 500]
    assert (new["seq"], new["command"]["type"]) == (501, "new")
    assert new["events"][0]["type"] == "order_accepted"


def test_new_commands_show_what_they_changed() -> None:
    line = json.loads(cli._line(SequencedCommand(1, 1, ReduceOrder(5, 1, 2)), None))

    assert line["command"] == {"type": "reduce", "order_id": 5, "account": 1, "qty": 2}


@pytest.mark.parametrize("flag", [["--seq", "0"], ["--levels", "0"], ["--seq", "x"]])
def test_bad_numbers_are_a_usage_error(root: Path, flag: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["book", str(root), *flag])
    assert stopped.value.code == 2
