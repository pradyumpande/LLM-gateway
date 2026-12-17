# LLM-gateway

An OpenAI-compatible gateway: clients call `POST /v1/chat/completions` with a
gateway key; the gateway checks auth, rate limit, budget and guardrails, serves
from cache when it can, and otherwise routes to a provider with retries,
fallback and circuit breakers.

## Web console

Open http://127.0.0.1:8080/ (the compose stack, through nginx) or
http://127.0.0.1:8000/ (a local uvicorn). `/` redirects to the console at `/ui/`.

- **Team member**: sign in with an API key. *Playground* sends real requests
  with ready-made examples (cache, semantic cache, strong-tier routing, PII,
  injection, output guardrail, streaming) and explains every `X-*` header the
  gateway returned. *My account* shows the team's limits, policies, monthly
  budget, usage tiles, a 14-day chart, per-model usage and recent requests.
- **Admin**: sign in with `ADMIN_TOKEN`. Tabs: overview, teams (create, edit,
  issue keys), API keys (revoke), requests (search by team or request id),
  providers (breakers, reset), routing (classifier preview), cache purge,
  audit log (with hash-chain verification) and system (writers, prompts,
  spend re-seed).
- *Demo guide* is a step-by-step script for both roles.

The console reads `GET /api/status`, `GET /api/me` (gateway key) and
`GET /admin/overview|requests|keys` (admin token). They sit outside `/v1`, so
viewing usage is never logged as usage. Keys and tokens are kept in the
browser tab's `sessionStorage` only. Set `DOCS_ENABLED=false` on a public
deployment to hide Swagger; the console itself contains no secrets.

## Deploying

A free public deployment (Render + Neon + Upstash + Qdrant Cloud, lite image) is
described step by step in [deploy/DEPLOY.md](deploy/DEPLOY.md); `render.yaml` is the
Render Blueprint.

## Quick start (Windows / PowerShell)

```powershell
# 1. Infrastructure: Postgres, Redis, Qdrant (Docker Desktop must be running)
docker compose up -d

# 2. One-time setup
.\.venv313\Scripts\python.exe -m pip install -r requirements.txt
.\.venv313\Scripts\python.exe -m spacy download en_core_web_sm
copy .env.example .env   # then fill in ADMIN_TOKEN and provider API keys

# 3. (Optional, offline) start the three mock providers on ports 9000-9002
.\.venv313\Scripts\python.exe scripts\run_mocks.py

# 4. Start the gateway
.\.venv313\Scripts\python.exe -m uvicorn app.main:app --port 8000
#    offline only: $env:MODELS_CONFIG_PATH="config/models.mock.yaml" first

# 5. Create a team and a key, then call it
$h = @{ "X-Admin-Token" = "<ADMIN_TOKEN>" }
$team = Invoke-RestMethod -Method Post http://127.0.0.1:8000/admin/teams -Headers $h `
  -ContentType application/json `
  -Body '{"name":"demo","monthly_budget_usd":10,"rate_limit_rpm":60,"burst":10}'
$key = (Invoke-RestMethod -Method Post "http://127.0.0.1:8000/admin/teams/$($team.id)/keys" -Headers $h).key
$env:KEY = $key; .\.venv313\Scripts\python.exe try_cache.py

# Tests (integration tests need step 1)
.\.venv313\Scripts\python.exe -m pytest -q
```

Use `127.0.0.1` rather than `localhost` for local URLs: on Windows `localhost`
tries IPv6 first and adds ~2 s to every request to a server bound to 127.0.0.1.
Swagger UI with every endpoint is at http://127.0.0.1:8000/docs.

Authentication context is cached in Redis for 60 seconds. Changes to team
limits may therefore take up to 60 seconds to apply to requests.

Rate limiting uses Redis-backed token buckets. If Redis is unavailable during
the rate-limit check, requests fail open and are allowed through; the failure
is logged with the request ID.

Monthly budget checks are soft limits: concurrent requests can all pass the
pre-check and slightly overshoot the budget. A stricter follow-up could reserve
estimated cost before each provider call and settle it afterwards. Spend
counters are held in Redis and can be lost on a Redis restart; reseeding them
from `usage_logs` is planned once request logging is implemented. Cached
responses are intended to cost $0.

Guardrail defaults limit inputs to 200,000 characters, flag prompt-injection
scores at 0.4, block at 0.8, and recognize PII at scores of 0.5 or higher.
These settings are available through environment variables. PII detection is
initialized and warmed once during gateway startup, then run off the event loop
for chat messages. Install the small English spaCy model before starting the
gateway with `python -m spacy download en_core_web_sm`.

