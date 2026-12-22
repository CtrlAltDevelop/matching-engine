"""Files written by 0.3.0 must load and replay to exactly the same state and events."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import msgspec

from matching_engine.journal import Journal, read_history

FIXTURE = Path(__file__).parent / "fixtures" / "v0_3"


def test_a_0_3_log_and_snapshot_recover_and_replay_identically(tmp_path: Path) -> None:
    root = tmp_path / "market"
    shutil.copytree(FIXTURE, root)
    expected = json.loads((root / "expected.json").read_text())

    engine, report = Journal(root, fsync=False).recover()
    history = hashlib.sha256()
    for sc, events in read_history(root, events=True):
        history.update(msgspec.json.encode([sc, events]))

    assert report.snapshot_seq > 0
    assert report.rejected_snapshots == []
    assert engine.last_seq == expected["last_seq"]
    assert engine.state_hash() == expected["state_hash"]
    assert history.hexdigest() == expected["history_sha256"]
