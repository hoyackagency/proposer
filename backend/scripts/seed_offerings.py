"""Seed (upsert by key) Hoyack's six offerings through the offerings API.

    python -m scripts.seed_offerings [--api-base http://localhost:8100/api/v1] [--live]

Creates a missing offering, PATCHes one that differs from app/data/hoyack_offerings.json, leaves the rest, and prints
how many were created/updated/unchanged. Refuses the live API port (8000) unless --live. No experience entries are seeded.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlparse

from app.schemas.offering import OfferingCreate

SEED_PATH = Path(__file__).resolve().parents[1] / "app" / "data" / "hoyack_offerings.json"
DEFAULT_API_BASE = "http://localhost:8100/api/v1"
LIVE_PORT = 8000


def build_payloads(data: dict) -> list[dict]:
    """One OfferingCreate body per seeded offering. What all six share is stated once in the seed and attached here:
    the letter structure, the default billing rate (an offering may state its own) and the not_offered terms, which
    are added to every offering's exclude signals."""
    payloads = []
    for o in data["offerings"]:
        criteria = dict(o["match_criteria"])
        criteria["exclude_signals"] = criteria["exclude_signals"] + [
            term for term in data["not_offered"] if term not in criteria["exclude_signals"]]
        payloads.append({
            "name": o["name"],
            "description": o["description"],
            "philosophy": f"Family: {o['family']}",
            "default_billing_rate": o.get("default_billing_rate", data["default_billing_rate"]),
            "profile": {
                "key": o["key"],
                "match_criteria": criteria,
                "planning": o["planning"],
                "structure": data["structure"],
                "review_gate_default": o.get("review_gate_default", False),
            },
        })
    return payloads


def _normalized(payload: dict) -> dict:
    return OfferingCreate.model_validate(payload).model_dump(mode="json", exclude={"id", "kind", "created_at", "updated_at"})


def _same(desired: dict, existing: dict) -> bool:
    want = _normalized(desired)
    have = {k: existing.get(k) for k in want if k != "profile"}
    return all(want[k] == have[k] for k in have) and _profile(want["profile"]) == _profile(existing["profile"])


def _profile(profile: dict) -> dict:
    return OfferingCreate.model_validate({"name": "x", "profile": profile}).profile.model_dump(mode="json")


def seed(client, api_base: str) -> dict[str, int]:
    base = api_base.rstrip("/")
    data = json.loads(SEED_PATH.read_text())
    listed = client.get(f"{base}/offerings", params={"include_inactive": "true"})
    listed.raise_for_status()
    existing = {row["profile"]["key"]: row for row in listed.json()}
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    for payload in build_payloads(data):
        key = payload["profile"]["key"]
        row = existing.get(key)
        if row is None:
            client.post(f"{base}/offerings", json=payload).raise_for_status()
            counts["created"] += 1
        elif _same(payload, row):
            counts["unchanged"] += 1
        else:
            client.patch(f"{base}/offerings/{key}", json=payload).raise_for_status()
            counts["updated"] += 1
    return counts


def main(argv: list[str] | None = None, client=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-base", default=DEFAULT_API_BASE)
    parser.add_argument("--live", action="store_true", help=f"allow the live API on port {LIVE_PORT}")
    args = parser.parse_args(argv)
    if urlparse(args.api_base).port == LIVE_PORT and not args.live:
        raise SystemExit(f"Refusing to seed the live API on :{LIVE_PORT} without --live.")
    if client is None:
        import httpx

        client = httpx.Client(timeout=30)
    counts = seed(client, args.api_base)
    print(" ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
