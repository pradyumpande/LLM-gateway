# Day 7 execution log

Executed from `DAY7_CLAUDE_CODE_PROMPT.md` on branch `day7`. All numbers below
are copied from real command output.

| Step | Name | Status |
|---|---|---|
| 0 | Preflight and discovery | PASS |
| 1 | Lite/full switches, `/ready`, pool settings | pending |
| 2 | Dockerfile, compose, nginx, 3 pods | pending |
| 3 | Shared limiter proof, per-pod breakers | pending |
| 4 | Consistent hashing, sharded exact cache | pending |
| 5 | k6 script and runner | pending |
| 6 | Baseline and sweeps | pending |
| 7 | Chaos under load | pending |
| 8 | Results consolidation | pending |
| 9 | Gemini threshold tuning, regex PII evaluation | pending |
| 10 | Lite image under 512 MB, smoke test | pending |
| 11 | Cloud accounts (human gate) | pending |
| 12 | Render deploy (human gate) | pending |
| 13 | Live smoke test | pending |
| 14 | README | pending |
| 15 | Demo script (human records) | pending |
| 16 | Final checks, tag, report | pending |

---

## Step 0: Preflight and discovery: PASS

**Git.** The working tree held one untracked file, `DAY7_CLAUDE_CODE_PROMPT.md`; everything else was already committed (`a251700 new updates`). The human chose to commit it on `day7`. Created branch `day7` from `main` and committed it as `c5e8e58`.

**Tools.**
- Python: the project venv `.venv313` is **3.13.17**; the system `python` is 3.15.0rc1. The prompt expects 3.11/3.12. The venv is kept because the baseline is green on it, and the Docker image still uses `python:3.12-slim`.
- Docker 29.9.3, `docker info`: 8 CPUs, 2983895040 bytes (2.78 GiB). Docker Compose v5.7.0.
- git 2.55.0.windows.5.
- k6: **not installed** (`k6: command not found`). This blocks Step 5.

**Baseline tests.** `.venv313/Scripts/python.exe -m pytest -q`: `452 passed, 2 warnings in 71.23s`.

**Ports.** 9000, 9001, 9002, 8000, 8080 and 8001 were all free (Python socket check). Already running: postgres, redis, qdrant, grafana and jaeger containers.

**Discovery.** `docs/day7_discovery.md`: C1–C8 all PASS. Deviations:
- C2: `build_analyzer()` takes no mode argument, and Presidio is imported at module level. Step 1 fixes this.
- C8: `models.mock.yaml` has an A/B experiment on the cheap tier.

**Helpers.** Created `scripts/_env.py`, `wait_ready.py`, `count_rows.py` and `pod_stats.py`. `seed_demo.py`, `mixed_traffic.py` and `chaos_test.py` now default to `:8080`. `demo_keys.json` was already in `.gitignore`.

**Deviations from the prompt.**
1. **Default URLs use `http://127.0.0.1:8080`, not `http://localhost:8080`.** On this Windows host `localhost` tries IPv6 `::1` first. Docker publishes ports on `127.0.0.1` only, so every new connection would stall about 2 s (measured on Day 6) and distort latency numbers. `GATEWAY_URL` still overrides it.
2. **No task list.** The TaskCreate tool is not available in this session, so this log's step table serves as the task list.

**Human decisions recorded.**
- Commit the prompt file on `day7`.
- **Keep Docker at 2.78 GiB.** Step 2 will try 3 pods and fall back to `--scale gateway=2` (or 1) on OOM, logged as a deviation.

**Verify.**
- `python scripts/wait_ready.py --help` OK. All helpers and the edited scripts compile. `count_rows.py` printed `4008`.
- `pytest -q` after the changes: one run showed `1 failed, 451 passed`; the next 5 full runs were `452 passed`, and 15 runs of the timing-sensitive files (writer, db, audit, streaming, prompts, experiments) had no failures. The failing test's name was not captured, so it is an **unidentified intermittent failure (1 in 7 full runs)**. From now on every run uses `-rf` so a recurrence is named.
