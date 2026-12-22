"""Command-line entry point: run the gateway, or inspect a market's files offline."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import msgspec

from matching_engine.domain import OPTIONAL_FIELDS
from matching_engine.journal import Journal, read_history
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
    try:
        for sc, caused in read_history(market_dir, events=events):
            if sc.seq < from_seq:
                continue
            line = {"seq": sc.seq, "ts": sc.ts, "command": _tagged(sc.command)}
            if caused is not None:
                line["events"] = [_tagged(e) for e in caused]
            print(msgspec.json.encode(line).decode())
        sys.stdout.flush()
    except BrokenPipeError:
        # The reader has what it wanted (`| head`). Point stdout elsewhere so the
        # interpreter's final flush does not fail on the closed pipe.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, WalCorruptionError, SnapshotError) as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _tagged(struct: msgspec.Struct) -> dict[str, object]:
    """Every field, defaults included (``to_builtins`` would omit some).

    The order-type fields added in 0.4 appear only when used, so lines for
    other orders keep their shape.
    """
    fields = msgspec.structs.asdict(struct)
    for name in OPTIONAL_FIELDS:
        if not fields.get(name, 1):
            del fields[name]
    return {"type": struct.__struct_config__.tag} | fields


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
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "serve":
        serve(args.host, args.port, access_log=args.access_log)
        return 0
    if args.command == "export":
        return export(args.market_dir, events=args.events, from_seq=args.from_seq)
    return verify(args.market_dir)


if __name__ == "__main__":
    sys.exit(main())
