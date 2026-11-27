#!/usr/bin/env bash
# Sample the system under test about once a second until stopped (run.sh
# starts and stops it): container CPU/memory, PostgreSQL sessions by
# state/wait event, and lock waits. Input for the bottleneck analysis (D-16).
#
#   loadtest/observe.sh <output-dir>
set -u
OUT=$1
COMPOSE=${COMPOSE:-docker compose}
PGU=${POSTGRES_USER:-hctm}
PGD=${POSTGRES_DB:-hctm}
echo "ts,container,cpu_pct,mem" > "$OUT/docker_stats.csv"
echo "ts,state,wait_event_type,wait_event,sessions" > "$OUT/pg_activity.csv"
echo "ts,lock_waits" > "$OUT/pg_locks.csv"
while true; do
  ts=$(date +%s)
  docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}' 2>/dev/null \
    | sed "s/^/$ts,/" >> "$OUT/docker_stats.csv"
  $COMPOSE exec -T postgres psql -U "$PGU" -d "$PGD" -AtF, -c "
    SELECT extract(epoch FROM now())::bigint, coalesce(state, ''),
           coalesce(wait_event_type, ''), coalesce(wait_event, ''), count(*)
    FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid()
    GROUP BY 2, 3, 4" >> "$OUT/pg_activity.csv" 2>/dev/null
  $COMPOSE exec -T postgres psql -U "$PGU" -d "$PGD" -AtF, -c "
    SELECT extract(epoch FROM now())::bigint, count(*) FROM pg_locks WHERE NOT granted" \
    >> "$OUT/pg_locks.csv" 2>/dev/null
  sleep 1
done
