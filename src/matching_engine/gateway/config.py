"""Gateway settings, read from ``ME_*`` environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from matching_engine.market import MarketSpec

DEFAULT_MARKETS = "BTC-USDT:0.01:0.00001,ETH-USDT:0.01:0.0001"
MIN_TOKEN = 16


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path = Path("data")
    markets: tuple[MarketSpec, ...] = tuple(MarketSpec.parse(m) for m in DEFAULT_MARKETS.split(","))
    fsync: bool = True
    batch_max: int = 512  # commands per group commit
    queue_max: int = 10_000  # pending commands per market before new ones get 503
    snapshot_every: int = 100_000  # commands between checkpoints
    depth_levels: int = 20  # L2 levels pushed to WebSocket subscribers
    subscriber_queue: int = 1_000  # messages buffered per subscriber before it is dropped
    account_api: bool = False  # per-account routes; there is no authentication behind them
    price_band_pct: Decimal | None = None  # how far a limit may be from the last trade
    max_order_qty: Mapping[str, Decimal] = field(default_factory=dict)  # per symbol
    admin_token: str = field(default="", repr=False)  # empty: no admin route
    rebuild_history: bool = False  # replay the WAL at startup to refill trades and candles
    rate_limit: int = 0  # new orders and amends per second, account and market; 0: no limit
    archive_dir: Path | None = None  # keep log segments here instead of deleting them

    def __post_init__(self) -> None:
        for name in (
            "batch_max",
            "queue_max",
            "snapshot_every",
            "depth_levels",
            "subscriber_queue",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"ME_{name.upper()}: must be at least 1")
        if self.rate_limit < 0:
            raise ValueError("ME_RATE_LIMIT: must not be negative")
        symbols = [spec.symbol for spec in self.markets]
        if len(set(symbols)) != len(symbols):
            raise ValueError("ME_MARKETS: a symbol is listed twice")
        token = self.admin_token
        if token and not (len(token) >= MIN_TOKEN and token.isascii() and token.isprintable()):
            raise ValueError(
                f"ME_ADMIN_TOKEN: need at least {MIN_TOKEN} printable ASCII characters"
            )
        if " " in token:
            raise ValueError("ME_ADMIN_TOKEN: must not contain spaces")

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        defaults = cls()
        markets = env.get("ME_MARKETS")
        return cls(
            data_dir=Path(env.get("ME_DATA_DIR", str(defaults.data_dir))),
            markets=(
                tuple(MarketSpec.parse(m) for m in markets.split(",") if m.strip())
                if markets
                else defaults.markets
            ),
            fsync=env.get("ME_FSYNC", "1").lower() not in {"0", "false", "no", "off"},
            batch_max=int(env.get("ME_BATCH_MAX", defaults.batch_max)),
            queue_max=int(env.get("ME_QUEUE_MAX", defaults.queue_max)),
            snapshot_every=int(env.get("ME_SNAPSHOT_EVERY", defaults.snapshot_every)),
            depth_levels=int(env.get("ME_DEPTH_LEVELS", defaults.depth_levels)),
            subscriber_queue=int(env.get("ME_SUBSCRIBER_QUEUE", defaults.subscriber_queue)),
            account_api=env.get("ME_ACCOUNT_API", "0").lower() in {"1", "true", "yes", "on"},
            price_band_pct=_band(env.get("ME_PRICE_BAND_PCT", "")),
            max_order_qty=_max_qty(env.get("ME_MAX_ORDER_QTY", "")),
            admin_token=env.get("ME_ADMIN_TOKEN", ""),
            rebuild_history=env.get("ME_REBUILD_HISTORY", "0").lower()
            in {"1", "true", "yes", "on"},
            rate_limit=int(env.get("ME_RATE_LIMIT", defaults.rate_limit)),
            archive_dir=Path(archive) if (archive := env.get("ME_ARCHIVE_DIR")) else None,
        )


def _positive(name: str, text: str) -> Decimal:
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        value = Decimal(0)
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{name}: expected a positive number, got {text!r}")
    return value


def _band(text: str) -> Decimal | None:
    return _positive("ME_PRICE_BAND_PCT", text) if text else None


def _max_qty(text: str) -> dict[str, Decimal]:
    """Parse ``SYMBOL:QTY,SYMBOL:QTY``."""
    limits = {}
    for item in filter(str.strip, text.split(",")):
        symbol, _, qty = item.strip().partition(":")
        limits[symbol] = _positive("ME_MAX_ORDER_QTY", qty)
    return limits
