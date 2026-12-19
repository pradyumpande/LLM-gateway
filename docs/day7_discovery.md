# Day 7 discovery notes (Step 0)

Contracts from `DAY7_CLAUDE_CODE_PROMPT.md` section A3, checked against the code
on branch `day7` (base commit `a251700`).

| # | Contract | Status | Real names / notes |
|---|---|---|---|
| C1 | `app`, `lifespan`, `app.state` holds `db`, `log_pool`, `redis`, `analyzer`, `cache`, `router`, `usage`, `audit` | PASS | `app/main.py`: `async def lifespan(app)` (line 72), `app = FastAPI(title="LLM Gateway", lifespan=lifespan)` (line 211). `app.state` also holds `http_client`, `settings`, `models_config`, `output_rules`, `prompts` (PromptStore), `bg_tasks`. Startup runs in an `AsyncExitStack`. |
| C2 | `pii.py`: `build_analyzer`, `DEFAULT_ENTITIES`, `LABELS`, `MaskState`, `mask_text`, `resolve_overlaps`, `mask_messages` | PASS (one deviation) | All present. **Deviation:** `build_analyzer()` takes no arguments, and `presidio_analyzer`, `NlpEngineProvider` and `app.guardrails.recognizers` are imported at module level (Step 1b changes this). Also present: `SUPPORTED_ENTITIES`, `InputTooLongError`, `total_text_chars`, `mask_pii`. |
| C3 | `FastEmbedEmbedder(name, dim, async embed, embed_sync)`; `CacheService.lookup(info)` / `store(...)`; `collection_name`, `SemanticCache` | PASS | `FastEmbedEmbedder(model_name, cache_dir)`: attributes `name`, `dim`; `embed_sync`, `async embed`. The fastembed import is already lazy (inside `__init__`), raising `EmbedderUnavailableError(RuntimeError)`. `CacheService(redis, semantic, embedder, *, ttl_s, max_bytes, lookup_timeout_s)`; `lookup(info) -> LookupResult`; `store(info, vector, response, cost_usd, model_alias, provider)`. `SemanticCache(client, collection, dim, threshold, ttl_s, embed_model)` with `ensure_collection`, `lookup`, `store`, `purge_expired`, `count_team`, `purge_team`, `purge_all`. `purge_team_cache(app, team_id)` is in `app/cache/service.py`. |
| C4 | `ObservabilityMiddleware` | PASS | `app/middleware.py`. Headers are set in `send_wrapper`'s `http.response.start` branch (`X-Request-Id`, `X-Trace-Id`, `X-PII-Masked`, `X-Injection-Flag`). |
| C5 | Admin API | PASS | `X-Admin-Token`. `POST /admin/teams` body `name, monthly_budget_usd, rate_limit_rpm, burst` (+ `pii_action`, `output_action`), response has `id`. Caps: `rate_limit_rpm`/`burst` only `gt=0`, `monthly_budget_usd` only `ge=0` (the DB column is the real cap). `POST /admin/teams/{id}/keys` response has `key`. `DELETE /admin/cache?everything=true` (or `team_id=`). `GET /admin/providers`, `GET /admin/logging`, `GET /admin/audit/verify`, `POST /admin/providers/{name}/reset` all exist. Extra: `GET /admin/audit`, `POST /admin/spend/reseed`, `POST /admin/prompts`, `PATCH /admin/teams/{id}`, `GET /admin/teams`, `DELETE /admin/keys/{id}`, `POST /admin/route-preview`. |
| C6 | Scripts and test data | PASS | All present: `scripts/run_mocks.py`, `seed_demo.py`, `mixed_traffic.py`, `chaos_test.py`; `tests/eval_guardrails.py`, `tests/tune_threshold.py`, `tests/data/cache_pairs.jsonl`, `tests/data/pii_cases.jsonl` (plus `guardrail_cases.jsonl`, `injection_cases.jsonl`, `route_cases.jsonl`). Also `scripts/make_dashboard.py`. |
| C7 | Config, SQL, Grafana | PASS | All present. Extra migration `db/init/003_prompts.sql` (prompt versions). Grafana: `grafana/provisioning/{datasources,dashboards}/*.yml`, `grafana/dashboards/llm-gateway.json`. |
| C8 | Mock aliases and tiers | PASS (one deviation) | Aliases `cheap-a, cheap-b, strong-b, strong-c, mock-fast`; tiers `cheap: [cheap-a, cheap-b]`, `strong: [strong-b, strong-c]`. **Deviation:** `config/models.mock.yaml` also has an A/B experiment, `cheap_order_test` (90% `[cheap-a, cheap-b]`, 10% `[cheap-b, cheap-a]`), so about 10% of cheap-tier requests try `cheap-b` first. This affects breaker counts (Step 3) and chaos numbers (Step 7); handled when `config/models.compose.yaml` is created. |

