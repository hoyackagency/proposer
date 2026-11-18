#!/usr/bin/env python3
"""Write PROPOSER_MCP_TOKEN to an env file without printing it.

    scripts/mcp_token.py [--env PATH]      (default PATH: .env at the repository root)

If the file already holds PROPOSER_MCP_TOKEN with 32 or more characters, nothing changes. A shorter value is an owner
choice this script will not overwrite: it exits 1 and leaves the file alone. Otherwise one generated line is appended
and the rest of the file is preserved byte for byte. The token itself is never written to stdout or stderr.
"""
import argparse
import os
import secrets
import sys
from pathlib import Path

KEY = "PROPOSER_MCP_TOKEN"
MIN_LENGTH = 32


def existing_value(text: str) -> str | None:
    value = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if stripped.startswith(f"{KEY}="):
            value = stripped.split("=", 1)[1].strip().strip("'\"")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", default=str(Path(__file__).resolve().parent.parent / ".env"))
    path = Path(parser.parse_args(argv).env)
    data = path.read_bytes() if path.exists() else b""
    value = existing_value(data.decode("utf-8", errors="replace"))
    if value:
        if len(value) >= MIN_LENGTH:
            print(f"{KEY} already set")
            return 0
        print(f"{KEY} is set but shorter than {MIN_LENGTH} characters; replace it by hand in {path}", file=sys.stderr)
        return 1
    sep = b"" if not data or data.endswith(b"\n") else b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)  # a created file is owner-only
    with os.fdopen(fd, "ab") as fh:
        fh.write(sep + f"{KEY}={secrets.token_urlsafe(48)}\n".encode())
    print(f"{KEY} written to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
