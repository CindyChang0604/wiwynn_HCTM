#!/usr/bin/env python3
"""Generate seat files for import testing (CSV or JSON).

Examples:
  # 10,000 seats over zones VIP/A/B (load-test scenario A)
  python3 scripts/gen_seats.py --seats 10000 -o samples/seats_10k.csv
  # 100,000 rows (the 60-second import requirement), not committed to git
  python3 scripts/gen_seats.py --seats 100000 -o /tmp/seats_100k.csv
  # JSON
  python3 scripts/gen_seats.py --seats 50 --format json -o samples/seats_small.json

Seats fill zones in order, each row holding --per-row seats (row labels R1, R2, ...).
The event must have zones with the same zone codes (default VIP, A, B).
"""

import argparse
import json
import sys


def seats(total: int, zones: list[str], per_row: int):
    per_zone = -(-total // len(zones))  # ceil
    n = 0
    for zone in zones:
        for i in range(per_zone):
            if n == total:
                return
            yield zone, f"R{i // per_row + 1}", i % per_row + 1
            n += 1


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--seats", type=int, required=True)
    p.add_argument("--zones", default="VIP,A,B", help="comma-separated zone codes")
    p.add_argument("--per-row", type=int, default=50)
    p.add_argument("--format", choices=("csv", "json"), default="csv")
    p.add_argument("-o", "--output", help="file path (default: stdout)")
    a = p.parse_args()

    rows = seats(a.seats, a.zones.split(","), a.per_row)
    out = open(a.output, "w", encoding="utf-8", newline="") if a.output else sys.stdout
    with out:
        if a.format == "csv":
            out.write("zone_code,row_label,seat_number\n")
            for z, r, n in rows:
                out.write(f"{z},{r},{n}\n")
        else:
            json.dump([{"zone_code": z, "row_label": r, "seat_number": n} for z, r, n in rows],
                      out, indent=1)
            out.write("\n")


if __name__ == "__main__":
    main()
