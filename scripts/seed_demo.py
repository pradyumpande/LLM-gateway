"""Create four demo teams with different policies and write their keys to demo_keys.json.

Run with the gateway up:  python scripts/seed_demo.py
ADMIN_TOKEN is read from the environment, or from .env via the gateway's settings.
demo_keys.json holds live keys and is git-ignored.
"""

import json
import os
import pathlib
import sys
import time

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")  # 127.0.0.1: avoids slow IPv6 localhost on Windows


def admin_token() -> str:
    token = os.environ.get("ADMIN_TOKEN")
    if not token:
        from app.config import Settings

        token = Settings().admin_token
    if not token:
        sys.exit("Set ADMIN_TOKEN (or put it in .env).")
    return token


TEAMS = [  # (name, limits, policy)
    ("search-team", dict(monthly_budget_usd=50, rate_limit_rpm=3000, burst=300), dict(output_action="flag")),
    ("support-team", dict(monthly_budget_usd=50, rate_limit_rpm=3000, burst=300), dict(output_action="redact")),
    ("finance-team", dict(monthly_budget_usd=50, rate_limit_rpm=3000, burst=300),
     dict(output_action="replace", pii_action="block")),
    ("intern-team", dict(monthly_budget_usd=0.02, rate_limit_rpm=60, burst=5), dict(output_action="flag")),
]


def main() -> None:
    suffix, keys = time.strftime("%H%M%S"), {}
    with httpx.Client(base_url=BASE, headers={"X-Admin-Token": admin_token()}, timeout=30) as c:
        for name, limits, policy in TEAMS:
            r = c.post("/admin/teams", json={"name": f"{name}-{suffix}", **limits})
            r.raise_for_status()
            team_id = r.json()["id"]
            c.patch(f"/admin/teams/{team_id}", json=policy).raise_for_status()
            r = c.post(f"/admin/teams/{team_id}/keys")
            r.raise_for_status()
            keys[name] = {"team_id": team_id, "key": r.json()["key"]}
    (ROOT / "demo_keys.json").write_text(json.dumps(keys, indent=2), encoding="utf-8")
    print("teams:", {name: v["team_id"] for name, v in keys.items()})


if __name__ == "__main__":
    main()
