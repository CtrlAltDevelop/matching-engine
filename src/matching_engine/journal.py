"""A market's durable history: WAL segments plus the snapshots that bound replay.

Directory layout::

    <root>/wal/00000000000000000001.wal        first seq in each segment
    <root>/wal/00000000000000500001.wal
    <root>/snapshots/00000000000000500000.snap  state after that seq

Every checkpoint writes a snapshot at ``seq`` and starts a new segment at
``seq + 1``, so segment boundaries line up with snapshots and old history can
be dropped a whole file at a time.

Recovery loads the newest snapshot that verifies (falling back to older ones
if it does not), then replays every later record in order, checking that
sequence numbers are gap-free across segments. A torn tail is legal only in
the newest segment; it is truncated away so the writer appends onto a clean
end.
"""

from __future__ import annotations

import errno
import itertools
import logging
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

import msgspec

from matching_engine._lock import lock_directory
from matching_engine.domain import SequencedCommand
from matching_engine.engine import MatchingEngine
from matching_engine.events import Event
from matching_engine.snapshot import SnapshotError, is_intact, read_snapshot, write_snapshot
from matching_engine.wal import (
    SegmentReader,
    SegmentWriter,
    TornTail,
    WalCorruptionError,
    fsync_directory,
)

log = logging.getLogger(__name__)

_SEGMENT_SUFFIX = ".wal"
_SNAPSHOT_SUFFIX = ".snap"


class RecoveryReport(msgspec.Struct, frozen=True):
    snapshot_seq: int  # 0 when recovery started from an empty engine
    replayed: int  # records applied on top of the snapshot
    last_seq: int
    last_ts: int
    torn: TornTail | None  # the incomplete write that was (or would be) cut off
    rejected_snapshots: list[str]  # snapshots skipped because they failed to verify


