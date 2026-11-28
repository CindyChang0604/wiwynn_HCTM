"""Per-replica WebSocket fan-out hub (DESIGN.md Q4.1–Q4.3).

    outbox --relay--> Redis channel hctm:event:{id} --> Hub (one per API replica)
                                                         └─> bounded queue per WebSocket

* ONE Redis subscription per replica, however many clients are connected: the
  hub pattern-subscribes to ``hctm:event:*`` and to the credential channel
  ``hctm:auth``. Messages for events with no local client are dropped after a
  dictionary lookup, before any JSON parsing.
* Each connection has a bounded queue (``WS_SEND_QUEUE_SIZE``). The reader never
  waits for a slow client: when a queue is full the backlog is discarded and the
  client gets ``resync_required`` (reload the seat map), so one slow consumer
  cannot delay anyone else or grow memory without bound.
* Heartbeats go through the same queue, so the ``seq`` they carry is never
  ahead of the messages already queued before them.
* Lost Redis connection: the hub reconnects with back-off and tells every
  client to resync, because messages published during the gap are gone.
"""

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field

from redis.asyncio import Redis

from app.auth.security import TokenClaims
from app.core.redis import get_redis

log = logging.getLogger("realtime")

EVENT_PATTERN = "hctm:event:*"
AUTH_CHANNEL = "hctm:auth"
ALERT_CHANNEL = "hctm:alerts"  # app/monitoring/alerts.py publishes here
# A payment result was applied to this order (payload: the order id); wakes
# GET /orders/{id}?wait=... on every replica (app/api/routers/orders.py).
ORDER_CHANNEL = "hctm:orders"
_EVENT_PREFIX = len("hctm:event:")

# WebSocket close codes (4000-4999 are application defined).
CLOSE_UNAUTHENTICATED = 4401  # missing/invalid token, or credentials revoked mid-stream
CLOSE_NOT_FOUND = 4404  # event does not exist or is not visible to this user
CLOSE_GOING_AWAY = 1001  # server shutting down


def dumps(message: dict) -> str:
    return json.dumps(message, separators=(",", ":"))


@dataclass(frozen=True)
class Close:
    """Queue item asking the sender to close the socket."""

    code: int
    reason: str


