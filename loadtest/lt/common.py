"""Shared pieces of the load generators: fixture, latency histograms, reports.

Latency is recorded in a fixed histogram (0.1 ms buckets up to 1 s, then
1 ms buckets up to 60 s), so millions of samples cost a few hundred KB per
process, and histograms from several processes merge by adding counts.
"""

import json
import math
import os
import time
from collections import Counter
from dataclasses import dataclass, field

FINE_MS, FINE_STEP = 1000.0, 0.1  # 0-1 s in 0.1 ms steps
COARSE_MS = 60_000.0  # 1-60 s in 1 ms steps
_FINE = int(FINE_MS / FINE_STEP)
_BUCKETS = _FINE + int(COARSE_MS - FINE_MS) + 1


def load_fixture(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def base_url() -> str:
    return os.environ.get("LT_BASE_URL", "http://proxy").rstrip("/")


@dataclass
class Hist:
    counts: list[int] = field(default_factory=lambda: [0] * _BUCKETS)
    n: int = 0
    total: float = 0.0
    max: float = 0.0

    def add(self, ms: float) -> None:
        ms = max(ms, 0.0)
        if ms < FINE_MS:
            i = int(ms / FINE_STEP)
        else:
            i = min(_FINE + int(ms - FINE_MS), _BUCKETS - 1)
        self.counts[i] += 1
        self.n += 1
        self.total += ms
        if ms > self.max:
            self.max = ms

    def merge(self, other: "Hist") -> None:
        for i, c in enumerate(other.counts):
            if c:
                self.counts[i] += c
        self.n += other.n
        self.total += other.total
        self.max = max(self.max, other.max)

    def quantile(self, q: float) -> float:
        if self.n == 0:
            return math.nan
        rank = math.ceil(q * self.n)
        seen = 0
        for i, c in enumerate(self.counts):
            seen += c
            if seen >= rank:
                # upper edge of the bucket: never under-reports
                return (i + 1) * FINE_STEP if i < _FINE else FINE_MS + (i - _FINE + 1)
        return self.max

    def summary(self) -> dict:
        return {
            "count": self.n,
            "mean_ms": round(self.total / self.n, 1) if self.n else None,
            "p50_ms": round(self.quantile(0.50), 1) if self.n else None,
            "p95_ms": round(self.quantile(0.95), 1) if self.n else None,
            "p99_ms": round(self.quantile(0.99), 1) if self.n else None,
            "max_ms": round(self.max, 1) if self.n else None,
        }


@dataclass
class Recorder:
    """Per-process results of an HTTP scenario.

    ``outcome`` of a request is one of:
    * ``ok``        2xx
    * ``rejected``  an expected business refusal (e.g. 409 SEAT_UNAVAILABLE):
                    the system answered correctly, the buyer was just too late
    * ``error``     5xx, timeout, connection failure, or an unexpected 4xx
    """

    start: float
    hist: dict[str, Hist] = field(default_factory=dict)
    statuses: Counter = field(default_factory=Counter)  # (label, status, code)
    timeline: dict[int, Counter] = field(default_factory=dict)  # second -> counters
    business: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)  # error detail -> count
    per_second_ms: dict[int, list[float]] = field(default_factory=dict)

    def record(self, label: str, status: int | str, code: str, outcome: str, ms: float) -> None:
        self.hist.setdefault(label, Hist()).add(ms)
        self.hist.setdefault("_all", Hist()).add(ms)
        self.statuses[(label, str(status), code)] += 1
        sec = int(time.time() - self.start)
        tl = self.timeline.setdefault(sec, Counter())
        tl["requests"] += 1
        tl[outcome] += 1
        self.per_second_ms.setdefault(sec, []).append(ms)
        if outcome == "error":
            self.errors[f"{label} {status} {code}".strip()] += 1

    def merge(self, other: "Recorder") -> None:
        for k, h in other.hist.items():
            self.hist.setdefault(k, Hist()).merge(h)
        self.statuses.update(other.statuses)
        for sec, c in other.timeline.items():
            self.timeline.setdefault(sec, Counter()).update(c)
        self.business.update(other.business)
        self.errors.update(other.errors)
        for sec, v in other.per_second_ms.items():
            self.per_second_ms.setdefault(sec, []).extend(v)

    def timeline_rows(self) -> list[dict]:
        rows = []
        for sec in sorted(self.timeline):
            c = self.timeline[sec]
            lat = sorted(self.per_second_ms.get(sec, []))
            p99 = lat[min(len(lat) - 1, math.ceil(0.99 * len(lat)) - 1)] if lat else None
            rows.append({"second": sec, "requests": c["requests"], "ok": c["ok"],
                         "rejected": c["rejected"], "error": c["error"],
                         "p99_ms": round(p99, 1) if p99 is not None else None})  # fmt: skip
        return rows


def pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.2f}%" if whole else "-"


def fmt_ms(v) -> str:
    return "-" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:,.1f}"


def latency_table(hists: dict[str, Hist], order: list[str]) -> list[str]:
    lines = ["| 請求 | 次數 | p50 (ms) | p95 (ms) | p99 (ms) | 最大 (ms) |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]  # fmt: skip
    for label in order:
        if label not in hists:
            continue
        s = hists[label].summary()
        name = "全部" if label == "_all" else label
        lines.append(f"| {name} | {s['count']:,} | {fmt_ms(s['p50_ms'])} | {fmt_ms(s['p95_ms'])} "
                     f"| {fmt_ms(s['p99_ms'])} | {fmt_ms(s['max_ms'])} |")  # fmt: skip
    return lines


def write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
