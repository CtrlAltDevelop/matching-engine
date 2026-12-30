# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). For this project
the WAL and snapshot formats are part of the public interface: a release that
cannot read the previous release's files is a major version.

## [Unreleased]

## [0.5.2] — 2026-12-30

### Fixed

- A batch refused with 429 no longer uses up the rate of the accounts in it that were
  within their limit.
- The order-entry WebSocket answers a command that fails unexpectedly with status 500;
  it used to leave the client without a reply.
- A mass cancel with `min_price` above `max_price`, and a stop amend whose fields are
  all null, are a 422 instead of a success that changed nothing.

### Changed

- The web page covers the order types, market controls, feeds and settings added since 0.4.

## [0.5.1] — 2026-12-30

- Releasing: PyPI and the web page are deployed only by publishing a GitHub release of a
  commit on `main`; a tag alone deploys nothing. No change to the engine or the gateway.

## [0.5.0] — 2026-12-30

### Added

Orders:

- `min_quantity`, `post_only_slide`, `max_slippage`, `oco_group` (one cancels
  other), `if_touched` triggers, the `market_to_limit` type, `day` time in force
  and `decrement` self-trade prevention.
- Amend a parked stop, `PATCH /markets/{symbol}/stops/{order_id}`; reduce an order
  by a quantity, `POST .../orders/{order_id}/reduce`; `post_only` on amends.
- Batch cancel, `POST /markets/{symbol}/batch/cancel`, and a check that places
  nothing, `POST /markets/{symbol}/orders/check`.
- Order entry over a WebSocket, `/markets/{symbol}/orders/ws`.

Accounts (`ME_ACCOUNT_API=1`):

- Mass cancel by side and price range; a cancel-all timer (`cancel-after`); fills;
  queue position; order status by client order id; `?events=all` on the account
  socket.

Operators (`ME_ADMIN_TOKEN`):

- Market rules: open orders per account, absolute price limits and a volatility
  breaker. Block an account, cancel a whole market, close a market for a set time
  (`reopen_after`), and a drop copy of every event.

Market data:

- Indicative auction price, cost estimate, grouped depth, `?feed=trades` and
  `?feed=bbo`, paging for trades and a time range for candles.

Running it:

- `ME_RATE_LIMIT` per account, `ME_ARCHIVE_DIR` for old log segments and the
  `me_commit_seconds` histogram.
- `matching-engine book` (at any past `seq`), `trades` (CSV) and `tail`.

### Fixed

- Closing an auction to `halted` or `cancel_only` no longer fires its parked stops,
  which traded on a closed market.
- A damaged length near the end of a log is reported as corruption. It was taken
  for a torn write, and the acknowledged records after it were dropped.
- Two gateways can no longer open the same data directory and ruin each other's log.
- A new market's directories are fsynced, so a power cut cannot lose them.
- Expiry dates of orders that are gone no longer pile up in memory, and no longer
  cause needless expiry records in the log.
- Shutdown finishes and checkpoints every market even if one of them fails.
- Settings that cannot work (`ME_QUEUE_MAX=0`, a market listed twice, an infinite
  tick size) stop startup instead of failing later or being ignored.
- A log record with an unknown code is reported as such, not as an `IndexError`.

### Performance

- Against 0.4.1 on an Apple M4: matching about 8% faster, decoding the log about
  25%, encoding a snapshot of a large book about 20%.
- Slower: encoding a log record by about 5% (0.03 µs), and a snapshot full of client
  order ids by about 10%.

### Upgrade notes

- **Rolling back to 0.4 fails once the log holds a mode change made with this
  release, or any new command or option.** They are WAL record kind 10, which 0.4
  refuses to start on. Copy the data directory before upgrading if you may need to
  go back. A log that uses none of them stays readable by 0.4.
- **Code that calls `MatchingEngine` directly must pass `SetMode(hold_stops=True)`
  to get the auction fix above.** Without it an auction that closes still fires its
  stops, so that logs from earlier releases replay as they ran. The gateway always
  passes it.
