#!/usr/bin/env bash
# One command per load test (D-12). Run from the repository root with the
# stack already up (docker compose up -d --build):
#
#   ./loadtest/run.sh a      scenario A: 10,000 seats, 3,000 buyers, 60 s  (LT-01)
#   ./loadtest/run.sh b      scenario B: 2,000 live connections            (LT-02)
#   ./loadtest/run.sh all    A, then B
#
# Each run writes loadtest/results/<time>-<scenario>/:
#   machine.txt        test machine (D-13)
#   scenario_X.md      results: RPS, p50/p95/p99, error rate (D-15)
#   scenario_X.json    the same, plus the per-second timeline
#   consistency.txt    post-test consistency check (LT-03)
#   observe_X.md       CPU, DB sessions, wait events, lock waits (D-16)
#   queries_X.txt      database time per query and table scans (pg_stat_statements)
#   obs_X/*.csv        raw samples behind observe_X.md
#
# Knobs (environment): LT_VUS (3000), LT_SEATS (10000), LT_DURATION (60),
# LT_WATCHERS (2000), LT_WRITERS (20), LT_PROCS (4), LT_SEAT_HOLD_SECONDS (30).
set -euo pipefail
cd "$(dirname "$0")/.."

SCENARIO=${1:-}
case "$SCENARIO" in a|b|all) ;; *) sed -n '2,20p' "$0"; exit 2 ;; esac

VUS=${LT_VUS:-3000}
SEATS=${LT_SEATS:-10000}
DURATION=${LT_DURATION:-60}
WATCHERS=${LT_WATCHERS:-2000}
WRITERS=${LT_WRITERS:-20}
PROCS=${LT_PROCS:-4}
export LT_SEAT_HOLD_SECONDS=${LT_SEAT_HOLD_SECONDS:-30}
COMPOSE="docker compose -f docker-compose.yml -f loadtest/compose.loadtest.yml"
export COMPOSE
PGU=${POSTGRES_USER:-hctm}
PGD=${POSTGRES_DB:-hctm}

RUN="$(date +%Y%m%d-%H%M%S)-$SCENARIO"
OUT="loadtest/results/$RUN"
mkdir -p "$OUT" loadtest/work

OBS=""
restore() {
  # Also on Ctrl+C: a background job in a script ignores SIGINT, so the
  # sampler would keep running after the script is gone.
  if [ -n "$OBS" ]; then kill "$OBS" 2>/dev/null || true; fi
  echo "== restoring the normal configuration (seat hold back to its default)"
  docker compose up -d api worker >/dev/null 2>&1 || true
}
trap restore EXIT

wait_healthy() {  # every api replica reports healthy
  for _ in $(seq 1 60); do
    states=$($COMPOSE ps api --format '{{.Health}}')
    if [ -n "$states" ] && ! echo "$states" | grep -qv '^healthy$'; then
      return 0
    fi
    sleep 2
  done
  echo "api did not become healthy" >&2; exit 1
}

echo "== load-test configuration: seat hold ${LT_SEAT_HOLD_SECONDS}s"
$COMPOSE up -d --build api worker
$COMPOSE build -q loadgen
wait_healthy
loadtest/specs.sh | tee "$OUT/machine.txt"

prep() {  # $1 = fixture name, $2 = users, $3 = title, $4 = extra flags
  $COMPOSE exec -T api python -m bench.loadtest_prep --seats "$SEATS" --users "$2" \
    --title "$3" $4 > "loadtest/work/$1.json"
  # the fixture starts with {"event_id": N, ...
  head -c 100 "loadtest/work/$1.json" | sed -E 's/^\{"event_id": ([0-9]+).*/\1/'
}

observe_start() {  # $1 = sub-directory for the samples
  mkdir -p "$OUT/$1"
  loadtest/observe.sh "$OUT/$1" & OBS=$!
}
observe_stop() {
  kill "$OBS" 2>/dev/null || true; wait "$OBS" 2>/dev/null || true
  OBS=""
}

psql_q() {
  $COMPOSE exec -T postgres psql -U "$PGU" -d "$PGD" "$@"
}

