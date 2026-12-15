# 6. Client order ids, mass cancel and market modes live in the log

- Status: accepted
- Date: 2026-12-14

## Context

A retry after a crash must not place a second order, a mass cancel must be all
or nothing, and a halted market must not reopen because a process restarted.
All three need to survive recovery and replay deterministically.

## Decision

Each is engine state driven by logged commands, not gateway memory.

- **Client order id:** WAL record kind 5. The engine remembers the newest
  100,000 per market, each with the order and the events it caused, and
  rejects a repeat. The gateway answers the repeat from that memory. The window
  is a constant, not a setting, because replay depends on it.
- **Mass cancel:** one `CancelAll` command (kind 6), so one record and one
  `seq`. Orders are cancelled in book priority order, which a restored engine
  reproduces.
- **Mode:** `SetMode` (kind 7). The engine refuses what the mode forbids, so it
  is ordered against queued commands. A refusal does not use up a client id.

Existing record layouts are unchanged. New snapshot fields are defaulted and
left out of the state hash while empty or `open`, so older logs and snapshots
load with the same hash.

## Consequences

- A release without these record kinds cannot read a log that contains them.
- A full id window makes snapshots much larger (about 24 MB and 0.1 s to
  encode for 100,000 resting orders with ids, against 1 MB and 0.05 s
  without, on an Apple M-series laptop), and the market pauses while encoding.
- A client busy enough to place 100,000 orders with ids between an attempt and
  its retry, across all accounts on the market, loses the protection.
