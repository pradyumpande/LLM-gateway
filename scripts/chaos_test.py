import argparse
import asyncio
from collections import Counter
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings


MOCKS = {
    "a": "http://127.0.0.1:9000",
    "b": "http://127.0.0.1:9001",
    "c": "http://127.0.0.1:9002",
}
NO_STORE = {"Cache-Control": "no-store"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def run(
    *,
    gateway_url: str,
    admin_token: str,
    run_timeout_check: bool = False,
) -> None:
    timeout = httpx.Timeout(15, connect=3)
    async with httpx.AsyncClient(
        base_url=gateway_url.rstrip("/"),
        timeout=timeout,
        headers=NO_STORE,
    ) as client:
        admin_headers = {"X-Admin-Token": admin_token}

        async def ctl(name: str, **kw: Any) -> dict[str, Any]:
            response = await client.post(
                MOCKS[name] + "/_control",
                json=kw,
            )
            response.raise_for_status()
            return response.json()

        async def stats(name: str) -> dict[str, int]:
            response = await client.get(MOCKS[name] + "/_stats")
            response.raise_for_status()
            return response.json()

        async def reset_stats(name: str) -> None:
            response = await client.post(MOCKS[name] + "/_reset_stats")
            response.raise_for_status()

        async def admin_get(path: str) -> httpx.Response:
            response = await client.get(path, headers=admin_headers)
            response.raise_for_status()
            return response

        async def reset_provider(name: str) -> None:
            response = await client.post(
                f"/admin/providers/{name}/reset",
                headers=admin_headers,
            )
            response.raise_for_status()

        async def provider_state(name: str) -> str:
            data = (await admin_get("/admin/providers")).json()
            return data["breakers"][name]["state"]

        async def ask(prompt: str, model: str) -> httpx.Response:
            return await client.post(
                "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                },
                headers=NO_STORE,
            )

        admin_settings = Settings()
        token = admin_token
        if not token:
            token = admin_settings.admin_token or ""
        require(bool(token), "Set ADMIN_TOKEN or configure it in the gateway .env.")
        admin_headers["X-Admin-Token"] = token

        team_name = f"chaos-{uuid4().hex[:12]}"
        team_response = await client.post(
            "/admin/teams",
            headers=admin_headers,
            json={
                "name": team_name,
                "monthly_budget_usd": 100,
                "rate_limit_rpm": 600,
                "burst": 100,
            },
        )
        team_response.raise_for_status()
        team_id = team_response.json()["id"]
        key_response = await client.post(
            f"/admin/teams/{team_id}/keys",
            headers=admin_headers,
        )
        key_response.raise_for_status()
        api_key = key_response.json()["key"]
        api_key_id = key_response.json()["id"]
        client.headers["Authorization"] = f"Bearer {api_key}"
        print(f"Provisioned chaos test team {team_name} (id={team_id}); key not displayed.")

        async def restore() -> None:
            for name in MOCKS:
                try:
                    await ctl(
                        name,
                        fail_rate=0,
                        fail_status=503,
                        retry_after=None,
                        delay_ms=200,
                    )
                except httpx.HTTPError as error:
                    print(f"WARNING: could not reset mock {name}: {error}")
                try:
                    await reset_provider(f"mock-{name}")
                except httpx.HTTPError as error:
                    print(f"WARNING: could not reset breaker mock-{name}: {error}")

        try:
            # 1. Baseline traffic.
            for name in MOCKS:
                await ctl(
                    name,
                    fail_rate=0,
                    fail_status=503,
                    retry_after=None,
                    delay_ms=200,
                )
                await reset_stats(name)
            baseline = [await ask("hello", "cheap") for _ in range(10)]
            require(
                all(response.status_code == 200 for response in baseline),
                "Baseline cheap requests must all return 200.",
            )
            require(
                all(response.headers.get("x-model") == "cheap-a" for response in baseline),
                "Baseline requests must use cheap-a.",
            )
            print("PASS 1: baseline requests use cheap-a.")

            # 2. Open mock-a's breaker at exactly five provider failures.
            await ctl("a", fail_rate=1, fail_status=503, retry_after=None)
            await reset_stats("a")
            failures = [await ask("hello", "cheap") for _ in range(10)]
            require(
                all(response.status_code == 200 for response in failures),
                "Failing mock-a must fall back successfully.",
            )
            chains = [response.headers.get("x-fallback-chain") for response in failures]
            expected_prefix = [
                "cheap-a:503>cheap-a:503>cheap-b:200",
                "cheap-a:503>cheap-a:503>cheap-b:200",
                "cheap-a:503>cheap-b:200",
                "cheap-a:skipped>cheap-b:200",
            ]
            require(
                chains[:4] == expected_prefix,
                f"Unexpected 503-to-breaker chains: {chains[:4]!r}",
            )
            a_stats = await stats("a")
            require(
                a_stats["requests"] == 5,
                f"Expected exactly 5 mock-a requests, got {a_stats['requests']}.",
            )
            require(
                all(response.headers.get("x-model") == "cheap-b" for response in failures),
                "All degraded cheap requests must be served by cheap-b.",
            )
            print("PASS 2: 503 retries, fallback, breaker opening, and exact mock-a count.")

            # 3. An open breaker must remain open during concurrent traffic.
            concurrent = await asyncio.gather(
                *(ask("concurrent hello", "cheap") for _ in range(30))
            )
            require(
                all(response.status_code == 200 for response in concurrent),
                "Concurrent requests must all succeed via cheap-b.",
            )
            require(
                (await stats("a"))["requests"] == 5,
                "Open mock-a breaker unexpectedly admitted concurrent traffic.",
            )
            require(
                await provider_state("mock-a") == "open",
                "Admin provider status must show mock-a open.",
            )
            print("PASS 3: concurrent fallback traffic leaves mock-a open.")

            # 4. mock-a's breaker must not affect the strong tier.
            strong_while_a_down = await ask("hello", "strong")
            require(
                strong_while_a_down.status_code == 200
                and strong_while_a_down.headers.get("x-model") == "strong-b",
                "Strong-tier request should use strong-b while mock-a is down.",
            )
            print("PASS 4: strong tier remains independent of mock-a.")

            # 5. Recover with a successful half-open probe.
            await ctl("a", fail_rate=0)
            await asyncio.sleep(11)
            probe = await ask("half-open recovery", "cheap")
            require(
                probe.status_code == 200
                and probe.headers.get("x-model") == "cheap-a",
                f"Successful recovery probe did not use cheap-a: {probe.headers}.",
            )
            require(
                await provider_state("mock-a") == "closed",
                "Successful half-open probe should close mock-a's breaker.",
            )
            recovered = [await ask("recovered hello", "cheap") for _ in range(10)]
            require(
                all(
                    response.status_code == 200
                    and response.headers.get("x-model") == "cheap-a"
                    for response in recovered
                ),
                "Recovered requests should all use cheap-a.",
            )
            print("PASS 5: mock-a recovers through a successful half-open probe.")

            # 6. A failed half-open probe reopens the breaker without retrying.
            await ctl("a", fail_rate=1, fail_status=503, retry_after=None)
            await reset_provider("mock-a")
            while await provider_state("mock-a") != "open":
                warmup = await ask("reopen breaker", "cheap")
                require(warmup.status_code == 200, "Failed-provider fallback failed.")
            await asyncio.sleep(11)
            failed_probe = await ask("failed recovery probe", "cheap")
            following = await ask("after failed probe", "cheap")
            require(
                failed_probe.status_code == 200
                and failed_probe.headers.get("x-fallback-chain")
                == "cheap-a:503>cheap-b:200",
                "Half-open failure should get one attempt before falling back.",
            )
            require(
                following.status_code == 200
                and following.headers.get("x-fallback-chain")
                == "cheap-a:skipped>cheap-b:200",
                "The failed probe should reopen mock-a's breaker.",
            )
            print("PASS 6: failed probe reopens mock-a without a same-alias retry.")

            # 7. A 429 penalizes an alias but leaves its provider breaker closed.
            await reset_provider("mock-a")
            await ctl(
                "a",
                fail_rate=1,
                fail_status=429,
                retry_after=5,
            )
            await reset_stats("a")
            rate_limit_responses: list[httpx.Response] = []
            started = time.monotonic()
            for index in range(12):
                target = started + index
                rate_limit_responses.append(await ask("rate-limit test", "cheap"))
                delay = target + 1 - time.monotonic()
                if index < 11 and delay > 0:
                    await asyncio.sleep(delay)
            require(
                all(
                    response.status_code == 200
                    and response.headers.get("x-model") == "cheap-b"
                    for response in rate_limit_responses
                ),
                "429 requests must fall back to cheap-b.",
            )
            a_429_stats = await stats("a")
            require(
                2 <= a_429_stats["requests"] <= 4,
                f"Expected about 3 mock-a requests during 12s, got {a_429_stats['requests']}.",
            )
            require(
                await provider_state("mock-a") == "closed",
                "429 responses must not open the provider breaker.",
            )
            print(
                "PASS 7: 429 alias penalties keep mock-a closed "
                f"({a_429_stats['requests']} calls in 12 seconds)."
            )

            # 8. Every candidate failing returns 502 until all breakers open.
            await ctl("a", fail_rate=1, fail_status=503, retry_after=None)
            await ctl("b", fail_rate=1, fail_status=503, retry_after=None)
            await reset_provider("mock-a")
            await reset_provider("mock-b")
            failed_first = await ask("all providers failing", "cheap")
            require(
                failed_first.status_code == 502
                and failed_first.json()["error"]["code"] == "all_providers_failed",
                "Initial total provider failure should return 502.",
            )
            unavailable = None
            for _ in range(12):
                candidate = await ask("all providers failing", "cheap")
                if candidate.status_code == 503:
                    unavailable = candidate
                    break
                require(candidate.status_code == 502, "Unexpected total-failure status.")
            require(unavailable is not None, "Both breakers did not open.")
            require(
                unavailable.json()["error"]["code"] == "providers_unavailable",
                "Open breakers should return providers_unavailable.",
            )
            require(
                0 < int(unavailable.headers.get("retry-after", "0")) <= 10,
                "Retry-After should be positive and no greater than the cooldown.",
            )
            strong_fallback = await ask("strong tier while mock-b is down", "strong")
            require(
                strong_fallback.status_code == 200
                and strong_fallback.headers.get("x-model") == "strong-c",
                "Strong tier should fall back to strong-c.",
            )
            print("PASS 8: 502 failures become 503 when all candidates are unavailable.")

            # 9. Restore service and verify ordinary traffic.
            await restore()
            normal = await ask("service restored", "cheap")
            require(
                normal.status_code == 200
                and normal.headers.get("x-model") == "cheap-a",
                "Normal service did not recover on cheap-a.",
            )
            print("PASS 9: controls and provider breakers restored.")

            # Routing/cost check: alternate ten easy and ten hard auto requests.
            route_results: list[tuple[str, float]] = []
            for index in range(20):
                hard = index % 2 == 1
                prompt = (
                    "Prove the theorem and analyze its computational complexity."
                    if hard
                    else "hello"
                )
                response = await ask(prompt, "auto")
                require(response.status_code == 200, "Auto-routing request failed.")
                tier = response.headers["x-route-tier"]
                expected_tier = "strong" if hard else "cheap"
                require(
                    tier == expected_tier,
                    f"Expected auto route {expected_tier}, got {tier}.",
                )
                route_results.append((tier, float(response.headers["x-cost"])))
            counts = Counter(tier for tier, _ in route_results)
            cheap_cost = statistics.mean(
                cost for tier, cost in route_results if tier == "cheap"
            )
            strong_cost = statistics.mean(
                cost for tier, cost in route_results if tier == "strong"
            )
            require(
                counts == {"cheap": 10, "strong": 10},
                f"Unexpected route distribution: {counts}.",
            )
            require(
                strong_cost > cheap_cost * 2,
                f"Strong tier should cost visibly more: cheap={cheap_cost}, strong={strong_cost}.",
            )
            print(
                "PASS routing: "
                f"{dict(counts)}, average X-Cost cheap={cheap_cost:.6f}, "
                f"strong={strong_cost:.6f}."
            )

            if run_timeout_check:
                await ctl("a", fail_rate=0, delay_ms=5000)
                await reset_provider("mock-a")
                await reset_provider("mock-b")
                started = time.monotonic()
                timeout_fallback = await ask("provider timeout test", "cheap")
                elapsed = time.monotonic() - started
                require(
                    timeout_fallback.status_code == 200
                    and timeout_fallback.headers.get("x-fallback-chain")
                    == "cheap-a:504>cheap-b:200",
                    "Timeout should fall back once without a same-alias retry.",
                )
                require(
                    1.5 <= elapsed <= 4,
                    f"Expected approximately 2 seconds for timeout fallback, got {elapsed:.2f}s.",
                )
                print(f"PASS timeout: no retry, fallback completed in {elapsed:.2f}s.")

            print("All chaos and routing checks passed.")
        finally:
            await restore()
            try:
                deactivate = await client.delete(
                    f"/admin/keys/{api_key_id}",
                    headers=admin_headers,
                )
                deactivate.raise_for_status()
            except httpx.HTTPError as error:
                print(f"WARNING: could not deactivate generated API key: {error}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exercise gateway retries, breaker recovery, fallback, and routing."
    )
    parser.add_argument(
        "--gateway-url",
        default=os.getenv("GATEWAY_URL", "http://127.0.0.1:8000"),
    )
    parser.add_argument(
        "--admin-token",
        default=os.getenv("ADMIN_TOKEN", ""),
        help="Defaults to ADMIN_TOKEN from the environment or project .env.",
    )
    parser.add_argument(
        "--timeout-check",
        action="store_true",
        help="Also test timeout fallback; run the gateway with PROVIDER_CALL_TIMEOUT_S=2.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    asyncio.run(
        run(
            gateway_url=args.gateway_url,
            admin_token=args.admin_token,
            run_timeout_check=args.timeout_check,
        )
    )


if __name__ == "__main__":
    main()
