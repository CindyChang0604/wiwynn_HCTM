#!/usr/bin/env bash
# Run the whole test suite (unit + integration + concurrency) in Docker
# against a real PostgreSQL. Extra arguments are passed to pytest, e.g.
#   ./scripts/test.sh -k concurrency -x
#
# Each run is its own compose project (hctm-test-<pid>) with its own database
# and Redis, so two runs at the same time (two terminals, CI and a laptop)
# never truncate or lock each other's tables.
set -uo pipefail
cd "$(dirname "$0")/.."

project="hctm-test-$$"
compose=(docker compose -p "$project" -f docker-compose.test.yml)
cleanup() { "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1; }
trap cleanup EXIT
trap 'exit 130' INT TERM

"${compose[@]}" build tests >/dev/null || exit 1
"${compose[@]}" run --rm tests pytest "$@"