## Specific notes requested by Step 0

- **lifespan:** `app/main.py`, `async def lifespan(app)`. Settings come from `Settings()`, also stored on `app.state.settings`.
- **Settings class:** `app.config.Settings(BaseSettings)`, with lowercase field names read from upper-case env vars. Relevant: `database_url`, `redis_url`, `qdrant_url`, `qdrant_api_key`, `admin_token`, `models_config_path`, `embed_model` (default `BAAI/bge-small-en-v1.5`), `fastembed_cache_dir`, `semantic_enabled`, `semantic_threshold`, `cache_ttl_seconds`, `cache_lookup_timeout_s`, `log_pool_max` (default 3), `usage_queue_max`, `usage_batch_size`, `usage_flush_interval_s`, `audit_queue_max`, `otel_enabled`, `otel_exporter_otlp_endpoint`, `otel_sample_ratio`, `output_*`.
- **Auth key-row fetch:** `app/auth.py` `authenticate()`. It checks the Redis cache first (`auth:{hash}`, 60 s TTL), then `_lookup(db, hashed_key)` (`db.fetchrow` on the `api_keys JOIN teams` query) under `app.db.bounded(..., AUTH_DB_TIMEOUT_S=5)`. `app.db.DB_UNAVAILABLE` errors are **converted** into an OpenAI-shaped `503 auth_unavailable` with `Retry-After: 5` (not raised). No retry yet: Step 1d adds one. The prompt asks for code `db_unavailable` / `Retry-After: 2`; see the Step 1 log entry for how this is reconciled.
- **Transient DB errors:** the list lives in `app/db.py` as `DB_UNAVAILABLE`; `app/usage/writer.py` has `TRANSIENT = DB_UNAVAILABLE`.
- **DB pools:** `app/db.py`: `create_pool(dsn, *, max_size=10, **kwargs)` (`min_size=1`) and `create_log_pool(dsn, max_size)` (adds `command_timeout=20`). The main pool is created with no timeouts.
- **Redis client:** `app/redis_client.py`: `create_client(url)` = `redis.from_url(url, decode_responses=True)`, with no socket timeouts yet.
- **CacheService construction:** in `lifespan`, `CacheService(app.state.redis, semantic, embedder, ttl_s=..., max_bytes=..., lookup_timeout_s=...)`. `semantic` is `None` when semantic caching is disabled or Qdrant fails.
- **Admin payload field names:** as listed in C5; they match the prompt.
- **Mock server:** `mock_llm/main.py` reads `MOCK_NAME`, `MOCK_DELAY_MS` (default 200) and `MOCK_FAIL_RATE`; control endpoints `GET/POST /_control`, `GET /_stats`, `POST /_reset_stats`. The last user text is a local `last` in `chat()`.
- **Existing endpoints:** `/health` (shallow) and `/v1/models`; there is no `/ready` yet.

## Environment

- Python in the project venv (`.venv313`) is **3.13.17**, not 3.11/3.12 as the prompt states. The 452-test baseline passes on it, so it is kept. The Docker image uses `python:3.12-slim` as the prompt specifies.
- Docker 29.9.3, Compose v5.7.0, 8 CPUs, **2.78 GiB memory** for Docker (human chose to keep it; Step 2 may need to scale down).
- k6 is **not installed** (Step 5 gate).