- Logs and snapshots from 0.3 and 0.4 load and replay identically.
- Each market directory now holds a `lock` file, and a second gateway on the same
  data directory refuses to start.

## [0.4.1] — 2026-12-27

- Search engines: canonical URL on the published web page.
- Web page: clearer layout on phones and desktop, and the 3D scene no longer runs behind the text.

## [0.4.0] — 2026-12-22

### Added

- Iceberg (`display_quantity`), good-till-date (`expire_at`) and trailing stop
  (`trail_offset`) orders.
- Call auction mode (`auction`); reopening uncrosses at a single price.
- Batch order entry and amend, and cancel and amend by `client_order_id`.
- Cancel-on-disconnect on the account socket.
- Per-order feed, `?feed=orders`.
- `GET /markets/{symbol}/ticker`.
- `ME_REBUILD_HISTORY=1` refills trades and candles from the WAL after a restart.

### Fixed

- `verify` on a mistyped path no longer creates it and reports ok; it exits 1.
- Pruning no longer counts a damaged snapshot, which could discard the last good
  one.
- `export | head` no longer reports "export failed".

### Performance

- Parked stops are indexed by price, and candle queries stop once they have
  enough. Mass cancel and open-orders queries use a per-account index built on
  first use.
- The new order types make plain matching somewhat slower (roughly 10 to 20% in
  the in-process benchmark on an Apple M4).

### Compatibility

- Logs and snapshots from 0.3 load and replay identically. 0.3 cannot read a log
  that uses the new order types (record kind 8), expiry (kind 9) or auction
  mode.
- `Journal` creates its directories when opened for writing, not when
  constructed.
- A command's events can now begin with `order_cancelled` (`expired`) for other
  orders. The gateway leaves them out of the caller's response.

## [0.3.0] — 2026-12-15

### Added

- `client_order_id` on new orders: resending the same order returns the first answer instead of
  placing a second order. Stored as WAL record kind 5 and in snapshots; older
  releases cannot read a log that contains it.
- Halt and cancel-only modes, set on `POST /admin/markets/{symbol}/mode`. Off
  unless `ME_ADMIN_TOKEN` is set. Logged as WAL record kind 7, so a halt
  survives a restart. `GET /markets` gains `mode`.
- `matching-engine export`: the WAL, optionally with replayed events, as JSON
  lines. Read-only.
- Recent public trades and candles, `GET /markets/{symbol}/trades` and
  `/candles`. In memory only: lost on restart.
- Opt-in incremental L2 feed, `WS /markets/{symbol}/ws?feed=incremental`, with a
  gap-free `feed_seq`. The default feed is unchanged.
- `GET /metrics` in the Prometheus text format.
- Optional price bands (`ME_PRICE_BAND_PCT`) and maximum order size
  (`ME_MAX_ORDER_QTY`), both off by default.
- Atomic mass cancel by account, `DELETE /markets/{symbol}/orders?account=`
  (`ME_ACCOUNT_API=1`). WAL record kind 6.
- Open-orders and order-status queries, parked stops included
  (`ME_ACCOUNT_API=1`).
- Account execution feed, `WS /markets/{symbol}/accounts/{account}/ws`: fills
  and triggered stops. Off unless `ME_ACCOUNT_API=1`.

### Changed

- Support Python 3.12 or newer again; CI, the Docker image and local
  development use 3.15.3.
- Upgrade dependencies to their latest releases and raise the lower bounds to
  match, including fastapi 0.168.0, uvicorn 0.56.0, hatchling 1.33.0 and the
  uv 0.13 build image.

## [0.2.3] — 2026-12-08

### Changed

- Relicense from AGPL-3.0-only to BSD-3-Clause.

## [0.2.2] — 2026-12-02

### Changed

- Require Python 3.15 for the package, linting, type checking and CI.
- Refresh runtime and development dependencies: msgspec 0.23.0, fastapi
  0.165.0, uvicorn 0.55.0, httpx2 2.16.2, hypothesis 6.170.24, ruff 0.17.6,
  annotated-doc 0.0.7 and pydantic 2.14.4.
