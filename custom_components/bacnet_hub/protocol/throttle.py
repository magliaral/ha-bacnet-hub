"""Per-device admission control for the hub's confirmed BACnet requests.

bacpypes3 0.1.1 hands every confirmed request to the network at once
(``Application.request``: "There is no throttling") and spins forever once
all 256 invoke ids towards one address are in use. ``PeerThrottle`` sits in
front of ``Application.request``: requests wait in a queue per destination
and reach bacpypes3 only when a slot is free, so invoke ids are assigned at
admission. Results, errors and aborts are passed on unchanged.

Rules, per destination:

* Requests are admitted by class (``RequestClass``), first in first out
  within a class. A request that has waited ``AGING_SECONDS`` moves up one
  class per period, so every request is admitted in bounded time.
* At most ``OWN_LIMIT`` background requests (renew, subscribe, poll, bulk)
  and at most ``PEER_LIMIT`` requests of any class are in flight.
* A caller that stops waiting (cancel, answer deadline) does not free its
  slot: the transaction runs until bacpypes3 ends it, so its invoke id cannot
  be reused while the device may still answer it.
* An unsubscribe waits for a subscribe or renewal of the same subscription
  that is in flight and withdraws queued ones.
* After a request ends without any answer (local noResponse abort), further
  requests fail at once for ``SILENCE_SECONDS``; any packet from the device
  lifts this. Writes and the hub's own COV notifications are always sent.
  An unanswered ReadPropertyMultiple or GetEventInformation does not count:
  a device may drop these services while it answers all others.
* The time of the last packet from a destination and of the first request
  it left unanswered since then are kept for the hub's reachability check
  (``contact``); an unanswered GetEventInformation does not count there
  either.
* Confirmed COV notifications to a subscriber keep only the newest queued
  notification per monitored object; the replaced one is cancelled (only
  bacpypes3's ``cov_confirmation`` callback waits for it).
* Requests that are withdrawn or still open when the throttle closes end
  with ``RequestDropped``, so a caller's task is never cancelled from here.

The number of points or subscriptions is never limited here, only the number
of requests in flight.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import itertools
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, NamedTuple

from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    ConfirmedCOVNotificationRequest,
    GetEventInformationRequest,
    ReadPropertyMultipleRequest,
    SubscribeCOVPropertyRequest,
    SubscribeCOVRequest,
    WritePropertyRequest,
)


class RequestClass(IntEnum):
    """Admission order of confirmed requests; lower values go first."""

    INTERACTIVE = 0
    """Writes and the reads a user's command waits for (readbacks)."""
    NOTIFY = 1
    """Confirmed COV notifications to the hub's own subscribers."""
    UNSUBSCRIBE = 2
    RENEW = 3
    SUBSCRIBE = 4
    POLL = 5
    BULK = 6
    """Point import, object list, device data."""


_BACKGROUND = frozenset(
    {RequestClass.RENEW, RequestClass.SUBSCRIBE, RequestClass.POLL, RequestClass.BULK}
)

OWN_LIMIT = 4
"""Background requests in flight per device."""
PEER_LIMIT = 16
"""Requests of any class in flight per device."""
AGING_SECONDS = 30.0
SILENCE_SECONDS = 30.0
WATCHDOG_SECONDS = 60.0
"""Safety net for a transaction bacpypes3 never ends (it ends an unanswered
one after apduTimeout x (retries + 1), 12 s with its defaults)."""
NOTIFY_QUEUE_LIMIT = 64
"""Queued COV notifications per subscriber; the oldest is dropped beyond."""


class PeerSilentError(TimeoutError):
    """Not sent: the device has not answered recently.

    ``retry_after`` is the time in seconds until the device may be asked
    again (earlier if it sends anything).
    """

    def __init__(self, retry_after: float) -> None:
        super().__init__("device did not answer recently")
        self.retry_after = retry_after


class RequestDropped(TimeoutError):
    """Not answered: withdrawn by an unsubscribe, or the hub is shutting down."""


_marked_class: contextvars.ContextVar[RequestClass | None] = contextvars.ContextVar(
    "bacnet_hub_request_class", default=None
)
_answer_timeout: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "bacnet_hub_answer_timeout", default=None
)


@contextlib.contextmanager
def request_class(value: RequestClass) -> Iterator[None]:
    """Admit the requests sent in this block with the given class.

    Writes, COV notifications and (un)subscribe requests are classified by
    their type; only a renewal needs marking to be told from a subscribe.
    """
    token = _marked_class.set(value)
    try:
        yield
    finally:
        _marked_class.reset(token)


