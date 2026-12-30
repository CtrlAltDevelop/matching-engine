"""One asyncio task per market: the only code that touches that market's engine.

Per batch, the worker

1. drains up to ``batch_max`` queued requests without waiting,
2. stamps each one through the sequencer (order ids are the sequence number),
3. appends them all to the WAL and makes them durable with **one** fsync,
4. only then applies them to the engine, resolves each caller's future and
   hands the batch's events to the market-data hub.

Nothing is acknowledged before it is on disk, and while one fsync is in
flight the next batch fills up behind it — group commit falls out of the loop
shape rather than needing a timer.

The engine is mutated only between awaits, on the event-loop thread, so
request handlers may read it (depth, L3) without locks: they can never observe
a half-applied command.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from matching_engine.domain import CancelAll, Command, ExpireOrders, SequencedCommand
from matching_engine.engine import MatchingEngine
from matching_engine.events import Event, OrderRejected, Trade
from matching_engine.gateway.histogram import Histogram
from matching_engine.gateway.history import ClosedOrders, TradeHistory
from matching_engine.gateway.limits import Limits, RateLimiter
from matching_engine.gateway.marketdata import MarketDataHub
from matching_engine.journal import Journal, RecoveryReport
from matching_engine.market import MarketSpec
from matching_engine.sequencer import Sequencer
from matching_engine.snapshot import encode_snapshot

log = logging.getLogger(__name__)


class MarketUnavailableError(Exception):
    """The market cannot take the request: overloaded, stopping, or failed."""


@dataclass(slots=True)
class _Request:
    build: Build  # receives the seq, so a new order can use it as its id
    future: asyncio.Future[tuple[SequencedCommand, list[Event]]] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )


_STOP = object()
type Build = Callable[[int], Command]
EXPIRY_POLL_SECONDS = 0.2


class MarketWorker:
    def __init__(
        self,
        spec: MarketSpec,
        journal: Journal,
        engine: MatchingEngine,
        report: RecoveryReport,
        hub: MarketDataHub,
        *,
        batch_max: int,
        queue_max: int,
        snapshot_every: int,
        clock: Callable[[], int] = time.time_ns,
        track_closed: bool = False,
        limits: Limits | None = None,
        rate_limit: int = 0,
    ) -> None:
        self.spec = spec
        self.engine = engine
        self.hub = hub
        self.closed = ClosedOrders() if track_closed else None
        self.limits = limits or Limits()
        self.rate = RateLimiter(rate_limit) if rate_limit else None
        self.history = TradeHistory()
        self._journal = journal
        self._clock = clock
        self._expiry_task: asyncio.Task[None] | None = None
        self._sequencer = Sequencer(report.last_seq + 1, report.last_ts, clock)
        self._queue: asyncio.Queue[_Request | object] = asyncio.Queue(maxsize=queue_max)
        self._batch_max = batch_max
        self._snapshot_every = snapshot_every
        self._since_snapshot = report.replayed
        self._task: asyncio.Task[None] | None = None
        self._accepting = False
        self.failure: BaseException | None = None
        self._guards: dict[int, int] = {}  # account -> open cancel-on-disconnect sockets
        self._cancels: set[asyncio.Task[None]] = set()
        # Counted since this process started, for /metrics.
        self.commands = 0
        self.batches = 0
        self.trades = 0
        self.rejects = 0
        self.commit_seconds = Histogram()  # from a batch's first append to its last answer

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        self._journal.open(self._sequencer.next_seq)
        self._accepting = True
        self._task = asyncio.create_task(self._run(), name=f"market:{self.spec.symbol}")
        self._expiry_task = asyncio.create_task(self._expire_due())

    async def stop(self) -> None:
        """Finish everything already queued, checkpoint, and close the log."""
        if self._expiry_task is not None:
            self._expiry_task.cancel()
        if self._cancels:  # let disconnect cancels reach the log before the queue closes
            await asyncio.wait(self._cancels)
        self._accepting = False
        if self._task is not None and not self._task.done():
            await self._queue.put(_STOP)
            await self._task
        try:
            if self.failure is None:  # a failed log is left exactly as it was for inspection
                if self._since_snapshot:
                    await self._checkpoint()
                self._journal.close()
        finally:
            self._journal.unlock()

    async def submit(self, build: Build) -> tuple[SequencedCommand, list[Event]]:
        """Queue one command and wait until it is durable and applied."""
        return (await self.submit_many([build]))[0]

    async def submit_many(self, builds: list[Build]) -> list[tuple[SequencedCommand, list[Event]]]:
        """Queue commands back to back, all or none, and wait until they are applied."""
        if not self._accepting:
            raise MarketUnavailableError(f"{self.spec.symbol} is not accepting orders")
        if self._queue.maxsize - self._queue.qsize() < len(builds):
            raise MarketUnavailableError(f"{self.spec.symbol} is overloaded")
        requests = [_Request(build) for build in builds]
        for request in requests:
            self._queue.put_nowait(request)
        return await asyncio.gather(*(r.future for r in requests))

    def now(self) -> int:
        return self._clock()

    def guard(self, account: int) -> None:
        """Cancel the account's orders once every guarding connection has gone."""
        self._guards[account] = self._guards.get(account, 0) + 1

    def release(self, account: int) -> None:
        self._guards[account] -= 1
        if self._guards[account]:
            return
        del self._guards[account]
        task = asyncio.create_task(self._cancel_for(account))
        self._cancels.add(task)
        task.add_done_callback(self._cancels.discard)

    async def _cancel_for(self, account: int) -> None:
        # A full queue must not leave the orders behind: keep trying while the market runs.
        while self._accepting:
            try:
                _, events = await self.submit(lambda _seq: CancelAll(account))
            except MarketUnavailableError:
                await asyncio.sleep(EXPIRY_POLL_SECONDS)
                continue
            if any(type(e) is OrderRejected for e in events):
                log.warning("%s: cancel on disconnect refused, market halted", self.spec.symbol)
            return

    async def _expire_due(self) -> None:
        """Log an expiry when a good-till-date order is due and nothing else has arrived."""
        while True:
            await asyncio.sleep(EXPIRY_POLL_SECONDS)
            due = self.engine.next_expiry()
            if not due or due > self._clock():
                continue
            # a full or failed queue: the next command expires it, or the next poll
            with contextlib.suppress(MarketUnavailableError):
                await self.submit(lambda _seq: ExpireOrders())

    async def _run(self) -> None:
        batch: list[_Request] = []
        try:
            while True:
                item = await self._queue.get()
                stop = item is _STOP
                if not stop:
                    assert isinstance(item, _Request)
                    batch.append(item)
                while not stop and len(batch) < self._batch_max:
                    try:
                        item = self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if item is _STOP:
                        stop = True
                    else:
                        assert isinstance(item, _Request)
                        batch.append(item)
                if batch:
                    await self._commit(batch)
                    batch.clear()
                if self._since_snapshot >= self._snapshot_every:
                    await self._checkpoint()
                if stop:
                    return
        except Exception as exc:
            # Fail-stop: a market that cannot write its log must not keep matching.
            log.critical("market %s stopped: %r", self.spec.symbol, exc)
            self.failure = exc
            self._accepting = False
            for request in batch:
                if not request.future.done():
                    request.future.set_exception(MarketUnavailableError(str(exc)))
            self._fail_queued(exc)

    async def _commit(self, batch: list[_Request]) -> None:
        started = time.perf_counter()
        sequencer, journal = self._sequencer, self._journal
        stamped = [sequencer.stamp(r.build(sequencer.next_seq)) for r in batch]
        for sc in stamped:
            journal.append(sc)
        if journal.fsync:
            await asyncio.to_thread(journal.sync)
        else:
            journal.sync()
        engine = self.engine
        process = engine.process
        published: list[Event] = []
        for request, sc in zip(batch, stamped, strict=True):
            events = process(sc)
            published += events
            if not request.future.done():  # the caller may have disconnected
                # What time did to other orders on the way is not this caller's business.
                mine = events[engine.leading :] if engine.leading else events
                request.future.set_result((sc, mine))
        self.commit_seconds.observe(time.perf_counter() - started)
        self.commands += len(batch)
        self.batches += 1
        for event in published:
            if type(event) is Trade:
                self.trades += 1
            elif type(event) is OrderRejected:
                self.rejects += 1
        self.history.record(published)
        if self.closed is not None:
            self.closed.record(published, self.engine)
        self.hub.publish(published, self.engine)
        self._since_snapshot += len(batch)

    async def _checkpoint(self) -> None:
        blob = encode_snapshot(self.engine, self._sequencer.last_ts)
        await asyncio.to_thread(self._journal.checkpoint, blob, self.engine.last_seq)
        self._since_snapshot = 0

    def _fail_queued(self, exc: BaseException) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if isinstance(item, _Request) and not item.future.done():
                item.future.set_exception(MarketUnavailableError(str(exc)))
