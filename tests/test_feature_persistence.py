"""The newer commands and options through the log, snapshots, restarts and the lock."""

from __future__ import annotations

import errno
import subprocess
import sys
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from feature_flow import feature_flow
from test_recovery import FLOW, Market, reference, segment_files
from test_wal import scan, write

from matching_engine import journal as journal_module
from matching_engine._lock import DirectoryLockedError
from matching_engine.domain import Command, MarketMode, NewOrder, SequencedCommand, SetMode, Side
from matching_engine.engine import MatchingEngine
from matching_engine.events import (
    CancelReason,
    OrderCancelled,
    OrderReduced,
    OrderTriggered,
    StopAmended,
    Trade,
)
from matching_engine.gateway import Settings
from matching_engine.gateway.app import open_markets
from matching_engine.journal import Journal, follow, last_seq, read_history, state_at
from matching_engine.market import MarketSpec
from matching_engine.wal import WalCorruptionError, encode

SEEDS = range(12)


def test_the_flow_really_exercises_the_features() -> None:
    engine = MatchingEngine()
    seen: Counter[object] = Counter()
    for seed in SEEDS:
        engine = MatchingEngine()
        for seq, command in enumerate(feature_flow(seed, 600), start=1):
            for e in engine.process(SequencedCommand(seq, seq, command)):
                seen[type(e)] += 1
                if isinstance(e, OrderCancelled):
                    seen[e.reason] += 1

    wanted = [Trade, OrderTriggered, OrderReduced, StopAmended, *CancelReason]
    assert {w: seen[w] for w in wanted if seen[w] < 10} == {}


@pytest.mark.parametrize("seed", SEEDS)
def test_replay_and_snapshots_rebuild_the_same_market(tmp_path: Path, seed: int) -> None:
    flow = list(feature_flow(seed, 600))
    ref = reference(flow)
    live = Market(tmp_path)
    for i in range(0, 600, 150):  # restart, from a snapshot or without one, along the way
        live.run(flow[i : i + 150])
        if i % 300 == 0:
            live.checkpoint()
        live.close()
        live = Market(tmp_path)
        assert live.engine.next_expiry() == reference(flow[: i + 150]).next_expiry()
    live.close()

    assert live.engine.state_hash() == ref.state_hash()
    assert Journal(tmp_path, fsync=False).recover()[0].state_hash() == ref.state_hash()


@pytest.mark.parametrize("seed", SEEDS)
def test_a_restored_market_goes_on_exactly_like_the_original(seed: int) -> None:
    """Events, not only state: one side is rebuilt from its snapshot before every command."""
    one, other = MatchingEngine(), MatchingEngine()
    for seq, command in enumerate(feature_flow(seed, 200), start=1):
        sc = SequencedCommand(seq, seq, command)
        other = MatchingEngine.restore(other.export_state())
        assert one.process(sc) == other.process(sc)
        assert one.leading == other.leading


def test_every_command_survives_the_log(tmp_path: Path) -> None:
    commands = [SequencedCommand(i, i, c) for i, c in enumerate(feature_flow(1, 3_000), start=1)]
    write(tmp_path / "a.wal", commands)

    records, reader = scan(tmp_path / "a.wal")

    assert records == commands
    assert reader.torn is None


@pytest.mark.parametrize("offset", [8, 41, 42, 43])  # the kind, side, order type and tif/stp codes
def test_a_record_from_a_newer_release_is_refused_by_name(tmp_path: Path, offset: int) -> None:
    record = bytearray(encode(SequencedCommand(1, 1, NewOrder(1, 1, Side.BUY, 1, 1))))
    record[offset] = 200
    write(tmp_path / "a.wal", [])
    crc = zlib.crc32(record[8:], zlib.crc32(record[:4])).to_bytes(4, "little")
    with (tmp_path / "a.wal").open("ab") as f:
        f.write(record[:4] + crc + record[8:])

    with pytest.raises(WalCorruptionError, match="newer release"):
        scan(tmp_path / "a.wal")


# -- damage near the end of the log ---------------------------------------------


def test_a_damaged_length_near_the_end_does_not_drop_the_records_after_it(tmp_path: Path) -> None:
    """The length pointed past the end of the file, which used to pass for a torn write."""
    commands = [SequencedCommand(i, i, c) for i, c in enumerate(FLOW[:10], start=1)]
    path = tmp_path / "a.wal"
    ends = write(path, commands)
    data = bytearray(path.read_bytes())
    data[ends[-3]] ^= 0xFF  # the length of the last record but one
    path.write_bytes(bytes(data))

    with pytest.raises(WalCorruptionError):
        scan(path)


# -- looking at the past --------------------------------------------------------


@pytest.mark.parametrize("seq", [1, 700, 1_000, 1_001, 2_000])
def test_the_state_at_any_seq_can_be_rebuilt(tmp_path: Path, seq: int) -> None:
    live = Market(tmp_path)
    live.journal.history_seconds = 3_600  # or the first checkpoint prunes what is before it
    live.run(FLOW[:1_000])
    live.checkpoint()
    live.run(FLOW[1_000:])
    live.close()

    assert state_at(tmp_path, seq).state_hash() == reference(FLOW[:seq]).state_hash()
    assert last_seq(tmp_path) == 2_000


