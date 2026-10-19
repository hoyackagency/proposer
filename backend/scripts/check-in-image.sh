#!/usr/bin/env bash
# Runs inside the backend image's `test` stage: backend suite (pipeline included), MCP suite, Playwright smoke.
# The frontend typecheck and build already ran in the image build (a failing `tsc -b` fails the build).
set -u -o pipefail
cd /app
run_suite() {
  local name="$1"; shift
  local log; log="$(mktemp)"
  ( "$@" ) 2>&1 | tee "$log"
  local status="${PIPESTATUS[0]}"
  if [ "$status" -eq 0 ]; then printf 'PASS %s: %s\n' "$name" "$(tail -n 1 "$log")"; rm -f "$log"
  else printf 'FAIL %s (exit %s): %s\n' "$name" "$status" "$(tail -n 1 "$log")"; rm -f "$log"; exit "$status"; fi
}
run_suite "backend tests" python -m pytest -q -m "not smoke"
run_suite "mcp-server tests" bash -c 'cd /app/mcp-server && python -m pytest -q'
# In the image the browser smoke must run: a missing playwright, dist or Chromium fails instead of skipping.
export REQUIRE_SMOKE=1
run_suite "playwright smoke" python -m pytest -q tests/smoke -m smoke
echo "All suites passed."
