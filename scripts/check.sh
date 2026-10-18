#!/usr/bin/env bash
# Local merge gate: the backend suite, the MCP suite and the frontend build, in that order, stopping at the first
# failure. Run from anywhere; it works from the repository root. PYTHON picks the interpreter for both pytest runs
# (default: the python on PATH), for example:
#   PYTHON=~/anaconda3/envs/proposer/bin/python scripts/check.sh
set -u -o pipefail

cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python}"
# The Gov PDF table-of-contents test needs a non-snap Chromium (snap's private /tmp hides the PDF from pytest).
GOV_PDF_TOC_TEST="tests/test_gov.py::test_pdf_toc_tracks_headings_not_matrix_cross_references"

backend_tests() {
  cd backend && "$PYTHON" -m pytest -q --deselect "$GOV_PDF_TOC_TEST"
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