class Journal:
    def __init__(
        self,
        root: Path,
        *,
        fsync: bool = True,
        keep_snapshots: int = 2,
        history_seconds: int = 0,
        archive: Path | None = None,
    ) -> None:
        if keep_snapshots < 1:
            raise ValueError("keep at least one snapshot")
        self.root = root
        self.fsync = fsync
        self.keep_snapshots = keep_snapshots
        self.history_seconds = history_seconds  # also keep any log written this recently
        # Where segments go once recovery no longer needs them; ``None`` deletes them.
        self.archive = archive
        self.wal_dir = root / "wal"
        self.snapshot_dir = root / "snapshots"
        self._corrupt: set[Path] = set()  # failed to verify: never counted when pruning
        self._writer: SegmentWriter | None = None
        self._segment_first_seq = 0
        self._lock: BinaryIO | None = None

    def lock(self) -> None:
        """Claim the directory for this process until :meth:`unlock` or :meth:`close`.

        Raises ``DirectoryLockedError`` if another process has it: two writers
        would interleave their records and ruin the log. Call it before
        :meth:`recover`, which truncates a torn tail.
        """
        if self._lock is None:
            self._lock = lock_directory(self.root)

    def unlock(self) -> None:
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    # -- recovery -----------------------------------------------------------

    def recover(self, *, repair: bool = True) -> tuple[MatchingEngine, RecoveryReport]:
        """Rebuild the engine from disk.

        With ``repair`` (the default) a torn tail is truncated so the log can
        be appended to; without it the files are left untouched, which is
        what an offline ``verify`` wants.
        """
        engine, last_ts, rejected = self._load_snapshot()
        snapshot_seq = engine.last_seq
        replayed = 0
        torn: TornTail | None = None
        tails: list[SegmentReader] = []
        for sc in _scan(self._segments(), engine.last_seq, tails):
            engine.process(sc)
            last_ts = sc.ts
            replayed += 1
        for reader in tails:  # at most one: the newest segment's
            torn = reader.torn
            log.warning("torn WAL tail in %s: %s", reader.path.name, torn)
            if repair:
                with reader.path.open("r+b") as f:
                    f.truncate(reader.valid_end)
        report = RecoveryReport(snapshot_seq, replayed, engine.last_seq, last_ts, torn, rejected)
        return engine, report

    def _load_snapshot(self) -> tuple[MatchingEngine, int, list[str]]:
        rejected: list[str] = []
        for _, path in reversed(self._snapshots()):
            try:
                engine, snap = read_snapshot(path)
            except SnapshotError as exc:
                log.error("skipping snapshot: %s", exc)
                rejected.append(path.name)
                self._corrupt.add(path)
                continue
            return engine, snap.last_ts, rejected
        return MatchingEngine(), 0, rejected

    # -- writing ------------------------------------------------------------

    def open(self, next_seq: int) -> None:
        """Start appending after recovery: onto the newest segment, or a new one."""
        self.wal_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        if self.fsync:  # or a power cut could lose the directories, and the log in them
            fsync_directory(self.root)
            fsync_directory(self.root.parent)
        segments = self._segments()
        if segments:
            self._segment_first_seq, path = segments[-1]
        else:
            self._segment_first_seq, path = next_seq, self._segment_path(next_seq)
        self._writer = SegmentWriter(path, fsync=self.fsync)

    def append(self, sc: SequencedCommand) -> None:
        assert self._writer is not None, "open() the journal before appending"
        self._writer.append(sc)

    def sync(self) -> None:
        """Group commit: make every appended record durable at once."""
        assert self._writer is not None
        self._writer.sync()

    def checkpoint(self, blob: bytes, seq: int) -> None:
        """Persist an encoded snapshot taken at ``seq`` and roll to a new segment.

        The caller encodes the snapshot (see ``snapshot.encode_snapshot``)
        while the engine is quiescent; this part only does I/O, so it can run
        on a worker thread.
        """
        assert self._writer is not None
        write_snapshot(self._snapshot_path(seq), blob, fsync=self.fsync)
        self._corrupt.discard(self._snapshot_path(seq))
        if self._segment_first_seq != seq + 1:
            self._writer.close()
            self._segment_first_seq = seq + 1
            self._writer = SegmentWriter(self._segment_path(seq + 1), fsync=self.fsync)
        self._prune()

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        self.unlock()

    def _prune(self) -> None:
        """Drop snapshots beyond the retention count and segments none of them need."""
        # A damaged file is no fallback: it must not take a good snapshot's place.
        snapshots = [
            (seq, path)
            for seq, path in self._snapshots()
            if path not in self._corrupt and is_intact(path)
        ]
        if not snapshots:
            return
        newest = {path for _, path in snapshots[-self.keep_snapshots :]}
        oldest_kept = snapshots[-self.keep_snapshots :][0][0]
        if self.history_seconds:
            snapshots, horizon = self._history_anchors(snapshots, newest)
            oldest_kept = min(horizon, oldest_kept)
        for seq, path in snapshots:
            if path not in newest and (not self.history_seconds or seq < oldest_kept):
                path.unlink()
        segments = self._segments()
        for (_, path), (next_first, _) in itertools.pairwise(segments):
            if next_first - 1 <= oldest_kept:
                self._retire(path)

    def _retire(self, segment: Path) -> None:
        if self.archive is None:
            segment.unlink()
            return
        try:
            archive_segment(segment, self.archive / "wal", fsync=self.fsync)
        except OSError as exc:  # matching can go on; the next checkpoint tries again
            log.error("could not archive %s, keeping it: %s", segment, exc)

    def _history_anchors(
        self, snapshots: list[tuple[int, Path]], newest: set[Path]
    ) -> tuple[list[tuple[int, Path]], int]:
        """Thin older snapshots to a few spread over the history window.

        Replay has to start from a snapshot, so one older than the window is
        kept with all the log after it. Returns the survivors and that one's
        seq (0 while none is old enough, so no log is dropped).
        """
        spacing = self.history_seconds / 7
        cutoff = time.time() - self.history_seconds
        kept: list[tuple[int, Path]] = []
        last = float("-inf")
        horizon = 0
        for seq, path in snapshots:
            written = path.stat().st_mtime
            if written - last >= spacing:
                last = written
            elif path not in newest:
                path.unlink()
                continue
            kept.append((seq, path))
            if written < cutoff:
                horizon = seq
        return kept, horizon

    # -- layout -------------------------------------------------------------

    def _segment_path(self, first_seq: int) -> Path:
        return self.wal_dir / f"{first_seq:020d}{_SEGMENT_SUFFIX}"

    def _snapshot_path(self, seq: int) -> Path:
        return self.snapshot_dir / f"{seq:020d}{_SNAPSHOT_SUFFIX}"

    def _segments(self) -> list[tuple[int, Path]]:
        return _numbered(self.wal_dir, _SEGMENT_SUFFIX)

    def _snapshots(self) -> list[tuple[int, Path]]:
        return _numbered(self.snapshot_dir, _SNAPSHOT_SUFFIX)


def _scan(
    segments: list[tuple[int, Path]], after: int, tails: list[SegmentReader]
) -> Iterator[SequencedCommand]:
    """Every record later than ``after``, in order and gap-free, or raise.

    A torn tail ends the scan; the segment's reader is appended to ``tails``.
    """
    last = after
    for i, (first_seq, path) in enumerate(segments):
        is_last = i == len(segments) - 1
        if not is_last and segments[i + 1][0] - 1 <= last:
            continue  # every record here is already covered
        reader = SegmentReader(path)
        expected = first_seq
        for sc in reader:
            if sc.seq != expected:
                raise WalCorruptionError(f"{path}: expected seq {expected}, found {sc.seq}")
            expected += 1
            if sc.seq <= last:
                continue
            if sc.seq != last + 1:
                raise WalCorruptionError(
                    f"{path}: history is missing between seq {last} and {sc.seq}"
                )
            yield sc
            last = sc.seq
        if reader.torn is not None:
            if not is_last:
                raise WalCorruptionError(f"{path}: torn write inside a sealed segment")
            tails.append(reader)


