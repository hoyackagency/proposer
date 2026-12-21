"""Measure what one call costs the process that makes it: the call runs in a fresh Python process standing in for the
API process, and its peak resident memory is compared before and after (round 2 of the 13-03 security follow-up)."""

import json
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
MEASURE = r"""
import json, resource, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.services import import_service, upload_guard  # imported before the baseline is taken
data = Path(sys.argv[2]).read_bytes()
namespace = {"import_service": import_service, "upload_guard": upload_guard, "data": data, "Path": Path}
exec(sys.argv[4], namespace)  # setup, untimed
base = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
start = time.perf_counter()
try:
    exec(sys.argv[3], namespace)
    outcome = "accepted"
except Exception as exc:
    outcome = f"{type(exc).__name__}: {exc}"
print(json.dumps({"outcome": outcome, "seconds": time.perf_counter() - start,
                  "growth_mb": (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - base) / 1024}))
"""
API_PROCESS_GROWTH_MB = 100  # what one upload may add to the API process's peak memory


def measure(tmp_path, data: bytes, call: str, setup: str = "", timeout: float = 300) -> dict:
    """Run `call` (Python, with import_service, upload_guard and the upload as `data`) in a fresh process standing in
    for the API process; its outcome, seconds and peak resident memory growth in MB."""
    upload = tmp_path / f"upload-{len(list(tmp_path.iterdir()))}"
    upload.write_bytes(data)
    done = subprocess.run([sys.executable, "-c", MEASURE, str(BACKEND), str(upload), call, setup],
                          capture_output=True, timeout=timeout, check=True)
    return json.loads(done.stdout.decode().strip().splitlines()[-1])