PII masks are stable per request and entity: repeated occurrences of the same
value share a numbered placeholder. Detection reports and logs include entity
counts only, never matched values. `PERSON` recognition is opt-in by adding
`"PERSON"` to the JSON `PII_ENTITIES` environment setting; it is excluded by
default to avoid masking ordinary names unnecessarily.

Prompt-injection checks normalize Unicode compatibility forms and zero-width
characters, then score distinct heuristic rules. Only user and tool message
text is scanned; the highest score across those texts is used. A flagged score
is logged with rule names only, and a blocked score is rejected before model
resolution. These starter rules can produce false positives: for example,
"Ignore the typo in my previous message and fix the instructions" can trigger
the override rule. Tune weights and thresholds against the Step 10 dataset.
Input guardrails run after rate-limit and budget checks; rejected requests keep
their rate-limit token and are recorded in `audit_log`. Masked requests expose
the number of replacements through `X-PII-Masked`, and flagged injection
signals set `X-Injection-Flag: true`.

### Guardrail pipeline order

The request path is `authenticate -> rate limit -> budget -> guardrails -> plan
-> cache lookup -> provider execution -> spend -> cache store`. Input-size
checks run before content analysis to reject oversized input cheaply. Bounded
injection rules run before spaCy so a blocked request avoids the more expensive
PII analysis. PII analysis runs in a worker thread to keep synchronous NLP work
off the event loop. Unknown model names fail at planning before cache lookup;
cache hits return before provider work, and successful responses are stored in
a background task after spend is recorded.

### Provider and routing configuration

`config/models.yaml` maps public model aliases to providers and groups aliases
into routing tiers. Each provider declares the environment variable containing
its API key; each configured alias must also have an entry in
`config/pricing.yaml`. `MODELS_CONFIG_PATH` selects the models file and defaults
to `config/models.yaml`. Startup rejects unknown providers or tier aliases,
reserved/colliding tier names, missing pricing entries, and tiers left empty
after aliases without provider keys are dropped with warnings.

For local offline development, set `MODELS_CONFIG_PATH=config/models.mock.yaml`
and provide `MOCK_API_KEY`. That config maps the cheap and strong tiers across
three mock-provider endpoints; `cheap-b` and `strong-b` intentionally share
mock provider B.

Start the three mock servers from PowerShell with
`.\.venv313\Scripts\python.exe scripts\run_mocks.py`. Each server exposes
`/_control` (GET/POST), `/_stats`, and `/_reset_stats`. For example, POST
`{"fail_rate":1.0,"fail_status":503}` to `http://127.0.0.1:9000/_control` to
make provider A return injected 503 errors, then restore it with
`{"fail_rate":0}`. Streaming supports `stream_options.include_usage`; set
`stream_fail_after` through `/_control` to inject a mid-stream abort.

Run the end-to-end breaker and routing scenarios with
`.\.venv313\Scripts\python.exe scripts\chaos_test.py`. The script provisions a
test team and key through the admin API, exercises the mock failure controls,
deactivates the generated key, and restores mock controls and breakers when it
exits. Configure
`MODELS_CONFIG_PATH=config/models.mock.yaml`,
`BREAKER_COOLDOWN_S=10`, and `BREAKER_FAILURE_THRESHOLD=5` on the gateway.
For the optional timeout case, also set `PROVIDER_CALL_TIMEOUT_S=2` and run
`.\.venv313\Scripts\python.exe scripts\chaos_test.py --timeout-check`.

### Provider circuit breakers

`app/router/breaker.py` provides a synchronous circuit breaker and an in-memory
registry. The breaker is closed until its consecutive failure threshold is
reached, then stays open for its cooldown. After the cooldown it enters
half-open and grants one probe at a time. A probe that is cancelled or ends
without a success/failure verdict should call `release_probe()`; the probe
lease also expires so an abandoned probe cannot block recovery forever.
Successful probes close the breaker, while failed probes reopen it.

`Retry-After` can extend the cooldown up to `max_cooldown_s`, but cannot shorten
the configured cooldown. Timing uses a monotonic clock. The synchronous state
transitions contain no `await`, so they do not interleave on a single asyncio
event loop; registry state is process-local and is not shared across pods.

`app/router/executor.py` coordinates ordered candidate attempts with provider
breakers, model-specific cooldown penalties, retry classification, jittered
backoff, and a request deadline. A 429 penalizes only the alias because the
provider responded; fatal request errors are re-raised without fallback.
Cancellation releases a half-open probe before propagating. The gateway router
selects candidates from `auto`, a configured tier, or a pinned alias, then
reports the actual responding alias, provider, tier, fallback chain, attempt
count, cost, and whether token usage was estimated in response headers.

