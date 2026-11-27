"""Fixed-bucket latency histogram (DESIGN.md Q6.1).

Every replica counts request latencies into the SAME bucket boundaries, so
histograms from different replicas (and different seconds) can be merged by
simply adding counts, and percentiles are computed from the merged counts.
Averaging per-replica p99 values is wrong: a replica serving 10 requests at
2 s and one serving 10,000 at 20 ms do not have a combined p99 of ~1 s.

Precision: a percentile is reported by linear interpolation inside its
bucket, so the error is bounded by the bucket's width (e.g. 50-75 ms).
"""

from bisect import bisect_left
from collections.abc import Iterable, Mapping

# Upper bounds in milliseconds; a final overflow bucket catches the rest.
BOUNDS_MS: tuple[float, ...] = (
    1, 2.5, 5, 7.5, 10, 15, 20, 30, 50, 75, 100, 150, 200, 300, 500, 750,
    1000, 1500, 2000, 3000, 5000, 10000,
)  # fmt: skip
N_BUCKETS = len(BOUNDS_MS) + 1
OVERFLOW = "inf"


def bucket_index(ms: float) -> int:
    """Index of the first bucket whose upper bound is >= ms."""
    return bisect_left(BOUNDS_MS, ms)


def to_json(counts: list[int]) -> dict[str, int]:
    """Sparse JSON form for storage: {"<upper bound ms>": count}."""
    out = {}
    for i, c in enumerate(counts):
        if c:
            out[_key(i)] = c
    return out


def merge(hists: Iterable[Mapping[str, int]]) -> dict[str, int]:
    total: dict[str, int] = {}
    for h in hists:
        for k, c in h.items():
            total[k] = total.get(k, 0) + int(c)
    return total


def count(hist: Mapping[str, int]) -> int:
    return sum(int(c) for c in hist.values())


def quantile(hist: Mapping[str, int], q: float) -> float | None:
    """The q-quantile (0 < q <= 1) in ms, or None for an empty histogram."""
    dense = [0] * N_BUCKETS
    for k, c in hist.items():
        dense[_index(k)] += int(c)
    n = sum(dense)
    if n == 0:
        return None
    rank = q * n
    seen = 0
    for i, c in enumerate(dense):
        if c and seen + c >= rank:
            lo = BOUNDS_MS[i - 1] if i > 0 else 0.0
            if i == len(BOUNDS_MS):  # overflow bucket: no upper bound to interpolate to
                return BOUNDS_MS[-1]
            hi = BOUNDS_MS[i]
            return round(lo + (hi - lo) * (rank - seen) / c, 2)
        seen += c
    return BOUNDS_MS[-1]


def _key(i: int) -> str:
    return OVERFLOW if i == len(BOUNDS_MS) else f"{BOUNDS_MS[i]:g}"


_KEYS = {_key(i): i for i in range(N_BUCKETS)}


def _index(key: str) -> int:
    return _KEYS[key]
