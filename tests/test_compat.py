"""Files written by earlier releases must load and replay to exactly the same state and events.

The fixtures were written by running that release's own code. The 0.4 one mixes every
command and order type of 0.4.1, ends in an auction, and includes stops that fired as an
auction was closed, which later releases only do when replaying such a log.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import msgspec
import pytest

from matching_engine.journal import Journal, read_history

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("release", ["v0_3", "v0_4"])
def test_an_old_log_and_snapshot_recover_and_replay_identically(
    tmp_path: Path, release: str
) -> None:
    root = tmp_path / "market"
    shutil.copytree(FIXTURES / release, root)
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