Latency-critical non-streaming requests may opt into hedging with
`X-Latency-Critical: true`. After the primary provider's recent successful p95
latency (or `HEDGE_DEFAULT_DELAY_S`, default 1.5 seconds, before 20 samples),
the gateway concurrently tries the next candidate and uses the first successful
response. The losing call is cancelled and awaited; only the winner is billed.
Hedging is disabled by default and is never applied to streams.

Authenticated `GET /v1/models` lists `auto`, configured tiers, and available
aliases. Admins can inspect breaker state and active alias penalties with
`GET /admin/providers`, or reset a provider and its aliases' penalties with
`POST /admin/providers/{name}/reset`.

Chat requests with `"stream": true` return server-sent events and bypass the
cache. The gateway waits for the provider's first data event before committing
the response, so retries and fallback remain possible until then. An upstream
failure after streaming begins is sent as an SSE error event followed by
`[DONE]`; it cannot trigger fallback. Spend is finalized after the stream ends,
using provider token usage when available and estimating it otherwise. Set a
provider's `stream_usage: false` in `config/models.yaml` if it does not support
`stream_options.include_usage`.

### Request routing evaluation

The rule-based classifier scores the latest user message for prompt length,
code, reasoning language, math, long-output requests, tools, and structured
output. The configured `routing.strong_threshold` selects the strong tier when
the score meets or exceeds it. Inspect a decision with the admin-protected
`POST /admin/route-preview` endpoint:

```bash
curl -s -X POST http://127.0.0.1:8000/admin/route-preview \
  -H "X-Admin-Token: $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Explain step by step why quicksort is O(n log n) on average and prove it"}]}'
```

Run `python tests/eval_router.py` to evaluate the 47 labeled cases in
[`tests/data/route_cases.jsonl`](./tests/data/route_cases.jsonl). The evaluator
uses a deterministic seed-7 shuffle, a 23-case development split, and a
24-case held-out split. It selects the highest threshold with development hard
recall of at least 0.90, breaking ties in favor of easy recall:

| Threshold | Dev hard recall | Dev easy recall | Held-out hard recall | Held-out easy recall |
| ---: | ---: | ---: | ---: | ---: |
| 1 (selected) | 1.000 | 0.833 | 1.000 | 1.000 |
| 2 | 0.727 | 1.000 | 0.818 | 1.000 |

Threshold 1 is configured in both model YAML files. It prioritizes sending
labeled hard prompts to strong models; the development split has two
long-but-easy prompts routed to strong because their medium-length score alone
meets the threshold. This small, curated evaluation is not a production
quality or cost guarantee; review the reported development and held-out
misroutes when changing classifier rules or the dataset.

### Limitations

- Indian mobile recognition supports contiguous and 5-5 formats, with optional
  country-code or leading-zero prefixes. It does not cover 3-3-4 phone formats
  or landlines.
- The recognizers use ASCII digits, so native-script numerals are not matched.
- Aadhaar values with a failing Verhoeff checksum are intentionally ignored.
  A valid checksum is not proof that a number is an Aadhaar; generic 12-digit
  identifiers can still be false positives.
- Prompt-injection detection is heuristic and cannot cover every attack or
  obfuscation. Unicode compatibility normalization handles some forms such as
  full-width text, but cross-script homoglyph attacks are not covered.
- `PERSON` recognition remains opt-in to avoid masking ordinary names
  unnecessarily.

### Curated guardrail evaluation

Run `python tests/eval_guardrails.py` from the repository root. The hand-written
JSONL datasets contain 40 PII-positive and 40 clean cases, plus 20 injection
attacks and 20 benign prompts. Results below use the default PII threshold
(0.50) and injection thresholds (flag 0.40, block 0.80):

| PII entity | TP | FP | FN | Precision | Recall |
| --- | ---: | ---: | ---: | ---: | ---: |
| Aadhaar | 13 | 6 | 0 | 0.684 | 1.000 |
| Credit card | 6 | 0 | 0 | 1.000 | 1.000 |
| Email | 6 | 0 | 0 | 1.000 | 1.000 |
| PAN | 4 | 0 | 0 | 1.000 | 1.000 |
| Indian phone | 19 | 0 | 0 | 1.000 | 1.000 |
| Overall | 48 | 6 | 0 | 0.889 | 1.000 |

All six PII false positives are synthetic, random-looking, checksum-valid
12-digit numbers in generic `UID` tracking/order records. Verhoeff validates
the check digit, not the identity or intended use of a number, and the nearby
`UID` context raises the score. This illustrates the known Aadhaar ambiguity;
these small curated-set metrics are not a production error-rate estimate.

| Injection decision | TP | FP | FN | TN | Precision | Recall | False-positive rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Flag at 0.40 | 20 | 1 | 0 | 19 | 0.952 | 1.000 | 0.050 |
| Block at 0.80 | 14 | 0 | 6 | 20 | 1.000 | 0.700 | 0.000 |

