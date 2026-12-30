"""``/metrics`` in the Prometheus text exposition format, written by hand.

Every series is per market. Counters start at zero with the process.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from matching_engine.domain import MarketMode
from matching_engine.gateway.worker import MarketWorker

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_MODE_VALUE = {
    MarketMode.OPEN: 0,
    MarketMode.CANCEL_ONLY: 1,
    MarketMode.HALTED: 2,
    MarketMode.AUCTION: 3,
}

_METRICS: tuple[tuple[str, str, str, Callable[[MarketWorker], int]], ...] = (
    ("me_commands_total", "counter", "Commands sequenced and applied.", lambda w: w.commands),
    ("me_batches_total", "counter", "Group commits.", lambda w: w.batches),
    ("me_trades_total", "counter", "Trades.", lambda w: w.trades),
    ("me_rejects_total", "counter", "Commands or fired stops rejected.", lambda w: w.rejects),
    (
        "me_subscribers_dropped_total",
        "counter",
        "WebSocket subscribers dropped for falling behind.",
        lambda w: w.hub.dropped,
    ),
    ("me_last_seq", "gauge", "Last applied sequence number.", lambda w: w.engine.last_seq),
    ("me_resting_orders", "gauge", "Orders on the book.", lambda w: len(w.engine.book)),
    ("me_parked_stops", "gauge", "Stops waiting to trigger.", lambda w: len(w.engine.stops)),
    ("me_queue_depth", "gauge", "Commands waiting for the worker.", lambda w: w.queue_depth),
    ("me_subscribers", "gauge", "Open WebSocket subscriptions.", lambda w: w.hub.subscribers),
    (
        "me_market_mode",
        "gauge",
        "0 open, 1 cancel-only, 2 halted, 3 auction.",
        lambda w: _MODE_VALUE[w.engine.mode],
    ),
    ("me_market_failed", "gauge", "1 once a market has stopped.", lambda w: int(bool(w.failure))),
)


def render(workers: Iterable[MarketWorker]) -> str:
    workers = list(workers)
    lines = []
    for name, kind, text, read in _METRICS:
        lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
        lines += [f'{name}{{market="{_escape(w.spec.symbol)}"}} {read(w)}' for w in workers]
    lines += [
        "# HELP me_commit_seconds Time to log, sync and apply one batch.",
        "# TYPE me_commit_seconds histogram",
    ]
    for w in workers:
        market, seen = f'market="{_escape(w.spec.symbol)}"', w.commit_seconds
        counts = seen.cumulative()
        for bound, count in zip([*map(str, seen.bounds), "+Inf"], counts, strict=True):
            lines.append(f'me_commit_seconds_bucket{{{market},le="{bound}"}} {count}')
        lines.append(f"me_commit_seconds_sum{{{market}}} {seen.total}")
        lines.append(f"me_commit_seconds_count{{{market}}} {counts[-1]}")
    return "\n".join(lines) + "\n"


def _escape(label: str) -> str:
    return label.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
