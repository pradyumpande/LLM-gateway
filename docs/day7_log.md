# Day 7 execution log

Executed from `DAY7_CLAUDE_CODE_PROMPT.md` on branch `day7`. All numbers below
are copied from real command output.

| Step | Name | Status |
|---|---|---|
| 0 | Preflight and discovery | PASS |
| 1 | Lite/full switches, `/ready`, pool settings | PASS |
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

---

## Step 1: Lite/full switches, `/ready`, pool settings: PASS

**What changed.**
- **1a Settings** (`app/config.py`, `.env.example`): `PII_MODE` (`presidio`|`regex`, Literal-validated), `EMBED_BACKEND` (`fastembed`|`gemini`), `GEMINI_EMBED_MODEL`, `GEMINI_EMBED_DIM`, `DB_POOL_MAX`, `DB_POOLER`, `CACHE_REDIS_URLS`, `DOCS_ENABLED`. An invalid `PII_MODE` fails with `Input should be 'presidio' or 'regex'`.
- **1b Regex PII** (`app/guardrails/regex_engine.py`, as given). `build_analyzer(mode)` returns `RegexAnalyzer` for `regex`, and imports Presidio lazily for `presidio`. A missing Presidio raises a clear `RuntimeError` naming `PII_MODE=regex`.
- **1c Gemini embedder** (`GeminiEmbedder` in `app/cache/embedder.py`). The key travels in the `x-goog-api-key` header, never in the URL. At startup the embedder is warmed up and its vector length checked; any failure disables the semantic cache. The Qdrant collection is named from `embedder.name`. `ensure_collection` is retried 5 times, 2 s apart.
- **1d DB, Redis, auth.**
  - `db.create_pool(dsn, max_size=, pooler=)` sets `timeout=10`, `command_timeout=20` and `max_inactive_connection_lifetime=240`. `statement_cache_size` is 0 behind a pooler, otherwise 100.
  - Redis client: `socket_timeout=2`, `socket_connect_timeout=2`, `health_check_interval=30`.
  - Auth retries the key lookup once after 0.5 s, then returns `503 db_unavailable` with `Retry-After: 2`.
- **1e** Added `GET /ready`, gated `/docs` and `/openapi.json` on `DOCS_ENABLED` (redoc off), added an `X-Pod` header on every response, and added the mock's `GET /_last`.
- **1f** New tests: `test_lite_imports.py`, `test_regex_engine.py`, `test_pii_modes.py`, `test_gemini_embedder.py`, plus `/ready` 200 and 503 tests in `test_main.py`.

**Test updates (spec changes, no assertion weakened).**
- The fake `Settings` namespaces gained the new fields.
- `test_db_clients.py` asserts the new pool and Redis kwargs, and a new test covers `pooler=True` setting `statement_cache_size=0`.
- `test_main.py`:
  - The two pools are now both `create_pool` calls; the test asserts both sets of kwargs.
  - The analyzer is built with `settings.pii_mode`.
  - Fake embedders got an async `embed`, because startup now warms them up.
  - The semantic test asserts the collection is named from `embedder.name`.
  - The Qdrant-failure test patches the retry delay to 0 and now also asserts 5 attempts.
  - The analyzer-warmup test turns `semantic_enabled` on, because the embedder is now built only when the semantic cache is enabled.
- Three `build_analyzer` fakes (`lambda: ...`) now accept the mode argument.
- Auth outage tests expect `db_unavailable` / `Retry-After: 2` and 2 lookups. A new test covers a cold DB that succeeds on the retry.

**Verify.**
- `pytest -q -p no:cacheprovider -rf`: **`476 passed, 2 warnings in 91.26s`**. This includes all Day 1–6 tests and the existing PII API tests, which run in the default `presidio` mode.
- `grep -rn "presidio\|spacy\|fastembed" app/`:
  - `fastembed` is imported inside `FastEmbedEmbedder.__init__`.
  - In `pii.py`, Presidio is imported only under `TYPE_CHECKING` and inside `build_analyzer`'s `try/except ImportError`.
  - The one module-level import is in `app/guardrails/recognizers.py`. That module is imported only lazily, from `build_analyzer`, `mask_pii` and `inspect_input`.
  - `test_lite_imports.py` proves `import app.main` works with presidio, spacy and fastembed blocked.
- Regex PII on `tests/data/pii_cases.jsonl` at threshold 0.5: **TP=48 FP=6 FN=0, precision=0.889, recall=1.000** (bar: 0.85). All 6 FPs are Verhoeff-valid 12-digit numbers labelled as non-Aadhaar ("Parcel UID 482917305614", "Order UID …", "Batch UID …", "Tracking UID …", "Reference UID …", "Dispatch UID …"). Regex cannot use the surrounding context, so it can't tell these apart; Step 9 will report this.

**Deviations from the prompt.**
1. `app/guardrails/recognizers.py` keeps its module-level Presidio import. It is the Presidio plugin module and is now only imported lazily, so the lite image never loads it.
2. Auth's 503 code is `db_unavailable` with `Retry-After: 2`. It replaces Day 6's `auth_unavailable`/`Retry-After: 5`, and the README was updated to match. Each lookup attempt is wrapped in `db.bounded(..., 5)` rather than `wait_for`, because on a frozen DB `wait_for` hangs on asyncpg's cancel (measured on Day 6).
3. `/ready` probes use `db.bounded` instead of `asyncio.wait_for`, for the same reason. It also handles `app.state.cache` being `None`.
4. `db.create_log_pool` was removed. Both pools come from `db.create_pool` with their own `max_size`.
5. The embedder fail-open covers `fastembed` too, not only Gemini: if the model can't load, the gateway serves exact cache only.
6. The Gemini key is read from the existing `settings.gemini_api_key` field.
7. `/docs` gating reads a module-level `Settings()` (`_boot_settings`), which is also passed to `setup_tracing`. Before, `setup_tracing` created its own instance.
