#!/usr/bin/env python3
"""Per-pod logging stats via nginx round-robin; exit 1 if any pod dropped records."""
import os
import httpx
from _env import load_env

load_env()
BASE = os.getenv("GATEWAY_URL", "http://127.0.0.1:8080")
H = {"X-Admin-Token": os.environ["ADMIN_TOKEN"]}
pods = {}
with httpx.Client(base_url=BASE, timeout=30) as c:
    for _ in range(60):
        r = c.get("/admin/logging", headers=H)
        pods[r.headers.get("x-pod", "?")] = r.json()["usage"]
for pod, u in sorted(pods.items()):
    print(pod, u)
total = sum(p["dropped"] for p in pods.values())
print("TOTAL dropped:", total)
raise SystemExit(0 if total == 0 else 1)
