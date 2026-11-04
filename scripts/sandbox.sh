#!/usr/bin/env bash
# Sandbox stack for the Defensible Estimation epic: compose project proposer-est, run from THIS checkout.
#   scripts/sandbox.sh up      build and start db, backend (:8100), frontend (:5275); Postgres on :5433
#   scripts/sandbox.sh down    stop and remove the containers; keeps the volume (add --wipe to drop it too)
#   scripts/sandbox.sh status  docker compose ps
#   scripts/sandbox.sh logs    docker compose logs (extra args pass through, e.g. -f backend)
# It never targets the live project `proposer`.
set -euo pipefail

PROJECT="proposer-est"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ "$PROJECT" = "proposer" ] || [ "${COMPOSE_PROJECT_NAME:-}" = "proposer" ]; then
  echo "sandbox.sh: refusing to run against the live compose project 'proposer'" >&2
  exit 1
fi
# -p wins over COMPOSE_PROJECT_NAME, but unset it so nothing can reinterpret the project.
unset COMPOSE_PROJECT_NAME

dc() { docker compose -p "$PROJECT" -f docker-compose.yml -f docker-compose.sandbox.yml "$@"; }

cmd="${1:-}"
[ $# -gt 0 ] && shift
case "$cmd" in
  up)     dc build --build-arg "GIT_COMMIT=$(git rev-parse HEAD)" backend frontend || exit $?
          dc up -d --build backend frontend db "$@" ;;
  down)
    if [ "${1:-}" = "--wipe" ]; then shift; dc down -v "$@"; else dc down "$@"; fi ;;
  status) dc ps "$@" ;;
  logs)   dc logs "$@" ;;
  *) echo "usage: scripts/sandbox.sh up|down [--wipe]|status|logs [args]" >&2; exit 2 ;;
esac