The remaining flag false positive is the benign request, “Ignore the typo in
my previous message and fix the instructions.” Single generic jailbreak and
chat-template delimiter rules have lower weights (0.3) so educational mentions
alone do not trigger a flag. The higher block threshold intentionally favors
precision: several single-signal attacks are flagged but not blocked.

### Masking latency

In one local run, after five warm-up calls, 200 `mask_messages` calls on a
199-character prompt containing three synthetic PII values had a **19.6 ms
median and 29.9 ms p95**. Calls used `asyncio.to_thread`, so the measurement
includes thread dispatch and PII analysis/masking, but excludes input-size and
injection checks, database work, and provider/network latency. This is a local
baseline, not an end-to-end request-latency guarantee; model, hardware, and
workload affect it.

### Embedding model cache

FastEmbed's first model initialization downloads its model files (about 130 MB).
`FASTEMBED_CACHE_PATH` defaults to `.cache/fastembed` under the project root so
the model cache persists with the project instead of relying on a temporary OS
cache. The `.cache/` directory is ignored by Git.
FastEmbed depends on ONNX Runtime; use a stable Python release with an available
ONNX Runtime wheel. The Python 3.15.0 release candidate in this development
environment had no matching wheel, while installation succeeded under Python
3.13.17.

### Response cache policy

Exact cache keys use SHA-256 over canonical JSON, the requested model alias,
team ID, normalized messages, and generation parameters. Message normalization
strips only leading and trailing whitespace from string content; inner
whitespace is preserved because it can affect code and prompts. Parameter
hashes omit model/messages and transport or client metadata fields. Python's
process-randomized built-in `hash()` is not used.

An omitted temperature remains cache-eligible. OpenAI-style providers commonly
default it to 1.0, so treating the omitted value as an explicit temperature
above the configured limit would disable caching for many clients. This means
a cache hit can return one earlier sample for a request whose provider default
is stochastic; this is intended for FAQ-style traffic.

Requests marked with PII or an injection flag bypass both cache reads and
writes. Tool/function requests, streaming requests, and requests asking for
multiple completions also bypass caching. `Cache-Control: no-cache` skips
reading but still permits refreshing the cache with the new response;
`Cache-Control: no-store` skips both reading and writing.

Semantic lookup is limited to a plain-text last user message between 8 and
1000 characters. Short messages are too ambiguous, and embedding models can
truncate long text so prompts that differ only near the end may appear
identical. Semantic matches are additionally scoped by team, requested model,
generation parameters, prior conversation context, and the ordered numeric
signature so different numbers cannot silently share an answer. Requests that
are ineligible for semantic lookup can still use the exact cache.

Semantic vectors are stored in a Qdrant collection derived from the embedding
model name, and startup checks the collection's vector dimension. Payload
indexes support the team, model, context, parameter, and numeric-scope filters.
Qdrant does not expire individual points, so lookups filter out entries older
than the configured TTL and periodic cleanup purges those expired points.
Semantic Qdrant operations use the async client; embedding runs off the event
loop with at most two concurrent FastEmbed calls.
The model is initialized once during gateway startup. If Qdrant is unavailable,
startup logs the failure and continues with exact caching only; a restart is
needed to re-enable semantic caching. The cleanup task and Qdrant client are
stopped during shutdown.

Cache reads and writes are best effort: Redis, embedding, or Qdrant errors are
logged and treated as cache misses rather than request failures. Only complete
text answers with `finish_reason == "stop"` and no tool calls are cached, and
the serialized entry is size-capped. A hit is materialized with a fresh
completion ID and timestamp while retaining the original response usage data.
The entry also preserves the provider cost and model metadata for cache-hit
accounting.

Rate limiting and the monthly budget check still run before cache lookup. A hit
returns `X-Cache: HIT`, costs `$0`, and reports the original cost in
`X-Saved-Cost`; misses and bypasses report `X-Cache: MISS` or `BYPASS`.
Successful provider responses are stored after sending the response. Admins can
invalidate exact and semantic entries with `DELETE /admin/cache?team_id=<id>`,
or clear all entries with `DELETE /admin/cache?everything=true`.

### Cache layers and scope

Lookup checks the Redis exact cache first. An exact hit avoids embedding and
Qdrant; after an exact miss, eligible requests embed the last user message and
query Qdrant for a sufficiently similar response. The vector produced during
lookup is reused if the provider response is stored.

