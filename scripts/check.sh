#!/usr/bin/env bash
# Local merge gate. Run from anywhere; it works from the repository root.
#   scripts/check.sh [--docker]  (default) build the backend image's test stage (frontend typecheck + build happen in
#                                the build) and run every suite inside it against a throwaway Postgres. It always runs
#                                in its own compose project (proposer-gate unless COMPOSE_PROJECT_NAME is set), so
#                                its `down` can never touch the live proposer stack.
#   scripts/check.sh --host      the backend suite, the MCP suite and the frontend build on this machine, in that
#                                order, stopping at the first failure. PYTHON picks the interpreter for both pytest
#                                runs (default: the python on PATH), for example:
#   PYTHON=~/anaconda3/envs/proposer/bin/python scripts/check.sh --host
set -u -o pipefail

cd "$(dirname "$0")/.."
MODE="docker"
case "${1:-}" in
  --host) MODE="host" ;;
  --docker|"") ;;
  *) echo "usage: scripts/check.sh [--docker|--host]" >&2; exit 2 ;;
esac
if [ "$MODE" = "docker" ]; then
  # The gate: build the image's test stage (frontend typecheck + build happen here) and run every suite inside it
  # against a throwaway Postgres. --host keeps the old interpreter-on-PATH loop for quick iteration.
  # Compose names the project after the directory; from the main checkout that is `proposer`, the LIVE project, and
  # `down --remove-orphans` below would stop the live db, backend and frontend. Pin a separate project for the gate.
  export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-proposer-gate}"
  # The image build reads the private northstar-spine repo through the BuildKit secret `spine_token` (docker-compose.yml
  # maps it from this variable; it is never a build argument).
  if [ -z "${SPINE_READ_TOKEN:-}" ]; then
    echo "SPINE_READ_TOKEN is not set: SPINE_READ_TOKEN=\$(gh auth token) scripts/check.sh (README, Sign-in)" >&2
    exit 2
  fi
  docker compose --profile test build --build-arg "GIT_COMMIT=$(git rev-parse HEAD)" tests || exit $?
  docker compose --profile test run --rm tests
  status=$?
  docker compose --profile test down --remove-orphans >/dev/null 2>&1 || true
  exit "$status"
fi
PYTHON="${PYTHON:-python}"
# The Gov PDF table-of-contents test fails under snap Chromium (its private /tmp hides the PDF from pytest), so it is
# deselected only when `chromium` resolves under /snap/; with any other Chromium, or none (it skips itself), it runs.
GOV_PDF_TOC_TEST="tests/test_gov.py::test_pdf_toc_tracks_headings_not_matrix_cross_references"

backend_tests() {
  cd backend || return 1
  local -a deselect=()
  case "$(command -v chromium || true)" in
    /snap/*)
      echo "chromium resolves under /snap: deselecting $GOV_PDF_TOC_TEST"
      deselect=(--deselect "$GOV_PDF_TOC_TEST")
      ;;
  esac
  "$PYTHON" -m pytest -q ${deselect[@]+"${deselect[@]}"}
}

mcp_tests() {
  cd mcp-server && "$PYTHON" -m pytest -q
}

frontend_build() {
  cd frontend && { [ -d node_modules ] || npm ci; } && npm run build
}

# run_suite <name> <function>: streams the suite's output, then prints one summary line (its last output line).
run_suite() {
  local name="$1" suite="$2" log status
  log="$(mktemp)"
  ( "$suite" ) 2>&1 | tee "$log"
  status="${PIPESTATUS[0]}"
  if [ "$status" -eq 0 ]; then
    printf 'PASS %s: %s\n' "$name" "$(tail -n 1 "$log")"
    rm -f "$log"
  else
    printf 'FAIL %s (exit %s): %s\n' "$name" "$status" "$(tail -n 1 "$log")"
    rm -f "$log"
    exit "$status"
  fi
}

run_suite "backend tests" backend_tests
run_suite "mcp-server tests" mcp_tests
run_suite "frontend build" frontend_build
echo "All suites passed."