@contextlib.contextmanager
def answer_timeout(seconds: float) -> Iterator[None]:
    """Stop waiting when no answer came ``seconds`` after sending.

    The wait ends with ``TimeoutError``; time spent queued does not count.
    The transaction itself (and its slot) lasts until bacpypes3 ends it.
    """
    token = _answer_timeout.set(seconds)
    try:
        yield
    finally:
        _answer_timeout.reset(token)


def _is_cancellation(apdu: Any) -> bool:
    # No lifetime and no issueConfirmedNotifications cancels a subscription
    # (ASHRAE 135 clauses 13.14.1 and 13.15.1).
    return (
        getattr(apdu, "lifetime", None) is None
        and getattr(apdu, "issueConfirmedNotifications", None) is None
    )


def classify_request(apdu: Any, marked: RequestClass | None = None) -> RequestClass:
    """Admission class of a confirmed request."""
    if isinstance(apdu, WritePropertyRequest):
        return RequestClass.INTERACTIVE
    if isinstance(apdu, ConfirmedCOVNotificationRequest):
        return RequestClass.NOTIFY
    if isinstance(apdu, (SubscribeCOVRequest, SubscribeCOVPropertyRequest)):
        if _is_cancellation(apdu):
            return RequestClass.UNSUBSCRIBE
        return RequestClass.RENEW if marked is RequestClass.RENEW else RequestClass.SUBSCRIBE
    return RequestClass.BULK if marked is None else marked


def _subscription_key(apdu: Any) -> tuple[Any, Any, Any] | None:
    if not isinstance(
        apdu,
        (SubscribeCOVRequest, SubscribeCOVPropertyRequest, ConfirmedCOVNotificationRequest),
    ):
        return None
    return (
        apdu.pduDestination,
        apdu.subscriberProcessIdentifier,
        apdu.monitoredObjectIdentifier,
    )


def is_local_no_response(err: BaseException | None) -> bool:
    """bacpypes3 ended the transaction because the device never answered."""
    return (
        isinstance(err, AbortPDU)
        and not err.apduSrv
        and err.apduAbortRejectReason == AbortReason.noResponse
    )


@dataclass(eq=False)
class _Request:
    apdu: Any
    outer: asyncio.Future
    cls: RequestClass
    seq: int
    queued_at: float
    key: tuple[Any, Any, Any] | None
    answer_timeout: float | None
    inner: asyncio.Future | None = None
    timers: list[asyncio.TimerHandle] = field(default_factory=list)
    expired: bool = False

    @property
    def obeys_silence(self) -> bool:
        return self.cls is not RequestClass.NOTIFY and not isinstance(
            self.apdu, WritePropertyRequest
        )

    @property
    def tells_reachability(self) -> bool:
        # Notifications go to a subscriber, not to a polled device; a device
        # may drop GetEventInformation while it answers everything else.
        return self.cls is not RequestClass.NOTIFY and not isinstance(
            self.apdu, GetEventInformationRequest
        )

    @property
    def silences_peer(self) -> bool:
        # Likewise for ReadPropertyMultiple; an unanswered one still counts
        # for the reachability check.
        return self.tells_reachability and not isinstance(self.apdu, ReadPropertyMultipleRequest)


@dataclass
class PeerStats:
    sent: int = 0
    refused_silent: int = 0
    answer_timeouts: int = 0
    watchdog_expired: int = 0
    notifications_dropped: int = 0
    peak_in_flight: int = 0
    peak_queued: int = 0


class PeerContact(NamedTuple):
    """Seconds since the last packet from a destination and since the first
    request it left unanswered after that (None if there was none), and the
    number of requests it left unanswered since that packet."""

    heard_ago: float | None
    unanswered_for: float | None
    unanswered_requests: int = 0


class _Peer:
    def __init__(self) -> None:
        self.queues: dict[RequestClass, deque[_Request]] = {cls: deque() for cls in RequestClass}
        self.in_flight: set[_Request] = set()
        self.silent_until = 0.0
        self.heard_at: float | None = None
        self.unanswered_since: float | None = None
        self.unanswered = 0
        self.stats = PeerStats()

    @property
    def queued(self) -> int:
        return sum(len(queue) for queue in self.queues.values())

    @property
    def own_in_flight(self) -> int:
        return sum(1 for entry in self.in_flight if entry.cls in _BACKGROUND)