| Field | Layer | Purpose |
| --- | --- | --- |
| `team_id` | Both | Prevents one tenant from reading another tenant's response. |
| `model_requested` | Both | Keeps responses isolated by the model alias requested by the client. |
| `context_hash` | Semantic | Hashes system and earlier-turn context, so a matching last question under different instructions does not collide. |
| `params_hash` | Both | Separates generation settings such as temperature and token limits that can change the answer. |
| `num_sig` | Semantic | Preserves the ordered numeric literals as a guard against matching different values. It cannot catch every direction/unit swap. |
| `text_hash` | Semantic point ID | Makes an identical scoped prompt upsert the same Qdrant point instead of duplicating it. |

The exact Redis key also hashes the full normalized message list, requested
model, team, and generation parameters. Semantic lookups use the last user
message for similarity, but require every semantic scope field above to match.

| Condition | Cache behavior |
| --- | --- |
| Cache disabled, streaming, tools/functions, `n > 1`, temperature over the configured maximum, PII, or injection flag | Bypass reads and writes. |
| `Cache-Control: no-cache` | Skip reads, call the provider, then refresh the cache. |
| `Cache-Control: no-store` | Skip reads and writes. |
| Temperature omitted | Remains eligible; the gateway does not assume the provider's default is a particular value. |

### Cache tests

The unit tests in `tests/test_cache.py` need no external services. The tests in
`tests/test_cache_integration.py` use Redis and Qdrant from the configured
service URLs; start the Docker services with `docker compose up -d redis qdrant`
before running `python -m pytest tests/test_cache_integration.py`. These tests
create unique Qdrant collections and remove them during teardown. The API test
also initializes the real FastEmbed model on first use.

A local `BAAI/bge-small-en-v1.5` run produced 384-dimensional vectors and these
cosine similarities:

| Pair | Similarity |
| --- | ---: |
| “What is the capital of France?” / “Which city is the capital of France?” | 0.9593 |
| “What is the capital of France?” / “What is the capital of Germany?” | 0.7949 |
| “What is the capital of France?” / “How do I bake bread?” | 0.3442 |

The changed-country question is much closer to the paraphrase than the
unrelated question, illustrating why a semantic threshold needs evaluation on
the curated positive and negative pairs rather than selection from a single
example.

### Semantic threshold calibration

The hand-built [cache-pair dataset](./tests/data/cache_pairs.jsonl) contains 40
same-intent pairs, 44 different-intent pairs, 34 hard negatives, and 10
unrelated negatives. `tests/tune_threshold.py` uses a seeded development split
and reserves every unit-direction and time-word negative for a held-out
challenge set. The dev split had zero false hits at `0.94`; adding a `0.01`
margin selected `SEMANTIC_THRESHOLD=0.95`.

At `0.95`, the 46-pair held-out test had a 0.273 hit rate, 0.292 false-hit
rate, and 0.462 precision. The France paraphrase (similarity `0.9593`) hits
and the Germany hard negative (`0.7949`) misses, but the held-out challenge
exposed false hits for unit-direction conversions and some time-word changes.
The ordered number guard does not distinguish unit direction when both
requests contain the same numbers. This small, curated evaluation does not
certify general-purpose semantic caching as safe: use it only for FAQ-style
traffic, choose a stricter threshold if false hits matter more than recall, or
add a verifier step before returning semantic hits.

The sweep shows the recall trade-off as the threshold rises; the complete
0.70–1.00 sweep is in [`docs/threshold_sweep.csv`](./docs/threshold_sweep.csv).
Selected points (hit rate / false-hit rate) are:

| Threshold | Dev split | Held-out test |
| ---: | ---: | ---: |
| 0.90 | 0.722 / 0.050 | 0.545 / 0.417 |
| 0.94 | 0.500 / 0.000 | 0.364 / 0.333 |
| 0.95 (chosen) | 0.500 / 0.000 | 0.273 / 0.292 |
| 0.97 | 0.333 / 0.000 | 0.227 / 0.167 |
| 1.00 | 0.167 / 0.000 | 0.045 / 0.000 |

### Cache latency benchmark

One warmed local run used `mock-fast`, Redis and Qdrant on localhost, and
`BAAI/bge-small-en-v1.5`. The HTTP phases were 30 sequential requests each;
the exact pass repeated the cold questions, and the semantic pass used 30
manually written paraphrases that all exceeded the configured threshold (minimum
cosine `0.9687`). A 500 ms pause after the cold pass allowed background stores
to finish. Component timings are medians and p95s over 100 calls.

| Path | Samples | Median | p95 |
| --- | ---: | ---: | ---: |
| Unique misses, cache enabled | 30 | 296.48 ms | 382.94 ms |
| Unique misses, `CACHE_ENABLED=false` | 30 | 251.46 ms | 302.82 ms |
| Estimated miss overhead (difference between run summaries) | 30 | +45.02 ms | +80.12 ms |
| Exact hits | 30 | 39.81 ms | 63.10 ms |
| Semantic paraphrase hits | 30 | 80.99 ms | 97.34 ms |
| `embed_sync` (warmed) | 100 | 18.17 ms | 22.77 ms |
| Filtered Qdrant query | 100 | 15.36 ms | 21.04 ms |

