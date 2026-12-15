#!/usr/bin/env python3
"""Block until the gateway is ready and N distinct pods answer."""
import argparse, os, sys, time
import httpx
from _env import load_env

load_env()
p = argparse.ArgumentParser()
# 127.0.0.1, not localhost: on Windows "localhost" tries IPv6 first (~2 s per connection)
p.add_argument("--url", default=os.getenv("GATEWAY_URL", "http://127.0.0.1:8080"))
p.add_argument("--pods", type=int, default=3)
p.add_argument("--timeout", type=int, default=300)
a = p.parse_args()
t0 = time.time()
while time.time() - t0 < a.timeout:
    try:
        if httpx.get(a.url + "/ready", timeout=10).status_code == 200:
            pods = {httpx.get(a.url + "/health", timeout=10).headers.get("x-pod") for _ in range(30)}
            if len(pods) >= a.pods:
                print(f"ready: {len(pods)} pods after {time.time() - t0:.0f}s")
                sys.exit(0)
    except httpx.HTTPError:
        pass
    time.sleep(3)
print("TIMEOUT waiting for gateway")
sys.exit(1)
