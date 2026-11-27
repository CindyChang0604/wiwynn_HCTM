"""Reference client for the seat stream, and a CLI to watch one live.

    docker compose exec api python -m app.realtime.watch --event 1 \\
        --email viewer@hctm.local --password 'Viewer#2026'

The protocol a client must follow (the front end does the same):

1. ``GET /events/{id}/seats``  -> snapshot + its ``seq``.
2. Connect ``/ws/events/{id}?token=..&since_seq=<snapshot seq>``: the server
   replays anything committed since the snapshot, then streams live.
3. For each ``seats`` message (``SeatView.apply``):
   * seq <= mine        -> duplicate (at-least-once delivery): drop.
   * seq == mine + 1    -> apply.
   * seq >  mine + 1    -> gap: fetch ``/seat-changes?since_seq=<mine>``, then go on.
4. ``heartbeat`` with a seq above mine -> gap, same as above.
5. ``resync_required`` -> reload the snapshot (step 1).
6. Disconnected (not 4401/4404) -> reconnect with ``since_seq=<mine>``.
"""

import argparse
import asyncio
import contextlib
import json
from collections import Counter

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

FATAL_CLOSE = {4401, 4404}


class SeatView:
    """Client-side seat state kept exactly in step with the server's seq."""

    def __init__(self, snapshot: dict) -> None:
        self.reset(snapshot)

    def reset(self, snapshot: dict) -> None:
        self.seq: int = snapshot["seq"]
        self.status: dict[int, str] = {s["id"]: s["status"] for s in snapshot["seats"]}

    def apply(self, msg: dict) -> str:
        """Returns "applied", "duplicate", "gap", "resync" or "ignored"."""
        kind = msg.get("type")
        if kind == "seats":
            if msg["seq"] <= self.seq:
                return "duplicate"
            if msg["seq"] > self.seq + 1:
                return "gap"
            for seat_id in msg["seat_ids"]:
                self.status[seat_id] = msg["status"]
            self.seq = msg["seq"]
            return "applied"
        if kind == "heartbeat":
            return "gap" if msg["seq"] > self.seq else "ignored"
        if kind == "resync_required":
            return "resync"
        return "ignored"

    def counts(self) -> Counter:
        return Counter(self.status.values())


class SeatStream:
    """Keeps a ``SeatView`` current over reconnects, gaps and resyncs."""

    def __init__(self, http: httpx.AsyncClient, ws_base: str, event_id: int, token: str) -> None:
        self.http, self.ws_base, self.event_id, self.token = http, ws_base, event_id, token
        self.view: SeatView | None = None
        self.stats: Counter = Counter()
        self._ws = None

    @property
    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def load_snapshot(self) -> None:
        r = await self.http.get(f"/api/v1/events/{self.event_id}/seats", headers=self._auth)
        r.raise_for_status()
        if self.view is None:
            self.view = SeatView(r.json())
        else:
            self.view.reset(r.json())
        self.stats["snapshots"] += 1

    async def fill_gap(self) -> None:
        assert self.view is not None
        while True:
            r = await self.http.get(
                f"/api/v1/events/{self.event_id}/seat-changes",
                params={"since_seq": self.view.seq},
                headers=self._auth,
            )
            if r.status_code == 422:  # our seq is not one the server knows: start over
                await self.load_snapshot()
                return
            r.raise_for_status()
            page = r.json()
            for change in page["changes"]:
                self.view.apply(change)
            self.stats["gap_fills"] += 1
            if not page["has_more"]:
                return

    async def handle(self, msg: dict) -> str:
        assert self.view is not None
        outcome = self.view.apply(msg)
        if outcome == "gap":
            await self.fill_gap()
            outcome = self.view.apply(msg)  # the message that revealed the gap
        elif outcome == "resync":
            await self.load_snapshot()
        self.stats[outcome] += 1
        return outcome

    async def run(self, on_message=None, stop: asyncio.Event | None = None) -> None:
        """Stream until ``stop`` is set or the server refuses us (4401/4404)."""
        stop = stop or asyncio.Event()
        if self.view is None:
            await self.load_snapshot()
        backoff = 0.2
        while not stop.is_set():
            assert self.view is not None
            url = (f"{self.ws_base}/ws/events/{self.event_id}"
                   f"?token={self.token}&since_seq={self.view.seq}")  # fmt: skip
            try:
                async with connect(url) as ws:
                    self._ws = ws
                    self.stats["connects"] += 1
                    backoff = 0.2
                    async for raw in ws:
                        msg = json.loads(raw)
                        outcome = await self.handle(msg)
                        if on_message:
                            on_message(msg, outcome, self.view)
                        if stop.is_set():
                            return
            except ConnectionClosed as exc:
                if exc.rcvd is not None and exc.rcvd.code in FATAL_CLOSE:
                    raise
            except OSError:
                pass
            finally:
                self._ws = None
            if not stop.is_set():
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5.0)

    async def drop_connection(self) -> None:
        """Test hook: cut the socket as a flaky network would."""
        if self._ws is not None:
            self._ws.transport.abort()  # no close handshake: like a dropped link


async def _main() -> None:
    p = argparse.ArgumentParser(description="Watch an event's seat stream.")
    p.add_argument("--event", type=int, required=True)
    p.add_argument("--base", default="http://localhost:8000", help="API base URL")
    p.add_argument("--email", required=True)
    p.add_argument("--password", required=True)
    args = p.parse_args()

    async with httpx.AsyncClient(base_url=args.base) as http:
        r = await http.post("/api/v1/auth/login",
                            json={"email": args.email, "password": args.password})  # fmt: skip
        r.raise_for_status()
        stream = SeatStream(http, args.base.replace("http", "ws", 1), args.event,
                            r.json()["access_token"])  # fmt: skip

        def show(msg: dict, outcome: str, view: SeatView) -> None:
            if msg["type"] == "heartbeat":
                return
            print(f"[{outcome:9}] seq={view.seq:<6} {json.dumps(msg)}  {dict(view.counts())}")

        await stream.run(on_message=show)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main())