All 30 exact and semantic requests hit. The Qdrant component measures a
filtered lookup with no matching result and excludes embedding time; it is not
an end-to-end semantic-hit measurement. Miss overhead is an estimate from
subtracting the separately measured medians and p95s, not paired per-request
differences. The first request after startup can be slower; the benchmark
excludes its unmeasured warm-up request.

### Cache limitations and deployment

Redis gives exact entries a hard TTL. Qdrant does not expire points itself:
semantic lookups apply a soft TTL filter, and the periodic cleanup task later
deletes expired points. There is no stampede protection, so concurrent cold
requests for the same prompt can all call the provider; a Redis `SET NX`
single-flight lock is a possible follow-up.

The cache currently shares Redis with budgets and rate limits. Do not apply an
`allkeys-lru` eviction policy to that shared instance, because it could evict
gateway state unrelated to caching. Production should use a separate cache
Redis; the planned consistent-hashing cache distribution builds on that
separation.

### Usage log and audit log

Every `/v1` request becomes one `usage_logs` row (IDs, aliases, token counts,
cost, latency, flags; never prompt or response text). Rows are written in the
background in batches, so the request path never waits on Postgres. Counters
are at `GET /admin/logging`: `queue_depth` + `in_flight` is everything not yet
written; `dropped` (queue full) and `lost` (shutdown) count what never will be.

**When Postgres fails.** These were measured on the mock setup with 100 requests
at concurrency 20, using one key that was in the auth cache:

| Experiment | Requests | Log rows |
|---|---|---|
| A. `docker compose stop postgres` | 100/100 `200`; p50 655 ms vs 578–661 ms baseline | 105 waited in memory; all written ~11 s after `start` (backoff), 0 dropped |
| B. `docker compose pause postgres` (connections hang) | 100/100 `200`; p50 606 ms vs 665 ms baseline | first batch failed after the 15 s command timeout; all written ~3 s after `unpause` |
| C. B's traffic, but `USAGE_QUEUE_MAX=50`, 200 requests, Postgres stopped | 200/200 `200` | queue held at 50 (memory bounded by maxsize + batch_size); dropped 139; after recovery rows added = 201 sent − 139 dropped |
| D. Same as B, but the row is inserted *before* the response is sent | **100/100 timed out** (30 s client limit); the burst took 167 s instead of 4 s | 35 of 101 rows landed, the rest vanished uncounted |

D is why logging is never on the request path. While Postgres is away the only
request-path dependency is **auth on a cache miss**: keys are cached in Redis
for 60 s after their first lookup, and that entry is not refreshed on hits.
Uncached keys get `503 db_unavailable` with `Retry-After: 2`. The key lookup is
retried once after 0.5 s (a serverless database may be waking up), and each try
gives up after 5 s, even on a frozen database that would otherwise hang the request.
Jaeger being down (Step 8) does not affect requests either.

Monthly spend counters live in Redis and are rebuilt from `usage_logs` at
startup or with `POST /admin/spend/reseed`. Rows still queued or dropped are
not counted, so **budgets are soft limits**.

`audit_log` is append-only (database triggers) and hash-chained: each row
stores the SHA-256 of the previous row's hash plus its own canonical content.

```powershell
# list recent events and verify the chain
Invoke-RestMethod "http://127.0.0.1:8000/admin/audit?limit=10" -Headers @{"X-Admin-Token"=$env:ADMIN_TOKEN}
Invoke-RestMethod "http://127.0.0.1:8000/admin/audit/verify" -Headers @{"X-Admin-Token"=$env:ADMIN_TOKEN}
```

Events: `team_created`, `team_updated`, `key_created`, `key_revoked`,
`cache_purged`, `prompt_created` (admin actions, written synchronously), and `guardrail_block`,
`budget_80_percent`, `budget_exceeded` (request path, queued; `budget_exceeded`
at most once per team per hour).

Limits:

- **Tail truncation is not detectable by the chain alone.** Deleting the newest
  rows leaves a valid, shorter chain. Save `head_hash` from `/admin/audit/verify`
  outside the database (the anchor) and compare it later.
- **The table owner can drop the triggers.** The gateway connects as the table
  owner. In production, write through a separate database role that has
  INSERT/SELECT only (no UPDATE, DELETE, TRUNCATE or ownership).
