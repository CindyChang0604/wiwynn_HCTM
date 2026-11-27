#!/usr/bin/env bash
# Run the whole test suite (unit + integration + concurrency) in Docker
# against a real PostgreSQL. Extra arguments are passed to pytest, e.g.
#   ./scripts/test.sh -k concurrency -x
set -uo pipefail
cd "$(dirname "$0")/.."

compose=(docker compose -f docker-compose.test.yml)
"${compose[@]}" build tests >/dev/null || exit 1
"${compose[@]}" run --rm tests pytest "$@"
status=$?
"${compose[@]}" down -v --remove-orphans >/dev/null 2>&1
exit $status
