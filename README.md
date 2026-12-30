# Matching Engine

<p align="center">
  <a href="https://ctrlaltdev.me/matching-engine/">
    <img src="https://img.shields.io/badge/WEBSITE-Take_the_tour-0175C2?style=for-the-badge&logo=python&logoColor=white&labelColor=0F172A" alt="Website: take the tour" height="44">
  </a>
</p>

[![CI](https://github.com/CtrlAltDevelop/matching-engine/actions/workflows/ci.yml/badge.svg?branch=develop&event=pull_request "Tests on the pull requests from develop to main")](https://github.com/CtrlAltDevelop/matching-engine/actions/workflows/ci.yml?query=branch%3Adevelop+event%3Apull_request)
[![PyPI](https://img.shields.io/pypi/v/matching-engine "Latest version on PyPI")](https://pypi.org/project/matching-engine/)
[![downloads](https://img.shields.io/pypi/dm/matching-engine)](https://pypistats.org/packages/matching-engine)
[![Release](https://img.shields.io/github/v/release/CtrlAltDevelop/matching-engine "Latest GitHub release")](https://github.com/CtrlAltDevelop/matching-engine/releases)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue "Supported Python versions")](pyproject.toml)
[![Typed: mypy strict](https://img.shields.io/badge/typed-mypy%20--strict-2a6db2 "Checked with mypy --strict")](pyproject.toml)
![FastAPI](https://img.shields.io/badge/fastapi-%E2%89%A50.168-009688)
![Docker](https://img.shields.io/badge/docker-compose-2496ED)
[![License: BSD-3-Clause](https://img.shields.io/badge/license-BSD--3--Clause-blue.svg "BSD-3-Clause licensed")](https://github.com/CtrlAltDevelop/matching-engine/blob/main/LICENSE)
[![last commit](https://img.shields.io/github/last-commit/CtrlAltDevelop/matching-engine/main)](https://github.com/CtrlAltDevelop/matching-engine/commits/main)

A price-time priority order book that matches deterministically, survives a
crash with every acknowledged order intact, and publishes measured numbers
rather than claimed ones.

- **Deterministic:** no clock or randomness inside the engine. The same log
  always rebuilds the same book, down to queue position, checked by a state
  hash.
- **Durable:** checksummed, length-framed write-ahead log with group commit;
  torn writes are detected and cut off, corruption is refused, snapshots
  bound replay time.
- **Exact:** integer ticks and lots from the gateway inwards; decimals only
  on the wire, as strings.
- **Tested the way it can fail:** golden files, property-based invariants,
  replay determinism, and a real process killed mid-load.

Pure, typed Python (3.12+, `mypy --strict`), with the engine boundary drawn so
a Rust/PyO3 core can replace it later ([ADR 4](docs/adr/0004-python-first-with-a-rust-path.md)).

## Architecture

```mermaid
flowchart LR
    C[Clients] -- "REST: place / amend / cancel" --> G[Gateway<br/>FastAPI]
    C <-- "WebSocket: trades, L2" --- MD
    G -- "per-market queue<br/>(bounded, 503 when full)" --> W

    subgraph W["Market worker (one per market, one thread of control)"]
        S[Sequencer<br/>seq + ts] --> J[(WAL segment<br/>group commit)]
        J -- "after fsync" --> E[Matching engine<br/>pure, deterministic]
        E --> EV[Events]
    end

    EV -- "response to caller" --> G
    EV --> MD[Market-data hub<br/>bounded queue per subscriber]
    E -. "checkpoint" .-> SN[(Snapshots)]
    SN -. "recover: newest valid snapshot" .-> E
    J -. "recover: replay the tail" .-> E
```

Each market has its own worker, sequencer, WAL, snapshots and book; markets
share nothing ([ADR 1](docs/adr/0001-single-threaded-engine-per-market.md)).

### One order, end to end

```mermaid
sequenceDiagram
    participant Client
    participant Gateway
    participant Worker as Market worker
    participant WAL
    participant Engine
    participant Feed as WS subscribers

    Client->>Gateway: POST /markets/BTC-USDT/orders {"price": "64250.50", ...}
    Gateway->>Gateway: decimal to ticks/lots (off-grid is a 422)
    Gateway->>Worker: enqueue
    Worker->>Worker: drain up to batch_max requests
    Worker->>Worker: stamp seq + ts (order id = seq)
    Worker->>WAL: append the batch, then ONE fsync
    WAL-->>Worker: durable
    Worker->>Engine: process(seq, ts, command) for each
    Engine-->>Worker: OrderAccepted, Trade..., OrderCancelled
    Worker-->>Gateway: events for this order
    Gateway-->>Client: 200 {status, filled_quantity, events}
    Worker-)Feed: trades, then L2 depth if it changed
```

Nothing is acknowledged before it is on disk. While one fsync runs, the next
batch queues up behind it, so batches grow with load and no timer is needed
([ADR 2](docs/adr/0002-wal-format-and-fsync-policy.md)).

## Order book

Each side is a `SortedList` of price keys plus `dict[key, PriceLevel]`; each
level is an intrusive doubly linked FIFO of orders; the book keeps
`dict[order_id, node]`. Bid keys are negated prices, so on both sides
the smallest key (kept in `best_key`) is the best level and "crosses the limit" is one comparison.

| Operation | Complexity |
|---|---|
| Add at an existing price level | O(1) |
| Add at a new price level | O(log L) |
| Cancel (level stays non-empty) | O(1) |
| Cancel (last order at its level) | O(log L) |
| Best bid / ask | O(1) |
| Fill against the head of the best level | O(1) per fill |
| L2 depth, top *n* levels | O(n) |
| FOK fillability check | O(levels crossed), no mutation |

*L* is the number of distinct price levels on one side. A `deque` per level
would make cancel O(n) in the queue length; the linked list with an id index
is what makes it O(1).

## Order types and rules

| Feature | Behaviour |
|---|---|
| Limit | Matches at the resting price (price improvement for the taker); the remainder rests if GTC |
| Market | Sweeps the book; must be IOC or FOK, since a market order has no price to rest at |
| GTC / IOC / FOK | Rest / cancel the unfilled part / fill completely or reject with no trades |
| Post-only | Rejected if it would take liquidity; must be GTC |
| Self-trade prevention | `cancel_taker` (default), `cancel_maker`, `cancel_both`, `decrement` (take the smaller quantity off both orders, no trade), or `none` |
| Stop / stop-limit | `stop_price` parks the order off-book until the last trade price reaches it (buy: at or above, sell: at or below); cancellable while parked ([ADR 5](docs/adr/0005-stop-orders-and-amend.md)) |
| Amend | `PATCH` a resting order's price and remaining size; shrinking at the same price keeps queue position, anything else re-queues |
| Cancel | Owner only; cancelling a filled or unknown order is rejected |
| Iceberg | `display_quantity` shows that much at a time; a refilled slice joins the back of its level. Depth and trades never show the reserve. At most 1,000 slices |
| Good till date | `expire_at` (nanoseconds since the epoch); GTC orders and parked stops. Expiry is driven by command timestamps, so replay expires the same orders at the same point |
| Trailing stop | `trail_offset` keeps the stop that far behind the best last trade price; it starts at the first trade if there has been none |
| If-touched | `if_touched` makes `stop_price` fire the other way: a buy at or below it, a sell at or above (take profit, buy the dip) |
| Amend a stop | `PATCH /markets/{symbol}/stops/{order_id}` changes a parked stop's trigger, limit price, quantity or trail; one that is now reached fires at once |
| Minimum quantity | `min_quantity`: fill at least that much on arrival or reject; the rest behaves as usual |
| Post-only slide | `post_only_slide` with `post_only`: an order that would cross rests one tick behind the opposite best instead of being rejected |
| Post-only amend | `post_only` on an amend: refused, leaving the order as it was, if the new price would cross |
| Market-to-limit | `type: market_to_limit`: takes the best level, then rests at that price; rejected on an empty book |
| Maximum slippage | `max_slippage` stops a market order that far past the best price on arrival (for a stop: when it fires) |
| One cancels other | Orders of one account with the same `oco_group` cancel each other when one trades or triggers. Only one order of a group can rest; the others must be stops. A cancel by hand leaves the others |
| Reduce | `POST /markets/{symbol}/orders/{order_id}/reduce` takes a quantity off and keeps queue position; hidden iceberg lots go first |
| Day order | `time_in_force: day`: good till the next 00:00 UTC |

Every command produces an ordered list of events — `order_accepted`, `trade`,
`order_cancelled` (reason `user`, `unfilled`, `self_trade`, `expired`, `linked`,
`timer` or `operator`), `order_replaced`, `order_reduced`, `order_triggered`,
`stop_amended`, `cancel_timer_set`, `account_blocked`, `rules_changed`,
`order_rejected` (with a reason), `mode_changed` — each carrying the command's
`seq` and `ts`.

## Quickstart

```bash
uv sync --all-extras
uv run matching-engine serve            # http://127.0.0.1:8000/docs
```

```bash
# rest a sell, then take part of it with a market buy
curl -s localhost:8000/markets/BTC-USDT/orders -H 'content-type: application/json' \
  -d '{"account": 2, "side": "sell", "price": "64000.50", "quantity": "0.5"}'
curl -s localhost:8000/markets/BTC-USDT/orders -H 'content-type: application/json' \
  -d '{"account": 1, "side": "buy", "type": "market", "quantity": "0.2"}'

curl -s localhost:8000/markets/BTC-USDT/depth        # L2
curl -s localhost:8000/markets/BTC-USDT/book         # L3
curl -s -X DELETE 'localhost:8000/markets/BTC-USDT/orders/1?account=2'
# live feed: ws://localhost:8000/markets/BTC-USDT/ws
```

**Batches.** `POST /markets/{symbol}/batch/orders` takes `{"orders": [...]}` with
up to 100 order bodies; `PATCH` on the same path takes amends, each with
`order_id`, `account`, `price` and `quantity`. A batch is not a transaction:
every item is its own command and gets its own result, in order. They are queued
together, and one malformed item (422) or a queue without room for all of them
(503) sequences none.

`POST /markets/{symbol}/batch/cancel` takes `{"orders": [{"order_id", "account"}]}`
in the same way.

**Checking first.** `POST /markets/{symbol}/orders/check` takes an order body and
answers `{"ok", "reason"}`: what the engine would say now. Nothing is placed or
logged, and the book can move before the real order arrives.

**Over a WebSocket.** `WS /markets/{symbol}/orders/ws` takes the same commands
without an HTTP round trip each, one JSON message at a time:

```json
{"op": "place", "id": 1, "order": {"account": 1, "side": "buy", "price": "64000", "quantity": "0.1"}}
{"op": "amend", "id": 2, "order_id": 1, "account": 1, "price": "64001", "quantity": "0.1"}
{"op": "cancel", "id": 3, "order_id": 1, "account": 1}
```

Each gets one reply, `{"id", "status", "result"}` or `{"id", "status", "error"}`,
with the status and body the REST route would give. Commands are sequenced in the
order sent; up to 100 can be unanswered at once, so there is no need to wait.

**By client order id.** `DELETE` and `PATCH`
`/markets/{symbol}/client-orders/{client_order_id}?account=` cancel and amend
without knowing the order id.

Or with Docker: `docker compose up --build`. State lives in the
`engine-data` volume.

To inspect a market's files without changing them (after a crash, say):

```bash
uv run matching-engine verify data/BTC-USDT
```

It prints the snapshot used, the records replayed, any torn tail found, and
the state hash.

To see the book now, or right after any `seq` still on disk:

```bash
uv run matching-engine book data/BTC-USDT --seq 5000 --levels 10
```

To read the log itself, export it as JSON lines (also read-only):

```bash
uv run matching-engine export data/BTC-USDT                     # one command per line
uv run matching-engine export data/BTC-USDT --events --from-seq 5000
```

Prices and quantities are the engine's integer ticks and lots. The output
contains every account. It starts at the oldest segment still on disk (old ones
are pruned after checkpoints, and a clean shutdown checkpoints, so this can be
very little or nothing; a warning on stderr says where it starts). With
`--events`, lines older than the oldest usable snapshot have no `events`. To keep
a full history, set `ME_ARCHIVE_DIR`: segments then move to
`<dir>/<symbol>/wal/` instead of being deleted, and `export` reads that
directory too (`export <dir>/BTC-USDT`). Nothing ever deletes the archive.

```bash
uv run matching-engine trades data/BTC-USDT --market BTC-USDT:0.01:0.00001 > trades.csv
uv run matching-engine tail data/BTC-USDT --events     # follow a running market
```

`trades` writes every trade in the log as CSV (integers without `--market`).
`tail` prints new records as they are written, or from `--from-seq` on, until
interrupted. A record can show up a moment before its fsync has finished.

A running gateway holds a lock on each market's directory (a file named `lock`),
so a second one on the same `ME_DATA_DIR` refuses to start. The commands above
only read and do not need it.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ME_DATA_DIR` | `data` | One subdirectory per market: `wal/`, `snapshots/` |
| `ME_MARKETS` | `BTC-USDT:0.01:0.00001,ETH-USDT:0.01:0.0001` | `SYMBOL:TICK:LOT`, comma-separated |
| `ME_FSYNC` | `1` | `0` leaves flushing to the OS (ADR 2 says what that risks) |
| `ME_BATCH_MAX` | `512` | Commands per group commit |
| `ME_QUEUE_MAX` | `10000` | Pending commands per market before 503 |
| `ME_SNAPSHOT_EVERY` | `100000` | Commands between checkpoints |
| `ME_DEPTH_LEVELS` | `20` | L2 levels pushed over WebSocket |
| `ME_SUBSCRIBER_QUEUE` | `1000` | Messages buffered per subscriber before it is dropped |
| `ME_PRICE_BAND_PCT` | off | Refuse (422) a limit price further than this percentage from the last trade (a stop-limit: from its stop price). Nothing is checked before the first trade, and market orders have no price to check |
| `ME_MAX_ORDER_QTY` | off | `SYMBOL:QTY`, comma-separated: refuse (422) a larger order or amend |
| `ME_RATE_LIMIT` | off | New orders and amends per second, per account and market, with bursts of a second's worth; over it is a 429 with `Retry-After`. Cancels and reductions always pass |
| `ME_ARCHIVE_DIR` | off | Move log segments here instead of deleting them when recovery no longer needs them |
| `ME_REBUILD_HISTORY` | `0` | `1` refills trades and candles from the WAL at startup (see [Trades and candles](#trades-candles-and-ticker)) |
| `ME_ADMIN_TOKEN` | unset | Mounts the [admin routes](#halt-cancel-only-and-call-auction) behind this secret (16+ printable ASCII, no spaces) |
| `ME_ACCOUNT_API` | `0` | `1` mounts the [account routes](#account-routes), which have **no authentication** |

## Client order ids

Send `client_order_id` (1 to 36 of `A-Z a-z 0-9 . _ : -`) with a new order to
make it safe to retry after a timeout or a crash. A repeat from the same account
places nothing and returns the first answer with `"duplicate": true`, provided it
asks for the same order. A different order under a used id places nothing
either: it is rejected with `duplicate_client_order_id`. Each market remembers its
newest 100,000 ids, in the WAL and snapshots, so retries survive a restart; an
evicted id is treated as new.

## Trades, candles and ticker

`GET /markets/{symbol}/trades?limit=` returns the newest trades and
`GET /markets/{symbol}/candles?interval=&limit=` returns OHLCV candles (`1m`,
`5m`, `15m`, `1h`, `4h`, `1d`, aligned to UTC; intervals without trades are left
out). `GET /markets/{symbol}/ticker` gives the last price, best bid and ask, and
the last 24 hours' open, high, low, change, volume and trade count, to the
minute. All are public and carry no accounts.

`trades` pages with `after=` and `before=` (trade ids, excluded). `candles` takes
`start=` (included) and `end=` (excluded), nanoseconds, for the candles' start
times.

Two more views of the book: `GET /markets/{symbol}/depth?group=5` adds levels up
into steps of that price, never showing a price better than the real one, and
`GET /markets/{symbol}/estimate?side=&quantity=` says what a market order of that
size would fill, at what average and worst price, from the visible book.

The history is in memory and by default starts empty after a restart. Each market
keeps 10,000 trades and 10,080 one-minute candles, so the oldest longer candle
can be partial. With `ME_REBUILD_HISTORY=1` it is refilled at startup by
replaying the log, and about a week of log is then kept (plus a few extra
snapshots) instead of being pruned at each checkpoint. It only reaches as far
back as the log on disk, so it fills up from the time you turn it on, and
startup takes as long as replaying that log. The WAL is the durable record; see
`export`.

## Incremental L2 feed

`WS /markets/{symbol}/ws` pushes a full top-`n` depth whenever it changes. Add
`?feed=incremental` to receive one `l2_snapshot`, then `l2_update` messages with
only the levels that changed, as `[price, qty, orders]` for the new totals;
`orders` of 0 means the level left the top `n`. `trade` messages arrive on the
same stream. Every message after the snapshot has a `feed_seq` exactly one above
the previous one (`seq` is the engine's and has gaps): on a gap, reconnect for a
new snapshot. `feed_seq` restarts with the gateway.

## Trades and best-price feeds

`?feed=trades` sends only trades. `?feed=bbo` sends a `bbo` message with the best
`bid` and `ask`, each `[price, qty, orders]` or null, at first and whenever either
changes.

## Per-order (L3) feed

`WS /markets/{symbol}/ws?feed=orders` sends one `l3_snapshot` with every resting
order (`order_id`, `side`, `price`, visible `qty`; best first, oldest first),
then `l3_update` messages whose `changes` are `delete`, `change` (same queue
position) or `add` (to the back of the level at `price`; drop the id first if you
already have it). Apply them in the order given. `trade` messages and `feed_seq`
work as on the incremental feed. No accounts are sent. The snapshot is the whole
book, so it grows with it.

## Halt, cancel-only and call auction

Off unless `ME_ADMIN_TOKEN` is set.

```bash
curl -s localhost:8000/admin/markets/BTC-USDT/mode \
  -H "authorization: Bearer $ME_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"mode": "halted"}'
```

`cancel_only` rejects new orders and amends (`cancel_only`); `halted` rejects
cancels too (`market_halted`); `open` resumes. Rejections are ordinary 200
responses with `"status": "rejected"`. The change is sequenced and logged, so
commands queued ahead of it still run, and **the mode survives a restart**: a
halted market stays halted until a token is configured and it is reopened.

`auction` collects GTC limit orders without matching them, so the book may cross
(market, IOC, FOK and post-only orders are rejected, stops wait). Setting `open`
again uncrosses it at the single price that trades the most (then the smallest
imbalance, then nearest the last trade, then lowest), and fired stops follow.
Self-trade prevention is applied as each order arrives. In auction trades the
order with the higher id is reported as the taker. Meanwhile
`GET /markets/{symbol}/auction` shows the price and volume it would clear at now,
and the quantity left over on the heavier side.

Switching an auction to `halted` or `cancel_only` trades nothing: its orders and
stops wait, and the uncross happens when the market opens. `"reopen_after": 300` (seconds) makes any closed
mode end by itself; the time is in the log, so it holds across a restart.

`GET /markets` and `me_market_mode` show the current mode. A market whose queue
is full answers 503, to the admin route as well: retry.

### Other operator routes

All under `/admin/markets/{symbol}`, with the same token:

- `PUT /rules` replaces the market's rules; an empty body turns them all off:

  ```json
  {"max_open_orders": 200, "min_price": "1000", "max_price": "200000",
   "breaker": {"percent": "5", "window_seconds": 300, "mode": "halted", "pause_seconds": 60}}
  ```

  `max_open_orders` is per account, parked stops included. The price limits are
  absolute and also bound market orders. The breaker closes the market as soon as
  a trade is more than `percent` away from the first trade of the current window;
  parked stops wait, so it interrupts a cascade. Trades of the order that trips it
  stand. With `pause_seconds` 0 it stays closed until you reopen it.
- `PUT /blocks/{account}` cancels all the account has open and refuses its new
  orders and amends; `DELETE` lets it back.
- `DELETE /orders` cancels every order of every account, in any mode.
- `GET /controls` shows the mode, when it ends, the rules and the blocked accounts.
- `WS /events` is a drop copy: every event with its accounts, live only.

Rules and blocks are logged commands like the mode: replayed, and kept across
restarts ([ADR 7](docs/adr/0007-options-controls-and-time-in-the-log.md)).

This token protects only the admin routes. It is compared in constant time, but
it is one shared secret, not authentication for the rest of the gateway.

## Metrics

`GET /metrics` serves Prometheus text, one series per market: `me_commands_total`,
`me_batches_total`, `me_trades_total`, `me_rejects_total`,
`me_subscribers_dropped_total`, `me_last_seq`, `me_resting_orders`,
`me_parked_stops`, `me_queue_depth`, `me_subscribers`, `me_market_mode`,
`me_market_failed` and the histogram `me_commit_seconds`: how long a batch took from
its first log write to its last answer, fsync included.
Counters start at zero with the process. It holds no account data and is always
on; keep it off the public internet like the rest of the gateway.

## Account routes

Off by default. **The gateway has no authentication**: with
`ME_ACCOUNT_API=1`, anyone who can reach it can read and act on any account.
Enable it only behind something that authenticates the caller and checks which
account they may use.

- `WS /markets/{symbol}/accounts/{account}/ws`: a `subscribed` greeting, then
  that account's `fill` and `order_triggered` messages. Live only; nothing is
  replayed after a reconnect. With `?cancel_on_disconnect=true`, the account's
  orders on that market are cancelled when its last such socket closes, for any
  reason, a graceful gateway shutdown included. A crash cancels nothing, and a
  halted market refuses the cancel. With `?events=all` it also carries everything
  else that happens to the account's orders: accepted, amended, reduced, rejected,
  cancelled and why.
- `GET /markets/{symbol}/orders?account=`: open orders, parked stops included.
- `DELETE /markets/{symbol}/orders?account=`: cancel all of them, atomically:
  one command, one WAL record, one `seq`. Atomic per market, not across markets.
  `side=`, `min_price=` and `max_price=` (included) narrow it; with a price given,
  parked stops are left alone.
- `POST /markets/{symbol}/cancel-after?account=` with `{"seconds": 30}`: a dead
  man's switch. Everything the account has open is cancelled unless this is called
  again in time; 0 turns it off. The deadline is in the log and survives a restart;
  one that passes during a halt acts when the market reopens.
- `GET /markets/{symbol}/fills?account=&after=`: the account's fills among the
  newest 10,000 trades, each marked `maker` or `taker`.
- `GET /markets/{symbol}/orders/{order_id}/queue?account=`: how many orders and how
  much visible quantity stand ahead of it at its price.
- `GET /markets/{symbol}/client-orders/{client_order_id}?account=`: the next route,
  by client order id.
- `GET /markets/{symbol}/orders/{order_id}?account=`: `resting`, `pending`,
  `filled`, `cancelled` or `rejected`. Open orders are read from the engine and
  survive restarts. How an order ended is kept in memory only, for the newest
  10,000 closed orders per market; after that, or after a restart, it is a 404.

## Tests

```bash
make check     # ruff, ruff format --check, mypy --strict, pytest
```

| Suite | What it proves |
|---|---|
| `test_golden.py` + `tests/golden/*.json` | Exact event streams for partial fills, level sweeps, time priority, market and IOC remainders, FOK reject then fill, cancel after partial, cancel rejections, post-only, all three cancelling STP modes, validation |
| `test_properties.py` (Hypothesis) | After any random flow: the book is never crossed, levels and index agree, every accepted lot is filled, cancelled or still resting, no fill is worse than the taker's limit, and export/restore mid-flow changes nothing |
| `test_recovery.py` | The same WAL twice gives the same state hash; a truncated or corrupted last record is dropped and repaired; mid-log corruption and missing segments are refused; snapshot fallback; segment rolling and pruning |
| `test_crash.py` | A real writer process is killed (`TerminateProcess`/`SIGKILL`) mid-load; every acknowledged seq is recovered and the state matches an in-memory replay |
| `test_order_options.py`, `test_operations.py` | Every order option, timer, rule and operator command, in the engine alone |
| `test_feature_persistence.py` | A random flow of every command: replay, restarts and a snapshot before each command all give the same events and hash; the archive, the directory lock, damage near the end of a log |
| `test_compat.py` | Files written by 0.3 and 0.4.1 load, replay to the same hash and can be appended to |
| `test_gateway.py`, `test_marketdata.py` | REST contract, decimal handling, 422s, owner-only cancel, a restart resumes book and sequence, concurrent orders get unique seqs, a full queue gives 503, WebSocket snapshot then trades and depth, a slow subscriber is dropped |

## Benchmarks

Measured, not estimated. Machine: **Windows 11 (build 28000), Intel Core
i7-7700HQ @ 2.80 GHz (4 cores / 8 threads, laptop), 32 GB RAM, SATA SSD,
CPython 3.14.7**. Workload: `matching_engine.workload.order_flow(seed=42)`:
25% cancels, 5% market orders, the rest limit orders within 50 ticks of mid,
about 1 in 10 crossing. This laptop's results vary a lot between runs
(thermal throttling, background load), so two separate sessions are shown
and every figure is the median of several runs with its range.

**Engine, in-process** (`bench/bench_engine.py --orders 1000000`), 1M
commands, 189,443 trades, 411,172 orders resting at the end:

| | Session 1 | Session 2 |
|---|---|---|
| Throughput | 195,906–241,845 cmd/s (3 runs) | median 206,717 cmd/s (185,755–227,466, 5 runs) |
| Latency p50 | 3.1 µs | 4.6 µs |
| Latency p99 | 21.5 µs | 26.6 µs |
| Latency p99.9 | 45.1 µs | 104.4 µs |

**Recovery** (`bench/bench_recovery.py --events 1000000`), 56.0 MB of WAL,
7.1 MB snapshot. Recovery includes reading, checking every CRC and sequence
number, decoding and re-running the engine:

| | Session 1 (1 run) | Session 2 (median of 3, range) |
|---|---|---|
| Full replay, 1M records, no snapshot | 12.27 s | 21.56 s (12.04–22.47) |
| Snapshot at 900k + 100k-record tail | 3.31 s | 4.32 s (3.82–6.02) |

A separate spot check on an idle machine gave 6.9 s and 1.9 s, which shows
how much of the spread is the machine. The snapshot path is consistently
3–5× faster.

**WAL group commit** (append + `fsync` every *n* records):

| fsync every | Session 1 | Session 2 |
|---|---|---|
| 1 record | 906 rec/s | 741 rec/s |
| 64 records | 47,818 rec/s | 5,430 rec/s |
| 512 records | 171,843 rec/s | 80,938 rec/s |

**End to end over HTTP** (`bench/bench_gateway.py`: real uvicorn +
httptools on loopback, 2,000 sequential orders, then 20,000 orders from 64
connections spread over 4 client processes on the same machine):

| | 1 client p50 | p99 | p99.9 | 64 clients |
|---|---|---|---|---|
| fsync on | 3.8 ms | 7.1 ms | 10.0 ms | 894 orders/s |
| fsync off | 1.9 ms | 3.3 ms | 5.3 ms | 1,320 orders/s |

The engine does an order in microseconds; the gateway takes milliseconds. A
bare ASGI "hello" app measured about 1.3 ms per round trip on this machine, so
the HTTP stack (and the load generator sharing the CPU) is the ceiling, not
matching or the WAL. With fsync on, group commit keeps throughput within
about a third of fsync off. The next step is a binary protocol or a
process per market, not a faster book.

### Profiling

```bash
make profile                                    # cProfile -> profile.pstats
uv tool run snakeviz profile.pstats             # browse it
# flamegraph (Linux/macOS, or Windows as admin):
uv tool run py-spy record -o flame.svg -- python bench/bench_engine.py --orders 200000 --runs 1
```

## Roadmap

- **Rust core via PyO3.** Replace `engine.py`/`book.py` behind the same
  boundary (`process`, `export_state`, `restore`, `state_hash`), then publish
  both sets of numbers side by side. The golden, property and replay suites
  become the acceptance tests: same WAL in, same events and hash out.
- **A process per market**, fed over a ring buffer or shared-memory queue, so
  markets stop sharing one GIL (or run on a free-threaded interpreter).
- **Ledger integration:** place a hold before sequencing and settle on
  `trade` events, so an account cannot trade funds it does not have.
- **Replication:** acknowledge once a follower has the WAL record, to take
  the fsync out of the latency path without losing durability.

## Known limitations

- **No authentication, risk checks or balances**; see [SECURITY.md](SECURITY.md).
  The `account` field is trusted as sent. The optional price band and size
  limit are fat-finger guards, checked before sequencing, not risk management.
- **All markets share one Python process and GIL.** They share no state, so
  this limits aggregate throughput, not correctness.
- **Throughput is bounded by the HTTP stack**, not the engine; see the
  benchmarks.
- **Order ids are only checked for uniqueness among live orders** inside the
  engine; the gateway makes them globally unique by using the sequence number.
- **Tick and lot size are fixed per market**; changing them would
  reinterpret stored orders.
- **The default depth feed is a full top-*n* snapshot per change**: simple and
  impossible to drift, but heavier than the opt-in incremental one.
- **A checkpoint pauses its market while the snapshot is encoded**; only the
  file write runs off-thread.
- **The volatility breaker looks at one trade against the first of its window**,
  not a moving average: a slow drift across window boundaries does not trip it.

## Architecture decisions

1. [One single-threaded engine per market](docs/adr/0001-single-threaded-engine-per-market.md)
2. [WAL format, group commit and what a crash can lose](docs/adr/0002-wal-format-and-fsync-policy.md)
3. [Integer ticks and lots instead of floats or Decimal](docs/adr/0003-integer-ticks-and-lots.md)
4. [Python first, with a clean path to a Rust core](docs/adr/0004-python-first-with-a-rust-path.md)
5. [Stop orders trigger on last trade price; amend keeps priority only when shrinking](docs/adr/0005-stop-orders-and-amend.md)
6. [Client order ids, mass cancel and market modes live in the log](docs/adr/0006-client-ids-mass-cancel-and-modes-in-the-log.md)
7. [Order options, market controls and time all go through the log](docs/adr/0007-options-controls-and-time-in-the-log.md)

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[BSD-3-Clause](https://github.com/CtrlAltDevelop/matching-engine/blob/main/LICENSE) © 2026 Mohammad Zarif