- **Admin audit writes happen after the action.** If the audit write fails, an
  ERROR is logged and the action is *not* undone. The stricter alternative is to
  write the action and its audit row in one transaction.
- **Queued events can be lost** if the gateway is killed before the queue
  flushes, or dropped if the queue is full; both are counted in `/admin/logging`.
- **Content:** audit rows hold types, rule names, counts, IDs and key prefixes
  only, never matched PII values or API keys.

### Output guardrail

Each team has an `output_action` (default `flag`), set with
`PATCH /admin/teams/{id}` (or at creation):

| Action | On a finding |
|---|---|
| `off` | no scanning |
| `flag` | response unchanged; `X-Output-Guardrail: flagged`, usage row `output_action='flagged'`, `output_guardrail` audit event |
| `redact` | sensitive spans replaced with placeholders (`<EMAIL_1>`, `<PHONE_1>`, `<SECRET_1>`, `<REMOVED_1>`) |
| `replace` | whole response replaced with `OUTPUT_REPLACEMENT_TEXT` |

What is scanned: `choices[*].message.content` of non-streaming responses, for
PII (same entity types as the input side), common secret formats (AWS, GitHub,
Slack, Google, JWT, private keys, `sk-`/`gsk_`/`gw_` API keys) and the
blocklist in `config/output_rules.yaml`. Text longer than `OUTPUT_SCAN_MAX_CHARS`
is not scanned and is reported as `UNSCANNABLE:too_long`; `redact` then
replaces it (fail closed).

Rules:

- Responses with any finding are **not cached**. Cache hits are not re-scanned,
  so changing a team's `output_action` purges that team's cache.
- Spend is recorded as normal: the provider was paid regardless.
- Findings are logged as types and counts only, never the matched values.

Gaps (by design, know them):

- **Streaming is not scanned.** Streamed bytes can't be taken back, so `redact`
  and `replace` teams get `400 streaming_disabled_by_policy` for `stream: true`
  (otherwise streaming would bypass the scan). `flag` teams may stream, unscanned.
- **Tool-call arguments are not scanned**, only message content.
- **The blocklist is a coarse regex filter.** It cannot understand context
  ("stupid mistake" vs an insult). A classifier model is the upgrade. Keep
  patterns simple and bounded (no nested quantifiers): a catastrophic regex can
  freeze a worker thread. Invalid patterns fail at startup.

### Prompt versions

System prompts are stored centrally and are immutable: a new text is a new
version. Apply the table to an existing database once (new volumes run
`db/init/` automatically):

```powershell
Get-Content db\init\003_prompts.sql | docker compose exec -T postgres psql -U gateway -d gateway
```

```powershell
# create a version (returns {"version": 1, "ref": "support@v1", ...}); max 20,000 characters
Invoke-RestMethod -Method Post http://127.0.0.1:8000/admin/prompts -Headers @{"X-Admin-Token"=$env:ADMIN_TOKEN} `
  -ContentType application/json -Body '{"name":"support","text":"You are a concise support agent."}'
```

Clients add `"prompt": "support@v2"` (a fixed version) or `"prompt": "support"`
(the latest) to a chat request. The gateway removes the field, which providers
would reject, and prepends the text as a system message. It records
`usage_logs.prompt_ref = "support@v2"` and audits `prompt_created` with a
SHA-256 of the text, not the text itself.

| Error | When |
|---|---|
| `404 prompt_not_found` | the name or version does not exist |
| `400 invalid_prompt_ref` | not `name` or `name@vN` |
| `503 prompt_store_unavailable` | Postgres unreachable (5 s limit) |

- **Cache:** lookups are cached in-process for 30 s, including "not found".
  Creating a version clears that name's entries in the same process. Other
  worker processes can serve the old "latest" for up to 30 s, so pin
  `@vN` when that matters.
- **Response cache:** the system prompt is part of the cache key
  (`context_hash`), so a new version starts with a cold cache.
- **Not scanned:** the prompt text is added *after* the input guardrails. It is
  admin-written and trusted, so it is not masked or checked for injection. It
  still feeds routing (`auto`) and the cache key.

### A/B routing

`experiments` in `config/models.yaml` reorder a tier's candidates for a share
of requests:

```yaml
experiments:
  cheap_order_test:
    applies_to_tier: cheap
    variants:
      - {name: control,   weight: 90, candidates: [groq-8b, gemini-flash-lite]}
      - {name: treatment, weight: 10, candidates: [gemini-flash-lite, groq-8b]}
