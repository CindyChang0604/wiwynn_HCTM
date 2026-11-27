"""Measure a sales-report export inside a 512 MB API container (F5-04).

    docker compose exec api python -m bench.seed_orders --orders 500000
    docker compose exec api python -m bench.bench_report --event <id printed above>

Runs inside an API container and downloads the report from THAT container
(localhost:8000), sampling every 50 ms:

* RSS of the API process (pid 1),
* the container's anonymous memory (cgroup ``memory.stat`` anon: what the
  512 MB limit can never reclaim),
* the container's total memory (cgroup ``memory.current``, which also counts
  page cache from writing the temporary file; cache is reclaimed before the
  limit is hit).

Then checks the file: sheets present and one detail row per paid order.
"""

import argparse
import asyncio
import os
import re
import tempfile
import time
import zipfile

import httpx

CGROUP = "/sys/fs/cgroup"


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def sample() -> dict[str, int]:
    out = {}
    status = _read("/proc/1/status") or ""
    m = re.search(r"VmRSS:\s+(\d+) kB", status)
    if m:
        out["rss"] = int(m.group(1)) * 1024
    stat = _read(f"{CGROUP}/memory.stat") or ""
    m = re.search(r"^anon (\d+)$", stat, re.M)
    if m:
        out["anon"] = int(m.group(1))
    cur = _read(f"{CGROUP}/memory.current")
    if cur:
        out["current"] = int(cur)
    limit = _read(f"{CGROUP}/memory.max")
    if limit and limit.strip().isdigit():
        out["limit"] = int(limit)
    return out


def count_rows(z: zipfile.ZipFile, member: str) -> int:
    """Count ``<row `` tags while streaming the sheet in 1 MB chunks. The tail
    of each chunk is carried into the next, so a tag split across a chunk
    boundary is still counted (without the carry, 450,000 rows counted as
    449,998: see AI_USAGE.md)."""
    rows, tail = 0, b""
    with z.open(member) as sheet:
        for chunk in iter(lambda: sheet.read(1 << 20), b""):
            buf = tail + chunk
            rows += buf.count(b"<row ")
            tail = buf[-4:]  # shorter than the tag: never counted twice
    return rows


def mb(n: int | None) -> str:
    return "n/a" if n is None else f"{n / 1024 / 1024:.0f} MB"


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--event", type=int, required=True)
    p.add_argument("--tz", default="Asia/Taipei")
    p.add_argument("--email", default="admin@hctm.local")
    p.add_argument("--password", default="Admin#2026")
    args = p.parse_args()

    async with httpx.AsyncClient(base_url="http://localhost:8000", timeout=600) as c:
        login = await c.post("/api/v1/auth/login",
                             json={"email": args.email, "password": args.password})  # fmt: skip
        login.raise_for_status()
        h = {"Authorization": f"Bearer {login.json()['access_token']}"}
        before = sample()
        peaks = dict(before)
        done = asyncio.Event()

        async def sampler() -> None:
            while not done.is_set():
                for k, v in sample().items():
                    peaks[k] = max(peaks.get(k, 0), v)
                await asyncio.sleep(0.05)

        task = asyncio.create_task(sampler())
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        start = time.perf_counter()
        first_byte = None
        async with c.stream("GET", f"/api/v1/events/{args.event}/reports/sales.xlsx",
                            params={"tz": args.tz}, headers=h) as r:  # fmt: skip
            r.raise_for_status()
            with open(path, "wb") as f:  # noqa: ASYNC230 (a benchmark, not the server)
                async for chunk in r.aiter_bytes():
                    if first_byte is None:
                        first_byte = time.perf_counter() - start
                    f.write(chunk)
        took = time.perf_counter() - start
        done.set()
        await task

    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        rows = count_rows(z, "xl/worksheets/sheet3.xml")
    size = os.path.getsize(path)
    os.remove(path)
    print(f"event {args.event}: {rows - 1:,} order rows, {size / 1024 / 1024:.1f} MB file, "
          f"{len([n for n in names if n.startswith('xl/worksheets/sheet')])} sheets")  # fmt: skip
    print(f"time: {took:.1f}s total ({first_byte:.1f}s until the first byte)")
    print(f"API process RSS : {mb(before.get('rss'))} before -> peak {mb(peaks.get('rss'))}")
    print(f"container anon  : {mb(before.get('anon'))} before -> peak {mb(peaks.get('anon'))}")
    print(f"container total : {mb(before.get('current'))} before -> peak "
          f"{mb(peaks.get('current'))} (includes reclaimable file cache)")  # fmt: skip
    print(f"container limit : {mb(before.get('limit'))}")


if __name__ == "__main__":
    asyncio.run(main())