@dataclass(eq=False)
class Connection:
    event_id: int
    token: str
    claims: TokenClaims
    queue_size: int
    hello_seq: int = 0
    resyncs: int = 0
    queue: asyncio.Queue = field(init=False)
    recheck: asyncio.Event = field(init=False)  # set -> re-validate the token now
    closing: bool = False

    def __post_init__(self) -> None:
        self.queue = asyncio.Queue(maxsize=self.queue_size)
        self.recheck = asyncio.Event()

    def offer(self, data: str) -> None:
        """Queue a message without ever blocking the hub."""
        if self.closing:
            return
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            self._drain()
            self.resyncs += 1
            self.queue.put_nowait(dumps({"type": "resync_required", "reason": "slow_consumer"}))

    def close(self, code: int, reason: str) -> None:
        if self.closing:
            return
        self.closing = True
        self._drain()
        self.queue.put_nowait(Close(code, reason))

    def _drain(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()


class Hub:
    def __init__(self, redis: Redis | None = None) -> None:
        self._redis = redis
        self._by_event: dict[int, set[Connection]] = {}
        self._last_seq: dict[int, int] = {}
        self._reader: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self.reconnects = 0
        self._alert_listeners: set[asyncio.Queue] = set()
        self._order_waiters: dict[int, set[asyncio.Event]] = {}

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Start the Redis reader once; wait until it is subscribed."""
        if self._reader is None:
            self._reader = asyncio.create_task(self._read_forever(), name="ws-hub")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout=5)

    async def stop(self) -> None:
        for conn in self.connections():
            conn.close(CLOSE_GOING_AWAY, "server shutting down")
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
            self._reader = None

    # ------------------------------------------------------- order waiters
    @contextlib.contextmanager
    def watch_order(self, order_id: int):
        """Yield an Event set when a payment result for ``order_id`` is applied
        anywhere. Register BEFORE reading the order, so a result applied
        between the read and the wait is not missed."""
        ev = asyncio.Event()
        self._order_waiters.setdefault(order_id, set()).add(ev)
        try:
            yield ev
        finally:
            waiters = self._order_waiters.get(order_id)
            if waiters is not None:
                waiters.discard(ev)
                if not waiters:
                    del self._order_waiters[order_id]

    def _wake_order(self, data: str) -> None:
        try:
            order_id = int(data)
        except ValueError:
            return
        for ev in self._order_waiters.get(order_id, ()):
            ev.set()

    # ---------------------------------------------------------- connections
    def register(self, conn: Connection) -> None:
        self._by_event.setdefault(conn.event_id, set()).add(conn)

    def unregister(self, conn: Connection) -> None:
        conns = self._by_event.get(conn.event_id)
        if conns is not None:
            conns.discard(conn)
            if not conns:
                del self._by_event[conn.event_id]
                self._last_seq.pop(conn.event_id, None)

    def listen_alerts(self) -> asyncio.Queue:
        """Admin monitor streams receive every alert event of the system."""
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._alert_listeners.add(q)
        return q

    def stop_listening_alerts(self, q: asyncio.Queue) -> None:
        self._alert_listeners.discard(q)

    def connections(self) -> list[Connection]:
        return [c for conns in self._by_event.values() for c in conns]

    @property
    def connection_count(self) -> int:
        return sum(len(c) for c in self._by_event.values())

    def stats(self) -> dict:
        """Gauges for monitoring (Phase 6)."""
        return {
            "ws_connections": self.connection_count,
            "ws_events": len(self._by_event),
            "ws_resyncs": sum(c.resyncs for c in self.connections()),
            "redis_reconnects": self.reconnects,
        }

    def last_seq(self, event_id: int) -> int:
        return self._last_seq.get(event_id, 0)

    def heartbeat(self, conn: Connection) -> None:
        seq = max(self.last_seq(conn.event_id), conn.hello_seq)
        conn.offer(dumps({"type": "heartbeat", "event_id": conn.event_id, "seq": seq}))

    # ---------------------------------------------------------------- reader
    async def _read_forever(self) -> None:
        backoff = 0.2
        while True:
            pubsub = (self._redis or get_redis()).pubsub()
            try:
                await pubsub.psubscribe(EVENT_PATTERN)
                await pubsub.subscribe(AUTH_CHANNEL, ALERT_CHANNEL, ORDER_CHANNEL)
                if self._ready.is_set():  # this is a reconnect: messages were lost
                    self.reconnects += 1
                    self._resync_all("stream_interrupted")
                    for waiters in self._order_waiters.values():  # re-read, don't wait
                        for ev in waiters:
                            ev.set()
                self._ready.set()
                backoff = 0.2
                while True:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg is not None:
                        self._dispatch(msg["channel"], msg["data"])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("ws hub lost Redis; reconnecting in %.1fs", backoff, exc_info=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5.0)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

    def _dispatch(self, chan: str, data: str) -> None:
        if chan == AUTH_CHANNEL:
            self._on_credentials_changed(json.loads(data))
            return
        if chan == ORDER_CHANNEL:
            self._wake_order(data)
            return
        if chan == ALERT_CHANNEL:
            for q in list(self._alert_listeners):
                if q.full():
                    q.get_nowait()
                q.put_nowait(data)
            return
        try:
            event_id = int(chan[_EVENT_PREFIX:])
        except ValueError:
            return
        conns = self._by_event.get(event_id)
        if not conns:
            return
        seq = json.loads(data).get("seq")
        if seq is not None and seq > self._last_seq.get(event_id, 0):
            self._last_seq[event_id] = seq
        for conn in list(conns):
            conn.offer(data)  # the relay's JSON string, forwarded as-is

    def _resync_all(self, reason: str) -> None:
        msg = dumps({"type": "resync_required", "reason": reason})
        for conn in self.connections():
            conn.offer(msg)

    def _on_credentials_changed(self, change: dict) -> None:
        """Wake the affected streams so they re-validate now (DQ-5.1).

        The stream itself decides, with the same check every HTTP request
        uses, so a change that does not invalidate the token closes nothing.
        """
        sid, uid = change.get("sid"), change.get("uid")
        for conn in self.connections():
            if (sid is not None and conn.claims.session_id == sid) or (
                uid is not None and conn.claims.user_id == uid
            ):
                conn.recheck.set()


async def announce_credentials_changed(*, sid: str | None = None, uid: int | None = None) -> None:
    """Tell every replica's hub to drop affected streams. Best effort: each
    stream also re-validates its token on every heartbeat."""
    try:
        await get_redis().publish(AUTH_CHANNEL, dumps({"sid": sid, "uid": uid}))
    except Exception:
        log.warning("could not announce credential change; heartbeats will catch it")