- Upgrade the Pages workflow actions: checkout v7, configure-pages v6,
  upload-pages-artifact v5 and deploy-pages v5.
- Validate pull requests targeting `main` with tests, package builds and
  Pages artifact builds.

### Fixed

- Include gateway dependencies when running type checks and tests through
  `make`, so `make check` also works in a newly created virtual environment.
- Build release artifacts on pull requests without requiring a version tag;
  validate tags and publish to PyPI only on version-tag pushes.
- Build Pages artifacts on pull requests without entering the protected
  deployment environment; deploy the site only after a push to `main`.

## [0.2.1] — 2026-11-30

### Added

- A static landing page, published via GitHub Pages at
  <https://ctrlaltdevelop.github.io/matching-engine/>, with a Three.js
  visualization of the order book and a tour of the architecture, order
  types, benchmarks and tests.

## [0.2.0] — 2026-11-26

### Added

- Amend: `PATCH /markets/{symbol}/orders/{order_id}?account=` with a new price
  and total remaining quantity. Lowering size at the same price keeps queue
  position; any other change re-queues at the back and matches if it crosses.
  New `ReplaceOrder` command and `order_replaced` event.
- Stop and stop-limit orders: set `stop_price` on a new order. It is parked
  off the book until the last trade price reaches it (buy: at or above, sell:
  at or below), then submitted in arrival order, cascading within the same
  command. New `order_triggered` event and `pending` order status; parked
  stops can be cancelled. See ADR 5.
- ADR 5, recording the stop trigger and amend decisions.

### Changed

- WAL: replace is record kind 3 and a stop order is kind 4. Existing logs
  replay unchanged. Snapshots gain `last_trade_price` and `stops`, both
  defaulted, so existing snapshots load. The engine state hash now covers
  them, so hashes differ from 0.1.x.
- Dependencies: the python-minor group (14 updates); Docker base image
  python 3.15-slim.

## [0.1.1] — 2026-10-15

### Fixed

- Prices and quantities with more digits than the decimal context holds were
  silently rounded onto the grid; they are now refused. A huge exponent
  (`1e999999`) returned a 500 instead of a 422.
- A WebSocket feed cancelled by server shutdown left its pump and hang-up
  tasks running, and a send error on a dead socket was logged as an
  unretrieved task exception.

### Changed

- Dependencies: fastapi 0.143.1, starlette 1.8.0, pydantic 2.14.1,
  httptools 0.9.0, ruff 0.17.0.

## [0.1.0] — 2026-09-29

### Added

- Price-time priority order book: sorted price levels of intrusive FIFO
  queues, O(1) cancel through an order-id index, integer ticks and lots.
- Limit and market orders; GTC, IOC and FOK; post-only; self-trade
  prevention (cancel taker, cancel maker, cancel both, or allow); owner-only
  cancels.
- An ordered event stream per command: `OrderAccepted`, `Trade`,
  `OrderCancelled`, `OrderRejected`, each carrying the command's `seq`/`ts`.
- A sequencer that is the only source of time and ordering, so the engine is
  deterministic and `state_hash()` identifies a book exactly.
- Write-ahead log: length-framed records with a CRC32 over length and
  payload, group commit with one fsync per batch, torn-tail detection and
  repair, refusal to "repair" corruption that is followed by valid records.
- Snapshots written atomically and verified by state hash on load; recovery
  from the newest valid snapshot with fallback to older ones; segment rolling
  and retention.
- FastAPI gateway: REST order entry and cancel, L2 depth, L3 book, health;
  one sequenced worker per market; 503 instead of unbounded queueing.
- WebSocket market data: depth snapshot on connect, then trades and depth
  changes; slow subscribers are dropped instead of slowing the market.
- `matching-engine verify` to inspect a market directory without changing it.
- Golden, property-based, replay, crash (killed subprocess) and gateway tests;
  engine, recovery and end-to-end benchmarks.

[Unreleased]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.5.2...HEAD
[0.5.2]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.2.3...v0.3.0
[0.2.3]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/CtrlAltDevelop/matching-engine/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/CtrlAltDevelop/matching-engine/releases/tag/v0.1.0
