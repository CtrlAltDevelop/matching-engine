"""Market state that most markets do not have: rules, blocks, timers and linked orders.

An engine holds a :class:`Controls` only while something here is in use, so a
market that uses none of it pays one ``is None`` test per command.
"""

from __future__ import annotations

import msgspec

from matching_engine.domain import MarketRules


class ControlState(msgspec.Struct, frozen=True, omit_defaults=True):
    """:class:`Controls` as stored in a snapshot."""

    rules: MarketRules = MarketRules()
    blocked: list[int] = []
    timers: list[tuple[int, int]] = []  # (account, deadline)
    groups: list[tuple[int, int, list[int]]] = []  # (account, group, order ids)
    reopen_at: int = 0
    hold_stops: bool = False
    window_price: int = 0
    window_start: int = 0


_UNUSED = ControlState()


class Controls:
    __slots__ = (
        "_group_of",
        "blocked",
        "due",
        "groups",
        "hold_stops",
        "reopen_at",
        "rules",
        "timers",
        "window_price",
        "window_start",
    )

    def __init__(self, state: ControlState = _UNUSED) -> None:
        self.rules = state.rules
        self.blocked: dict[int, None] = dict.fromkeys(state.blocked)
        self.timers: dict[int, int] = dict(state.timers)  # account -> cancel-all deadline
        self.reopen_at = state.reopen_at  # when a timed mode ends, 0 if it does not
        self.hold_stops = state.hold_stops  # closed by a command that keeps stops parked
        # The breaker measures from the first trade price of the current window.
        self.window_price = state.window_price
        self.window_start = state.window_start
        # one-cancels-other: (account, group) -> its open orders
        self.groups: dict[tuple[int, int], dict[int, None]] = {}
        self._group_of: dict[int, tuple[int, int]] = {}
        for account, group, ids in state.groups:
            for order_id in ids:
                self.link(account, group, order_id)
        self.due = 0  # the earliest deadline above, 0 if none
        self.refresh()

    def export(self) -> ControlState | None:
        """The state to store, or ``None`` when nothing is in use."""
        state = ControlState(
            self.rules,
            list(self.blocked),
            list(self.timers.items()),
            [(account, group, list(ids)) for (account, group), ids in self.groups.items()],
            self.reopen_at,
            self.hold_stops,
            self.window_price,
            self.window_start,
        )
        return None if state == _UNUSED else state

    def in_use(self) -> bool:
        return bool(
            self.groups
            or self.blocked
            or self.timers
            or self.reopen_at
            or self.hold_stops
            or self.rules != _UNUSED.rules
        )

    def refresh(self) -> None:
        """Recompute ``due`` after a deadline changed."""
        deadlines = [*self.timers.values()]
        if self.reopen_at:
            deadlines.append(self.reopen_at)
        self.due = min(deadlines, default=0)

    def allows(self, price: int) -> bool:
        """Whether ``price`` is inside the market's price limits."""
        rules = self.rules
        return rules.min_price <= price and (not rules.max_price or price <= rules.max_price)

    def link(self, account: int, group: int, order_id: int) -> None:
        self.groups.setdefault((account, group), {})[order_id] = None
        self._group_of[order_id] = (account, group)

    def unlink(self, order_id: int) -> None:
        """Forget an order that is gone; the rest of its group stays linked."""
        key = self._group_of.pop(order_id, None)
        if key is not None:
            del self.groups[key][order_id]
            if not self.groups[key]:
                del self.groups[key]

    def dissolve(self, order_id: int) -> list[int]:
        """End the group ``order_id`` belongs to; return the other orders in it."""
        key = self._group_of.get(order_id)
        if key is None:
            return []
        ids = self.groups.pop(key)
        for linked in ids:
            del self._group_of[linked]
        return [linked for linked in ids if linked != order_id]