def read_history(
    root: Path, *, events: bool = False
) -> Iterator[tuple[SequencedCommand, list[Event] | None]]:
    """A market's log, oldest record first, without changing anything on disk.

    With ``events`` the commands are replayed too. Events need the book as it
    was, so where old segments have been pruned they start after the oldest
    usable snapshot, and are ``None`` before it.
    """
    segments = _numbered(root / "wal", _SEGMENT_SUFFIX)
    if not segments:
        raise FileNotFoundError(f"{root}: no WAL segments")
    start = segments[0][0] - 1
    if start:
        log.warning("records before seq %d have been pruned", start + 1)
    engine = _engine_at(root, start) if events else None
    tails: list[SegmentReader] = []
    for sc in _scan(segments, start, tails):
        applied = engine is not None and sc.seq > engine.last_seq
        yield sc, engine.process(sc) if engine is not None and applied else None
    for reader in tails:
        log.warning("torn WAL tail in %s: %s", reader.path.name, reader.torn)


def state_at(root: Path, seq: int) -> MatchingEngine:
    """The engine as it was right after ``seq``, rebuilt without changing anything on disk."""
    engine = MatchingEngine()
    for snapshot_seq, path in reversed(_numbered(root / "snapshots", _SNAPSHOT_SUFFIX)):
        if snapshot_seq <= seq:
            try:
                engine = read_snapshot(path)[0]
                break
            except SnapshotError as exc:
                log.error("skipping snapshot: %s", exc)
    for sc in _scan(_numbered(root / "wal", _SEGMENT_SUFFIX), engine.last_seq, []):
        if sc.seq > seq:
            break
        engine.process(sc)
    if engine.last_seq != seq:
        raise ValueError(f"{root}: the log ends at seq {engine.last_seq}")
    return engine


def last_seq(root: Path) -> int:
    """The newest sequence number on disk, 0 for a market that has none."""
    segments = _numbered(root / "wal", _SEGMENT_SUFFIX)
    if not segments:
        return 0
    first, path = segments[-1]
    return first - 1 + sum(1 for _ in SegmentReader(path))


def follow(
    root: Path,
    after: int,
    *,
    poll_seconds: float = 0.2,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[SequencedCommand]:
    """Every record later than ``after``, then new ones as a running gateway writes them.

    Never ends and never writes. A record can appear a moment before its fsync
    completes. Raises ``WalCorruptionError`` if the log it needs has been pruned.
    """
    last = after
    segment, offset = 0, 0
    while True:
        started = [s for s in _numbered(root / "wal", _SEGMENT_SUFFIX) if s[0] <= last + 1]
        if started:
            first, path = started[-1]
            if first != segment:
                segment, offset = first, 0
            reader = SegmentReader(path, offset)
            try:
                for sc in reader:
                    if sc.seq <= last:
                        continue
                    if sc.seq != last + 1:
                        raise WalCorruptionError(f"{path}: expected seq {last + 1}, got {sc.seq}")
                    yield sc
                    last = sc.seq
            except FileNotFoundError:
                continue  # pruned between listing and opening
            offset = reader.valid_end
        elif after or _numbered(root / "wal", _SEGMENT_SUFFIX):
            raise WalCorruptionError(f"{root}: records after seq {last} have been pruned")
        sleep(poll_seconds)


def archive_segment(segment: Path, directory: Path, *, fsync: bool = True) -> None:
    """Move a sealed segment, leaving a whole copy in one place or the other at all times."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / segment.name
    try:
        segment.replace(target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:  # anything but another filesystem
            raise
        tmp = target.with_suffix(".tmp")
        with segment.open("rb") as source, tmp.open("wb") as copy:
            shutil.copyfileobj(source, copy)
            copy.flush()
            if fsync:
                os.fsync(copy.fileno())
        tmp.replace(target)
        if fsync:
            fsync_directory(directory)
        segment.unlink()
        return
    if fsync:
        fsync_directory(directory)


def _engine_at(root: Path, seq: int) -> MatchingEngine:
    """The oldest engine state from which the log after ``seq`` can be replayed."""
    if seq == 0:
        return MatchingEngine()
    for snapshot_seq, path in _numbered(root / "snapshots", _SNAPSHOT_SUFFIX):
        if snapshot_seq >= seq:
            try:
                return read_snapshot(path)[0]
            except SnapshotError as exc:
                log.error("skipping snapshot: %s", exc)
    raise SnapshotError(f"{root}: no usable snapshot to replay from seq {seq}")


def _numbered(directory: Path, suffix: str) -> list[tuple[int, Path]]:
    """Files named ``<number><suffix>``, sorted by number."""
    found = [(int(p.stem), p) for p in directory.glob(f"*{suffix}") if p.stem.isdigit()]
    return sorted(found)