# Per-query database time for one scenario (pg_stat_statements, enabled in
# docker-compose.yml): reset before the load, dump the heaviest after (D-16).
queries_reset() {
  psql_q -qc "CREATE EXTENSION IF NOT EXISTS pg_stat_statements" \
         -qc "SELECT pg_stat_statements_reset()" -qc "SELECT pg_stat_reset()" >/dev/null
}
queries_dump() {  # $1 = output file
  psql_q -c "
    SELECT round(total_exec_time)::bigint AS total_ms,
           round(100 * total_exec_time / sum(total_exec_time) OVER ())::int AS pct,
           calls, round(mean_exec_time::numeric, 2) AS mean_ms, rows,
           left(regexp_replace(query, '\s+', ' ', 'g'), 160) AS query
    FROM pg_stat_statements
    WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
    ORDER BY total_exec_time DESC LIMIT 15" \
         -c "
    SELECT relname, seq_scan, seq_tup_read, idx_scan, n_tup_ins + n_tup_upd + n_tup_del AS writes
    FROM pg_stat_user_tables ORDER BY seq_tup_read DESC LIMIT 8" | tee "$1"
}

consistency() {  # $1 = event id
  echo "== consistency check (event $1)"
  $COMPOSE exec -T postgres psql -U "$PGU" -d "$PGD" -v event_id="$1" -v grace=5 \
    < loadtest/consistency.sql | tee -a "$OUT/consistency.txt"
}

scenario_a() {
  echo "== scenario A: preparing $SEATS seats and $VUS buyers"
  EV=$(prep fixture_a "$VUS" "壓測情境 A" --cleanup)
  queries_reset
  observe_start obs_a
  T0=$(date +%s)
  $COMPOSE run --rm --no-deps -T loadgen python -m lt.scenario_a \
    --fixture work/fixture_a.json --duration "$DURATION" --procs "$PROCS" \
    --out "results/$RUN/scenario_a.json" | tee "$OUT/scenario_a.md"
  T1=$(date +%s)
  observe_stop
  $COMPOSE run --rm --no-deps -T loadgen python -m lt.observe_summary "results/$RUN/obs_a" \
    --from "$T0" --to "$T1" | tee "$OUT/observe_a.md"
  echo "== heaviest queries during scenario A"
  queries_dump "$OUT/queries_a.txt"
  WAIT=$((LT_SEAT_HOLD_SECONDS + 8))
  echo "== waiting ${WAIT}s so every abandoned hold expires"
  sleep "$WAIT"
  echo "## Scenario A (event $EV)" >> "$OUT/consistency.txt"
  consistency "$EV"
}

scenario_b() {
  local flags="--cleanup"
  [ "$SCENARIO" = "all" ] && flags=""
  echo "== scenario B: preparing $SEATS seats and $((WATCHERS + WRITERS)) accounts"
  EV=$(prep fixture_b "$((WATCHERS + WRITERS))" "壓測情境 B" "$flags")
  queries_reset
  observe_start obs_b
  T0=$(date +%s)
  $COMPOSE run --rm --no-deps -T loadgen python -m lt.scenario_b \
    --fixture work/fixture_b.json --watchers "$WATCHERS" --writers "$WRITERS" \
    --duration "$DURATION" --procs "$PROCS" \
    --out "results/$RUN/scenario_b.json" | tee "$OUT/scenario_b.md"
  T1=$(date +%s)
  observe_stop
  $COMPOSE run --rm --no-deps -T loadgen python -m lt.observe_summary "results/$RUN/obs_b" \
    --from "$T0" --to "$T1" | tee "$OUT/observe_b.md"
  echo "== heaviest queries during scenario B"
  queries_dump "$OUT/queries_b.txt"
  sleep $((LT_SEAT_HOLD_SECONDS + 8))
  echo "## Scenario B (event $EV)" >> "$OUT/consistency.txt"
  consistency "$EV"
}

case "$SCENARIO" in
  a) scenario_a ;;
  b) scenario_b ;;
  all) scenario_a; scenario_b ;;
esac
echo "== results: $OUT"
