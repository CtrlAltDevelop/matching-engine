"""A seeded command stream that uses every order option, control and command there is."""

from __future__ import annotations

import random
from collections.abc import Iterator

from matching_engine.domain import (
    AmendStop,
    BlockAccount,
    CancelAll,
    CancelAllAfter,
    CancelMarket,
    CancelOrder,
    Command,
    ExpireOrders,
    MarketMode,
    MarketRules,
    NewOrder,
    OrderOptions,
    OrderType,
    ReduceOrder,
    ReplaceOrder,
    SelfTradePrevention,
    SetMode,
    SetRules,
    Side,
    TimeInForce,
)

ACCOUNTS = 6


def feature_flow(seed: int, count: int) -> Iterator[Command]:
    """``count`` commands whose order ids are their seqs, for a clock that counts 1, 2, 3..."""
    rng = random.Random(seed)
    stop = (1, 1)  # the newest stop order: its id and account
    for seq in range(1, count + 1):
        command = _order(rng, seq) if rng.random() < 0.7 else _other(rng, seq, *stop)
        if isinstance(command, NewOrder) and command.stop_price:
            stop = (command.order_id, command.account)
        yield command


def _order(rng: random.Random, seq: int) -> NewOrder:
    kind = rng.choice([OrderType.LIMIT] * 6 + [OrderType.MARKET, OrderType.MARKET_TO_LIMIT])
    is_limit, is_market = kind is OrderType.LIMIT, kind is OrderType.MARKET
    post_only = is_limit and rng.random() < 0.2
    is_stop = kind is not OrderType.MARKET_TO_LIMIT and rng.random() < 0.2
    options = OrderOptions(
        min_qty=rng.choice([0, 0, 2]) if is_limit and not post_only else 0,
        slide=post_only and rng.random() < 0.7,
        max_slippage=rng.choice([0, 3]) if is_market else 0,
        oco=rng.choice([0, 0, 1, 2, 3]),
        if_touched=is_stop and rng.random() < 0.5,
    )
    return NewOrder(
        seq,
        rng.randint(1, ACCOUNTS),
        rng.choice(list(Side)),
        rng.randint(90, 110) if is_limit else 0,
        rng.randint(1, 9),
        kind,
        TimeInForce.IOC if is_market else TimeInForce.GTC,
        post_only,
        rng.choice(list(SelfTradePrevention)),
        rng.randint(90, 110) if is_stop else 0,
        rng.choice(["", "", f"c{rng.randint(1, 500)}"]),
        expire_at=0 if is_market or rng.random() < 0.7 else seq + rng.randint(1, 60),
        options=None if options == OrderOptions() else options,
    )


def _other(rng: random.Random, seq: int, stop_id: int, stop_account: int) -> Command:
    account, order_id = rng.randint(1, ACCOUNTS), rng.randint(max(1, seq - 40), seq)
    price, soon = rng.randint(90, 110), seq + rng.randint(1, 20)
    closed = rng.choice([MarketMode.AUCTION, MarketMode.HALTED, MarketMode.CANCEL_ONLY])
    rules = MarketRules(
        max_open_orders=rng.choice([0, 8]),
        min_price=rng.choice([0, 92]),
        max_price=rng.choice([0, 108]),
        breaker_bps=500,
        breaker_window=10,
        breaker_mode=closed,
        breaker_pause=5,
    )
    common: list[Command] = [
        CancelOrder(order_id, account),
        ReplaceOrder(order_id, account, price, rng.randint(1, 9), post_only=rng.random() < 0.5),
        ReduceOrder(order_id, account, rng.randint(1, 4)),
        AmendStop(stop_id, stop_account, stop_price=price, qty=rng.randint(0, 5)),
        CancelAllAfter(account, rng.choice([0, soon])),
        ExpireOrders(),
    ]
    rare: list[Command] = [
        CancelAll(account, rng.choice([None, *Side]), min_price=rng.choice([0, 95])),
        CancelMarket(),
        BlockAccount(account, rng.random() < 0.3),
        SetMode(closed, until=soon, hold_stops=True),
        SetMode(MarketMode.OPEN, hold_stops=True),
        SetRules(rng.choice([MarketRules(), rules])),
    ]
    return rng.choice(common if rng.random() < 0.8 else rare)