def test_a_seq_the_log_does_not_reach_is_an_error(tmp_path: Path) -> None:
    live = Market(tmp_path)
    live.run(FLOW[:10])
    live.close()

    with pytest.raises(ValueError, match="ends at seq 10"):
        state_at(tmp_path, 11)


# -- following ------------------------------------------------------------------


def test_following_sees_new_records_across_segments(tmp_path: Path) -> None:
    live = Market(tmp_path)
    live.run(FLOW[:5])
    steps: Iterator[Callable[[], None]] = iter(
        [
            lambda: live.run(FLOW[5:8]),
            live.checkpoint,
            lambda: None,
            lambda: live.run(FLOW[8:12]),
        ]
    )
    records = follow(tmp_path, 3, sleep=lambda _s: next(steps)())

    seqs = [next(records).seq for _ in range(9)]
    live.close()

    assert seqs == list(range(4, 13))


def test_following_from_pruned_history_says_so(tmp_path: Path) -> None:
    live = Market(tmp_path, keep_snapshots=1)
    live.run(FLOW[:50])
    live.checkpoint()
    live.close()

    with pytest.raises(WalCorruptionError, match="pruned"):
        next(follow(tmp_path, 10))


# -- the archive ----------------------------------------------------------------


@pytest.mark.parametrize("other_filesystem", [False, True])
def test_archived_segments_keep_the_whole_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_filesystem: bool
) -> None:
    if other_filesystem:
        rename = Path.replace

        def replace(self: Path, target: Path) -> Path:
            if self.suffix == ".wal":
                raise OSError(errno.EXDEV, "cross-device link")
            return rename(self, target)

        monkeypatch.setattr(Path, "replace", replace)
    root, archive = tmp_path / "live", tmp_path / "archive"
    live = Market(root, keep_snapshots=1)
    live.journal.archive = archive
    for i in range(0, 300, 100):
        live.run(FLOW[i : i + 100])
        live.checkpoint()
    live.close()

    assert len(segment_files(root)) == 1
    assert len(segment_files(archive)) == 3
    assert not list(archive.rglob("*.tmp"))
    assert [sc.command for sc, _ in read_history(archive)] == FLOW[:300]


def test_a_failing_archive_keeps_the_segment(tmp_path: Path) -> None:
    root, archive = tmp_path / "live", tmp_path / "archive"
    archive.write_text("a file where the directory should be")
    live = Market(root, keep_snapshots=1)
    live.journal.archive = archive
    live.run(FLOW[:100])
    live.checkpoint()
    live.close()

    assert len(segment_files(root)) == 2


# -- the lock and the directories -----------------------------------------------

HOLDER = """
import sys, pathlib
from matching_engine.journal import Journal
j = Journal(pathlib.Path(sys.argv[1]))
j.lock()
print("locked", flush=True)
sys.stdin.read()
"""


def test_a_second_process_cannot_open_the_same_market(tmp_path: Path) -> None:
    btc = MarketSpec("BTC-USDT", Decimal("0.01"), Decimal("0.001"))
    eth = MarketSpec("ETH-USDT", Decimal("0.01"), Decimal("0.001"))
    settings = Settings(data_dir=tmp_path, markets=(btc, eth), fsync=False)
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(tmp_path / "ETH-USDT")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "locked\n"
        with pytest.raises(DirectoryLockedError, match="in use by another process"):
            open_markets(settings)
        free = Journal(tmp_path / "BTC-USDT")
        free.lock()  # the market opened before the failure was let go
        free.unlock()
    finally:
        holder.kill()  # no cleanup runs, and the lock is gone all the same
        holder.communicate()

    held = Journal(tmp_path / "ETH-USDT")
    held.lock()
    held.unlock()


def test_a_new_market_directory_is_made_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[Path] = []
    monkeypatch.setattr(journal_module, "fsync_directory", synced.append)
    journal = Journal(tmp_path / "BTC-USDT")
    journal.open(1)
    journal.close()

    assert {tmp_path, tmp_path / "BTC-USDT"} <= set(synced)


# -- compatibility of what replay does ------------------------------------------


def test_a_logged_close_from_an_older_release_replays_as_it_ran(tmp_path: Path) -> None:
    """0.4 fired the stops an auction held even when it closed to a halt; its logs must too."""
    old: list[Command] = [
        NewOrder(1, 2, Side.BUY, 100, 5),
        NewOrder(2, 3, Side.SELL, 100, 1),
        SetMode(MarketMode.AUCTION),
        NewOrder(4, 1, Side.SELL, 90, 2, stop_price=100),
        SetMode(MarketMode.HALTED),
    ]
    live = Market(tmp_path)
    live.run(old)
    live.close()

    engine, _ = Journal(tmp_path, fsync=False).recover()

    assert engine.mode is MarketMode.HALTED
    assert not engine.stops.orders
    assert engine.next_trade_id == 3, "the stop traded, as it did when this was logged"