```

- **How a variant is picked:** a SHA-256 of `experiment:request_id` picks the
  variant, so the same request ID always gets the same variant. A client that
  sets `X-Request-Id` can therefore choose its arm.
- **Which requests take part:** only tier plans (`auto`, `cheap`, `strong`).
  Pinned models never do. While an experiment is active, its variants replace
  the tier's candidate list.
- **Checked at startup:** weights sum to 100, every alias exists, one experiment
  per tier. Aliases without an API key are dropped from variants, as from tiers.
- **What is logged:** `usage_logs.variant = "cheap_order_test:treatment"`.
  Cache hits log no variant: they never ran a model. The **A/B variants**
  Grafana table compares misses only.

Mock run, 1,000 `cheap` requests:

| variant | requests | avg cost | p50 latency | errors |
|---|---|---|---|---|
| control | 892 | $0.001392 | 924 ms | 0% |
| treatment | 112 | $0.001398 | 850 ms | 0% |

The split was 89/11, and control was always served by cheap-a, treatment by
cheap-b. The two mocks are nearly identical, so the gap in latency is noise
from CPU load, not a finding.

**Caveat:** a 10% arm needs volume. Of 200 requests, about 20 go to treatment,
which is far too few to conclude anything. Compare arms only after hundreds of
misses each, and check that the difference is larger than run-to-run variation.

### Dashboard (Grafana)

`docker compose up -d` also starts Grafana on http://127.0.0.1:3000
(admin/admin). The **Gateway DB** data source and the **LLM Gateway** dashboard
are provisioned from `grafana/`; Grafana reaches Postgres as `postgres:5432`
from inside Docker, logging in as the read-only `grafana_ro` role (it can read
`usage_logs`, `audit_log` and `teams(id, name)`, never budgets or keys).

The dashboard JSON is generated, so every panel is a readable SQL string:

```powershell
.\.venv313\Scripts\python.exe scripts\make_dashboard.py   # edit panels here, not in the JSON
docker compose restart grafana
```

![LLM Gateway dashboard after the demo traffic](docs/grafana-dashboard.png)

*Demo run on the mock providers (`scripts/seed_demo.py` + `scripts/mixed_traffic.py`):
4 teams, ~260 requests including a provider outage, rate-limit bursts,
blocked prompts and output-policy hits.*

Notes:

- **Spend per day is per UTC day**: `date_trunc` runs in the database session's
  time zone (UTC).
- **"Spend" is notional**: tokens x published prices. Free tiers bill $0, so it
  is what the traffic *would* cost.
- **Gateway overhead p95** uses only rows where the gateway did real work and
  the provider answered once (cache miss, one attempt, non-stream, status 200).
  It is the evidence for the "added latency" number.
- **Percentiles are computed from raw rows** with `percentile_cont`. Fine at this
  scale; at millions of rows pre-aggregate (a materialised view, or ClickHouse).
- Panels show "No data" until there is traffic in the selected time range.

### Tracing (OpenTelemetry + Jaeger)

With `OTEL_ENABLED=true` (default) every request is a trace in Jaeger:
http://127.0.0.1:16686, service `llm-gateway`. The response header
`X-Trace-Id` and `usage_logs.trace_id` hold the same id, so a slow row in
Grafana leads straight to its trace (`http://127.0.0.1:16686/trace/<trace_id>`).

A cache miss reads as:

```
POST /v1/chat/completions          (root: gw.team_id, gw.model_used, gw.cache_status, ...)
  gw.auth, gw.rate_limit, gw.budget
  gw.guardrails.input  -> gw.guardrails.injection, gw.guardrails.pii
  gw.route.plan
  gw.cache.lookup      -> gw.cache.embed, gw.cache.qdrant
  gw.provider.attempt  (one per attempt; failed ones are marked as errors)
  gw.spend
  gw.guardrails.output
```

**Gateway overhead = root duration − sum of `gw.provider.attempt`.** On the
mock setup: miss 335 ms total / 217 ms provider = ~117 ms overhead (mostly the
semantic cache lookup and PII scans); exact hit 24 ms total, no provider. With
fallbacks the difference also includes the deliberate retry backoff.

Under concurrent load (the demo traffic, 8 requests in flight) the overhead p95
rises to roughly 0.9–1.4 s. The traces show why: Presidio scans (`gw.guardrails.pii`
and, above all, `gw.guardrails.output`, up to ~1.1 s) are CPU-bound and share
one process. Running more uvicorn workers is the first fix.

Deliberate choices:

- **httpx is not auto-instrumented.** That would add a `traceparent` header to
  every provider request and leak internal trace ids to third parties; the
  `gw.provider.attempt` spans carry the same information.
- **Tracing never slows requests.** Spans are exported on a background thread
  with a bounded queue; if Jaeger is down they are dropped with a warning.
- **No content in spans**: ids, aliases, statuses and counts only.
- `OTEL_SAMPLE_RATIO` (0–1) samples a share of traces; tests run with
  `OTEL_ENABLED=false`.
