#!/usr/bin/env bash
# Runs the backend test suite in a throwaway container.
#
# tests/ is not copied into the image (see backend/Dockerfile) and pytest is a
# [dev] extra that `pip install -e .` skips, so we bind-mount the source tree
# over /src and install the test deps at run time. The app image itself is
# unchanged.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec docker compose run --rm --no-deps \
  -v "$PWD/backend:/src" -w /src backend \
  sh -c "pip install -q pytest httpx >/dev/null 2>&1; python -m pytest $*"
