# LLM Gateway

**A production-style gateway that sits between applications and LLM providers
(Gemini, Groq, OpenRouter), adding security, cost control, caching and
reliability behind one OpenAI-compatible API.**

![Python](https://img.shields.io/badge/Python-3.12-blue) ![FastAPI](https://img.shields.io/badge/FastAPI-async-009688) ![Redis](https://img.shields.io/badge/Redis-rate%20limits%20%26%20cache-red) ![Postgres](https://img.shields.io/badge/PostgreSQL-usage%20%26%20audit-336791) ![Qdrant](https://img.shields.io/badge/Qdrant-semantic%20cache-purple) ![Docker](https://img.shields.io/badge/Docker-3%20replicas%20%2B%20nginx-2496ED) ![Tests](https://img.shields.io/badge/tests-490%2B%20passing-brightgreen)

![Console home](docs/screenshots/home.png)

---

## Why it exists

When a company lets many teams call LLMs directly, it quickly runs into the
same problems:

| Problem | What the gateway does |
|---|---|
| Costs grow with no limit | Per-team **monthly budgets** and **rate limits** |
| Personal data is sent to third-party models | Detects **PII** (email, phone, Aadhaar, PAN, cards) and **masks or blocks** it |
| Users try prompt injection | Scores injection attempts and **blocks** them before any model is called |
| The same questions are paid for again and again | **Exact cache** (Redis) plus a **semantic cache** (Qdrant) for reworded questions |
| A provider goes down or rate-limits you | **Retries, hedging, circuit breakers** and automatic **fallback** to the next model |
| Every request goes to the most expensive model | A **classifier routes** easy prompts to cheap models and hard ones to strong models |
| Nobody knows who spent what | **Usage logs**, a **tamper-evident audit log**, Grafana dashboards and traces |

Apps change one line, the base URL, and keep using the standard OpenAI SDK.

---

## Architecture

```mermaid
flowchart LR
    C[Client apps<br/>OpenAI SDK] --> N[nginx<br/>load balancer]
    U[Web console] --> N
    N --> G1[Gateway pod 1]
    N --> G2[Gateway pod 2]
    N --> G3[Gateway pod 3]
    G1 & G2 & G3 --> R[(Redis<br/>auth cache, rate limits,<br/>spend, exact cache)]
    G1 & G2 & G3 --> P[(PostgreSQL<br/>teams, keys,<br/>usage, audit)]
    G1 & G2 & G3 --> Q[(Qdrant<br/>semantic cache)]
    G1 & G2 & G3 --> LLM[LLM providers<br/>Gemini · Groq · OpenRouter]
    G1 & G2 & G3 -. traces .-> J[Jaeger]
    P --> GF[Grafana]
```

The pods are **stateless**: all shared state lives in Redis and Postgres, so
the rate limit holds across replicas and any pod can serve any request.

### What happens to each request

```mermaid
flowchart LR
    A[Auth<br/>API key → team] --> B[Rate limit<br/>Redis token bucket]
    B --> C[Budget<br/>monthly spend]
    C --> D[Input guardrails<br/>PII + injection]
    D --> E{Cache?<br/>exact → semantic}
    E -- hit --> Z[Response]
    E -- miss --> F[Route<br/>cheap or strong tier]
    F --> H[Call provider<br/>retry · hedge · fallback]
    H --> I[Output guardrail<br/>flag · redact · replace]
    I --> Z
    Z -.-> L[Usage row + audit + trace]
```

Every response tells the caller what happened through headers such as
`X-Model`, `X-Route-Tier`, `X-Cache`, `X-Cost`, `X-Fallback-Chain` and
`X-PII-Masked`. The web console displays them.

---

## Web console (demo)

A built-in UI at `/` for both kinds of user. It's plain JavaScript with no
build step, served by the gateway itself.

| Playground: send a request, see what the gateway did | My account: a team's budget, limits and history |
|---|---|
| ![Playground](docs/screenshots/playground.png) | ![Account](docs/screenshots/account.png) |

| Admin console: usage, teams, keys, providers, audit | Grafana dashboard |
|---|---|
| ![Admin](docs/screenshots/admin-overview.png) | ![Grafana](docs/grafana-dashboard.png) |

- **Team member:** sign in with an API key, try the one-click examples (cache
  hit, semantic hit, strong-tier routing, PII masking, injection block, unsafe
  reply, streaming), and review spend and request history.
- **Admin:** create teams and issue keys, change policies live, revoke keys,
  watch circuit breakers, preview routing, purge the cache, and verify the
  audit log's hash chain.

---

## Results (measured on the curated test sets in `tests/data/`)

| What | Result |
|---|---|
| Router: hard prompts sent to the strong tier (held-out set) | **100%** recall |
| PII detection (48 positive cases) | **100%** recall, 0.89 precision |
| Injection flagging (20 attacks, 20 benign prompts) | **100%** recall, 5% false positives |
| Exact cache hit vs. provider call | **~40 ms** vs. ~300 ms median |
| Lite image on a 512 MB / 0.25 CPU limit | Starts in ~40 s, uses **~100 MB** |

These are small hand-built datasets, so treat them as sanity checks rather
than production guarantees.

---

## Engineering highlights

- **Shared rate limiting across replicas**: an atomic **Lua token bucket** in
  Redis, so 3 pods enforce one limit.
- **Fail-open where it's safe, fail-closed where it matters**: if Qdrant or
  embeddings are down, the gateway serves without the semantic cache; if the
  key database is unreachable, it answers 503 rather than skipping auth.
- **Tamper-evident audit log**: each row stores the hash of the previous one,
  and database triggers reject updates and deletes.
- **Privacy by design**: only metadata (tokens, cost, status, flags) is
  logged, never prompt or reply text.
- **Non-blocking logging**: usage is written in background batches through a
  separate connection pool, so slow logging can't starve the request path.
- **Hang-proof I/O**: database calls on the request path, health checks and
  startup warmups all have time limits, so a frozen dependency can't freeze
  the gateway.
- **Two images from one Dockerfile**: *full* (Presidio NER + a local
  embedding model) for local use, *lite* (regex PII + Gemini embeddings) for a
  free 512 MB cloud host.
- **Observability**: OpenTelemetry traces in Jaeger, Grafana dashboards, and
  request IDs on every response.
- **490+ automated tests**, including integration tests against real Redis,
  Postgres and Qdrant.

---

## Tech stack

| Layer | Technology |
|---|---|
| API | Python 3.12, **FastAPI**, Uvicorn, httpx (async throughout) |
| Data | **PostgreSQL** (asyncpg), **Redis** (Lua scripts), **Qdrant** (vector search) |
| AI / NLP | Microsoft **Presidio** + spaCy, fastembed (`bge-small-en-v1.5`), Gemini embeddings |
| LLM providers | Gemini, Groq, OpenRouter (all via OpenAI-compatible APIs) |
| Infra | **Docker Compose**, nginx (load balancing, SSE streaming), Render blueprint |
| Observability | OpenTelemetry, Jaeger, Grafana |
| Frontend | Vanilla JS / HTML / CSS single-page console |
| Testing | pytest, pytest-asyncio, mock LLM providers for offline tests |

---

## Run it locally

Requires Docker Desktop.

```bash
cp .env.example .env                       # set ADMIN_TOKEN (and provider keys for real models)
docker compose up -d --scale gateway=3     # gateway, mock LLMs, Redis, Postgres, Qdrant, Grafana, Jaeger
python scripts/seed_demo.py                # creates 4 demo teams; their keys go to demo_keys.json
```

| Open | URL |
|---|---|
| Web console | http://127.0.0.1:8080 |
| API docs (Swagger) | http://127.0.0.1:8080/docs |
| Grafana (admin / admin) | http://127.0.0.1:3000 |
| Jaeger traces | http://127.0.0.1:16686 |

Call it like OpenAI:

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="gw_...")  # a key from demo_keys.json
client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Hi!"}])
```

Run the tests with `pytest -q`. To deploy for free (Render + Neon + Upstash +
Qdrant Cloud), see [deploy/DEPLOY.md](deploy/DEPLOY.md).

---

## Project structure

```
app/
  main.py            request pipeline (auth → limits → guardrails → cache → route → log)
  auth.py, ratelimit.py, budget.py
  guardrails/        PII (Presidio or regex), injection scoring, output rules
  cache/             exact (Redis) and semantic (Qdrant) cache, embedders
  router/            classifier, executor (retry/hedge/fallback), circuit breakers, A/B tests
  usage/, audit.py   batched usage writer, hash-chained audit log
  admin/, ui.py      admin API and the console's data endpoints
  static/            web console
config/              models, tiers, pricing, output rules (YAML)
db/init/             SQL schema
tests/               unit, integration and evaluation tests + datasets
mock_llm/            fake OpenAI-compatible providers for offline testing
```

The detailed technical reference (evaluations, design decisions,
limitations) is in [docs/TECHNICAL.md](docs/TECHNICAL.md).

---

**Author:** [pradyumpande](https://github.com/pradyumpande)
