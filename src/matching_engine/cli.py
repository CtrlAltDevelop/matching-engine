"""Command-line entry point: run the gateway, or inspect a market's files offline."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import msgspec

from matching_engine.domain import OPTIONAL_FIELDS, NewOrder, SequencedCommand
from matching_engine.events import Event, OrderAccepted, Trade
from matching_engine.journal import Journal, follow, last_seq, read_history, state_at
from matching_engine.market import MarketSpec
from matching_engine.snapshot import SnapshotError
from matching_engine.wal import WalCorruptionError


def serve(host: str, port: int, *, access_log: bool) -> None:
    import uvicorn  # noqa: PLC0415 - the gateway extra is optional for engine-only installs

    from matching_engine.gateway import create_app  # noqa: PLC0415

    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        log_level="info",
        access_log=access_log,
        http="httptools",
    )


def verify(market_dir: Path) -> int:
    """Recover a market read-only and print what was found. Exit 1 on corruption."""
    if not (market_dir / "wal").is_dir():
        print(json.dumps({"ok": False, "error": f"{market_dir}: not a market directory"}, indent=2))
        return 1
    try:
        engine, report = Journal(market_dir, fsync=False).recover(repair=False)
    except (WalCorruptionError, SnapshotError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    summary = {
        "ok": True,
        "report": msgspec.to_builtins(report),
        "state_hash": engine.state_hash(),
        "resting_orders": len(engine.book),
        "best_bid": engine.book.best_bid(),
        "best_ask": engine.book.best_ask(),
    }
    print(json.dumps(summary, indent=2))
    return 0


def export(market_dir: Path, *, events: bool, from_seq: int) -> int:
    """Print the log as JSON lines, read-only. Exit 1 if it is missing or damaged."""

    def write() -> None:
        for sc, caused in read_history(market_dir, events=events):
            if sc.seq >= from_seq:
                print(_line(sc, caused))

    return _guarded("export", write)


def tail(market_dir: Path, *, events: bool, from_seq: int | None) -> int:
    """Follow a log a gateway is writing, as JSON lines, until interrupted. Read-only."""

    def write() -> None:
        after = last_seq(market_dir) if from_seq is None else from_seq - 1
        engine = state_at(market_dir, after) if events else None
        for sc in follow(market_dir, after):
            print(_line(sc, engine.process(sc) if engine is not None else None), flush=True)

    try:
        return _guarded("tail", write)
    except KeyboardInterrupt:
        return 0


def trades(market_dir: Path, *, from_seq: int, spec: MarketSpec | None) -> int:
    """Print the trades in the log as CSV, read-only."""

    def rows() -> Iterator[Trade]:
        for sc, caused in read_history(market_dir, events=True):
            if sc.seq >= from_seq:
                yield from (e for e in caused or () if isinstance(e, Trade))

    def write() -> None:
        out = csv.writer(sys.stdout, lineterminator="\n")
        out.writerow(Trade.__struct_fields__)
        for t in rows():
            row = msgspec.structs.asdict(t)
            if spec is not None:
                row["price"] = spec.price(t.price)
                for name in ("qty", "maker_remaining", "taker_remaining"):
                    row[name] = spec.qty(row[name])
            out.writerow(row.values())

    return _guarded("trades", write)


def book(market_dir: Path, *, seq: int | None, levels: int) -> int:
    """Print the L2 book as it was right after ``seq`` (default: now). Read-only."""

    def write() -> None:
        engine = state_at(market_dir, last_seq(market_dir) if seq is None else seq)
        depth = engine.book.depth(levels)
        summary = {
            "seq": engine.last_seq,
            "mode": engine.mode,
            "last_trade_price": engine.last_trade_price or None,
            "resting_orders": len(engine.book),
            "parked_stops": len(engine.stops),
            "state_hash": engine.state_hash(),
        }
        print(json.dumps(summary | msgspec.to_builtins(depth), indent=2))

    return _guarded("book", write)


def _guarded(name: str, write: Callable[[], None]) -> int:
    """Run a command that prints from a market's files; exit 1 if they cannot be read."""
    try:
        write()
        sys.stdout.flush()
    except BrokenPipeError:
        # The reader has what it wanted (`| head`). Point stdout elsewhere so the
        # interpreter's final flush does not fail on the closed pipe.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError, WalCorruptionError, SnapshotError) as exc:
        print(f"{name} failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _line(sc: SequencedCommand, caused: list[Event] | None) -> str:
    line = {"seq": sc.seq, "ts": sc.ts, "command": _tagged(sc.command)}
    if caused is not None:
        line["events"] = [_tagged(e) for e in caused]
    return msgspec.json.encode(line).decode()


def _tagged(struct: msgspec.Struct) -> dict[str, object]:
    """Every field, defaults included, except those added later, which appear only when used.

    So the lines for other commands keep their shape from release to release.
    """
    if not isinstance(struct, NewOrder | OrderAccepted):
        fields: dict[str, object] = msgspec.to_builtins(struct)
        return fields
    fields = msgspec.structs.asdict(struct)
    for name in OPTIONAL_FIELDS:
        if not fields[name]:
            del fields[name]
    return {"type": struct.__struct_config__.tag} | fields


def _seq(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="matching-engine")
    commands = parser.add_subparsers(dest="command", required=True)
    serve_cmd = commands.add_parser("serve", help="run the HTTP/WebSocket gateway")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8000)
    serve_cmd.add_argument(
        "--access-log", action="store_true", help="log every request (costs throughput)"
    )
    verify_cmd = commands.add_parser("verify", help="check a market directory without repairing")
    verify_cmd.add_argument("market_dir", type=Path)
    export_cmd = commands.add_parser("export", help="print a market's log as JSON lines")
    export_cmd.add_argument("market_dir", type=Path)
    export_cmd.add_argument("--events", action="store_true", help="replay, and include events")
    export_cmd.add_argument("--from-seq", type=int, default=1, help="first seq to print")
    tail_cmd = commands.add_parser("tail", help="follow a running market's log as JSON lines")
    tail_cmd.add_argument("market_dir", type=Path)
    tail_cmd.add_argument("--events", action="store_true", help="replay, and include events")
    tail_cmd.add_argument("--from-seq", type=_seq, help="first seq to print (default: new ones)")
    trades_cmd = commands.add_parser("trades", help="print the trades in a market's log as CSV")
    trades_cmd.add_argument("market_dir", type=Path)
    trades_cmd.add_argument("--from-seq", type=int, default=1, help="first seq to print")
    trades_cmd.add_argument(
        "--market",
        type=MarketSpec.parse,
        metavar="SYMBOL:TICK:LOT",
        help="print decimals instead of ticks and lots",
    )
    book_cmd = commands.add_parser("book", help="print a market's book, now or at a past seq")
    book_cmd.add_argument("market_dir", type=Path)
    book_cmd.add_argument("--seq", type=_seq, help="right after this seq (default: the last)")
    book_cmd.add_argument("--levels", type=_seq, default=20, help="price levels per side")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "serve":
        serve(args.host, args.port, access_log=args.access_log)
        return 0
    if args.command == "export":
        return export(args.market_dir, events=args.events, from_seq=args.from_seq)
    if args.command == "tail":
        return tail(args.market_dir, events=args.events, from_seq=args.from_seq)
    if args.command == "trades":
        return trades(args.market_dir, from_seq=args.from_seq, spec=args.market)
    if args.command == "book":
        return book(args.market_dir, seq=args.seq, levels=args.levels)
    return verify(args.market_dir)


if __name__ == "__main__":
    sys.exit(main())
