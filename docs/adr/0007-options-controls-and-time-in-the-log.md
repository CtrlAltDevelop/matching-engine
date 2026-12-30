# 7. Order options, market controls and time all go through the log

- Status: accepted
- Date: 2026-12-30

## Context

Linked orders, sliding post-only orders, market rules, blocked accounts, a
volatility breaker, timed halts and cancel timers all change what matches. They
must replay to the same book, must not slow down a market that uses none of them,
and must not change what logs written by earlier releases replay to.

## Decision

- **One extensible record.** Kind 10 holds a command as tagged MessagePack. New
  commands, and old ones that use a new field, are written as kind 10; everything
  else keeps its fixed layout, byte for byte. MessagePack is slower and larger
  than a `struct` layout, which only the rarer commands pay. A field added later
  needs no new kind.
- **Rare options live in one optional object**, `NewOrder.options`, and rare state
  in another, `engine.controls`, dropped again when nothing uses it. Plain
  matching pays one `is None` test for each.
- **Time comes from commands.** Deadlines (a cancel timer, the end of a timed mode,
  the breaker's window) are compared with the timestamp of the next command, never
  a clock. The gateway logs an `ExpireOrders` when one is due and nothing else has
  arrived. What time did comes first in that command's events; `engine.leading`
  counts them, so the gateway can leave them out of the caller's answer.
- **`SetMode.hold_stops`.** Up to 0.4, closing an auction to `halted` fired the
  stops it held, which then traded on a halted market. Fixing that outright would
  replay old logs differently, so the fix is a flag in the command. It defaults to
  the old behaviour, and the gateway always sets it.
- **Fields added to snapshots are hashed only when in use**, so hashes recorded by
  earlier releases still verify.

## Consequences

- 0.4 cannot read a log or snapshot that uses any of this, and says it is
  corrupt. A log that uses none of it stays readable by 0.4.
- A program that drives `MatchingEngine` directly and closes auctions should pass
  `hold_stops=True`.
- Timers are as precise as the traffic, or the gateway's 0.2 s poll.
- The breaker compares with the first trade of a fixed window: cheap and easy to
  reason about, but a slow drift across windows does not trip it.
