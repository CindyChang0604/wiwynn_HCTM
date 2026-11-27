"""Summarise observe.sh samples into the tables of the bottleneck analysis (D-16).

    python -m lt.observe_summary results/<run>

Only samples while load was running are used (``--from``/``--to`` epoch
seconds; run.sh passes the scenario's start and end).
"""

import argparse
import csv
import os
import re
from collections import defaultdict


def _mem_mb(s: str) -> float:
    m = re.match(r"([\d.]+)\s*([KMG]i?B)", s.split("/")[0].strip())
    if not m:
        return 0.0
    v, unit = float(m[1]), m[2][0]
    return v / 1024 if unit == "K" else v * 1024 if unit == "G" else v


def _service(name: str) -> str:
    # hctm-api-1 -> api-1
    return re.sub(r"^[^-]+-", "", name)


def summarise(d: str, t_from: float, t_to: float) -> list[str]:
    lines = []
    cpu, mem = defaultdict(list), defaultdict(list)
    with open(os.path.join(d, "docker_stats.csv")) as f:
        for r in csv.DictReader(f):
            if t_from <= float(r["ts"]) <= t_to:
                cpu[_service(r["container"])].append(float(r["cpu_pct"].rstrip("%") or 0))
                mem[_service(r["container"])].append(_mem_mb(r["mem"]))
    lines += ["容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：", "",
              "| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |", "| --- | ---: | ---: | ---: |"]  # fmt: skip
    for name in sorted(cpu, key=lambda n: -max(cpu[n])):
        c = cpu[name]
        lines.append(
            f"| {name} | {sum(c) / len(c):.0f}% | {max(c):.0f}% | {max(mem[name]):.0f} MB |"
        )

    per_ts = defaultdict(lambda: defaultdict(int))
    waits = defaultdict(int)
    with open(os.path.join(d, "pg_activity.csv")) as f:
        for r in csv.DictReader(f):
            if not (t_from <= float(r["ts"]) <= t_to):
                continue
            n = int(r["sessions"])
            per_ts[r["ts"]]["total"] += n
            per_ts[r["ts"]][r["state"] or "-"] += n
            if r["state"] == "active":
                waits[f"{r['wait_event_type'] or 'CPU'}:{r['wait_event'] or '(running)'}"] += n
    samples = len(per_ts) or 1
    active = [v.get("active", 0) for v in per_ts.values()] or [0]
    idle_tx = [v.get("idle in transaction", 0) for v in per_ts.values()] or [0]
    total = [v["total"] for v in per_ts.values()] or [0]
    lines += ["", f"PostgreSQL 連線（{samples} 次取樣）：", "",
              "| 項目 | 平均 | 尖峰 |", "| --- | ---: | ---: |",
              f"| 連線總數 | {sum(total) / samples:.0f} | {max(total)} |",
              f"| 執行中（active） | {sum(active) / samples:.1f} | {max(active)} |",
              f"| 交易中閒置（idle in transaction） | {sum(idle_tx) / samples:.1f} | {max(idle_tx)} |"]  # fmt: skip
    act_total = sum(waits.values()) or 1
    lines += ["", "執行中連線在等什麼（所有取樣加總）：", "",
              "| 等待事件 | 佔比 |", "| --- | ---: |"]  # fmt: skip
    for k, v in sorted(waits.items(), key=lambda kv: -kv[1])[:8]:
        lines.append(f"| {k} | {100 * v / act_total:.0f}% |")
    locks = []
    with open(os.path.join(d, "pg_locks.csv")) as f:
        for r in csv.DictReader(f):
            if t_from <= float(r["ts"]) <= t_to:
                locks.append(int(r["lock_waits"]))
    if locks:
        lines += ["", f"等待中的鎖：平均 {sum(locks) / len(locks):.1f}、尖峰 {max(locks)}"]
    return lines


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("dir")
    p.add_argument("--from", dest="t_from", type=float, default=0)
    p.add_argument("--to", dest="t_to", type=float, default=float("inf"))
    a = p.parse_args()
    print("\n".join(summarise(a.dir, a.t_from, a.t_to)))


if __name__ == "__main__":
    main()