class PeerThrottle:
    """Queues confirmed requests per destination; see the module docstring.

    ``send`` is bacpypes3's ``Application.request``: it assigns the invoke id
    and returns the future of the transaction.
    """

    def __init__(
        self,
        send: Callable[[Any], asyncio.Future],
        *,
        clock: Callable[[], float] = time.monotonic,
        watchdog_seconds: float = WATCHDOG_SECONDS,
    ) -> None:
        self._send_fn = send
        self._clock = clock
        self._watchdog_seconds = watchdog_seconds
        self._peers: dict[Any, _Peer] = {}
        self._seq = itertools.count()
        self._closed = False

    # ----- public

    def request(self, apdu: Any) -> asyncio.Future:
        """Queue a confirmed request; returns the future the caller awaits."""
        outer = asyncio.get_running_loop().create_future()
        if self._closed:
            outer.set_exception(RequestDropped("hub is shutting down"))
            return outer
        cls = classify_request(apdu, _marked_class.get())
        peer = self._peers.setdefault(apdu.pduDestination, _Peer())
        now = self._clock()
        entry = _Request(
            apdu=apdu,
            outer=outer,
            cls=cls,
            seq=next(self._seq),
            queued_at=now,
            key=_subscription_key(apdu),
            answer_timeout=_answer_timeout.get(),
        )
        if entry.obeys_silence and now < peer.silent_until:
            peer.stats.refused_silent += 1
            outer.set_exception(PeerSilentError(peer.silent_until - now))
            return outer
        if cls is RequestClass.NOTIFY and self._coalesce(peer, entry):
            return outer
        if cls is RequestClass.UNSUBSCRIBE:
            self._withdraw_subscribes(peer, entry.key)
        peer.queues[cls].append(entry)
        peer.stats.peak_queued = max(peer.stats.peak_queued, peer.queued)
        outer.add_done_callback(lambda _fut, peer=peer, entry=entry: self._outer_done(peer, entry))
        self._pump(peer)
        return outer

    def heard_from(self, address: Any) -> None:
        """A packet from ``address`` arrived: it is not silent."""
        peer = self._peers.get(address)
        if peer is not None:
            peer.silent_until = 0.0
            peer.heard_at = self._clock()
            peer.unanswered_since = None
            peer.unanswered = 0

    def contact(self, address: Any) -> PeerContact | None:
        """Reachability of a destination; None before the first request."""
        peer = self._peers.get(address)
        if peer is None:
            return None
        now = self._clock()
        return PeerContact(
            None if peer.heard_at is None else now - peer.heard_at,
            None if peer.unanswered_since is None else now - peer.unanswered_since,
            peer.unanswered,
        )

    def close(self) -> None:
        """End every queued and running request."""
        self._closed = True
        for peer in self._peers.values():
            for queue in peer.queues.values():
                while queue:
                    self._drop(queue.popleft().outer, "hub is shutting down")
            for entry in list(peer.in_flight):
                self._cancel_timers(entry)
                self._drop(entry.outer, "hub is shutting down")
                if entry.inner is not None:
                    entry.inner.cancel()
            peer.in_flight.clear()

    def snapshot(self) -> dict[Any, dict[str, Any]]:
        """Counters per destination address (for diagnostics)."""
        now = self._clock()
        return {
            address: {
                "queued": peer.queued,
                "in_flight": len(peer.in_flight),
                "silent": now < peer.silent_until,
                **vars(peer.stats),
            }
            for address, peer in self._peers.items()
        }

    # ----- queueing

    def _coalesce(self, peer: _Peer, entry: _Request) -> bool:
        """Replace a queued notification for the same object; True if done."""
        queue = peer.queues[RequestClass.NOTIFY]
        for queued in queue:
            if queued.key == entry.key:
                stale = queued.outer
                queued.apdu, queued.outer = entry.apdu, entry.outer
                entry.outer.add_done_callback(
                    lambda _fut, peer=peer, queued=queued: self._outer_done(peer, queued)
                )
                peer.stats.notifications_dropped += 1
                stale.cancel()
                return True
        if len(queue) >= NOTIFY_QUEUE_LIMIT:
            peer.stats.notifications_dropped += 1
            queue.popleft().outer.cancel()
        return False

    def _withdraw_subscribes(self, peer: _Peer, key: Any) -> None:
        for cls in (RequestClass.RENEW, RequestClass.SUBSCRIBE):
            queue = peer.queues[cls]
            for queued in [queued for queued in queue if queued.key == key]:
                queue.remove(queued)
                self._drop(queued.outer, "withdrawn by an unsubscribe")

    @staticmethod
    def _drop(outer: asyncio.Future, reason: str) -> None:
        if not outer.done():
            outer.set_exception(RequestDropped(reason))

    def _outer_done(self, peer: _Peer, entry: _Request) -> None:
        # A caller that gives up while queued leaves without sending; once
        # sent, the slot stays taken until the transaction ends.
        queue = peer.queues[entry.cls]
        if entry.outer.cancelled() and entry in queue:
            queue.remove(entry)

    # ----- admission

    def _subscribe_in_flight(self, peer: _Peer, key: Any) -> bool:
        return any(
            entry.key == key
            and entry.cls in (RequestClass.RENEW, RequestClass.SUBSCRIBE)
            for entry in peer.in_flight
        )

    def _head(self, peer: _Peer, cls: RequestClass) -> _Request | None:
        queue = peer.queues[cls]
        if cls is not RequestClass.UNSUBSCRIBE:
            return queue[0] if queue else None
        for entry in queue:
            if not self._subscribe_in_flight(peer, entry.key):
                return entry
        return None

    def _next(self, peer: _Peer) -> _Request | None:
        now = self._clock()
        own_full = peer.own_in_flight >= OWN_LIMIT
        best: _Request | None = None
        best_rank: tuple[int, int] | None = None
        for cls in RequestClass:
            if own_full and cls in _BACKGROUND:
                continue
            entry = self._head(peer, cls)
            if entry is None:
                continue
            aged = int((now - entry.queued_at) // AGING_SECONDS)
            rank = (max(0, int(cls) - aged), entry.seq)
            if best_rank is None or rank < best_rank:
                best, best_rank = entry, rank
        return best

    def _pump(self, peer: _Peer) -> None:
        while not self._closed and len(peer.in_flight) < PEER_LIMIT:
            entry = self._next(peer)
            if entry is None:
                return
            peer.queues[entry.cls].remove(entry)
            if entry.outer.done():
                continue  # cancelled; its done callback has not run yet
            self._send(peer, entry)

    def _send(self, peer: _Peer, entry: _Request) -> None:
        try:
            inner = self._send_fn(entry.apdu)
        except Exception as err:  # noqa: BLE001 - handed to the caller
            entry.outer.set_exception(err)
            return
        entry.inner = inner
        peer.in_flight.add(entry)
        peer.stats.sent += 1
        peer.stats.peak_in_flight = max(peer.stats.peak_in_flight, len(peer.in_flight))
        loop = asyncio.get_running_loop()
        entry.timers.append(loop.call_later(self._watchdog_seconds, self._expire, entry))
        if entry.answer_timeout is not None:
            entry.timers.append(
                loop.call_later(entry.answer_timeout, self._answer_overdue, peer, entry)
            )
        inner.add_done_callback(
            lambda _fut, peer=peer, entry=entry: self._inner_done(peer, entry)
        )

    # ----- completion

    @staticmethod
    def _cancel_timers(entry: _Request) -> None:
        for timer in entry.timers:
            timer.cancel()
        entry.timers.clear()

    def _expire(self, entry: _Request) -> None:
        entry.expired = True
        if entry.inner is not None:
            entry.inner.cancel()

    def _answer_overdue(self, peer: _Peer, entry: _Request) -> None:
        if not entry.outer.done():
            peer.stats.answer_timeouts += 1
            entry.outer.set_exception(TimeoutError("no answer in time"))

    def _inner_done(self, peer: _Peer, entry: _Request) -> None:
        self._cancel_timers(entry)
        if entry not in peer.in_flight:
            return  # closed; close() cancelled the inner future
        peer.in_flight.discard(entry)
        inner, outer = entry.inner, entry.outer
        assert inner is not None
        if inner.cancelled():
            if entry.expired:
                peer.stats.watchdog_expired += 1
                self._drop(outer, "transaction never ended")
            else:
                self._drop(outer, "transaction cancelled")
        else:
            err = inner.exception()
            if not outer.done():
                if err is None:
                    outer.set_result(inner.result())
                else:
                    outer.set_exception(err)
            if is_local_no_response(err) and entry.tells_reachability:
                if peer.unanswered_since is None:
                    peer.unanswered_since = self._clock()
                peer.unanswered += 1
                if entry.silences_peer:
                    self._silence(peer)
        self._pump(peer)

    def _silence(self, peer: _Peer) -> None:
        peer.silent_until = self._clock() + SILENCE_SECONDS
        for queue in peer.queues.values():
            for entry in [entry for entry in queue if entry.obeys_silence]:
                queue.remove(entry)
                if not entry.outer.done():
                    peer.stats.refused_silent += 1
                    entry.outer.set_exception(PeerSilentError(SILENCE_SECONDS))
