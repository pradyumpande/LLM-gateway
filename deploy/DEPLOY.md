# Deploying the gateway (free tier)

The public deployment runs the **lite** image on Render's free plan. Lite uses
regex PII detection and Gemini embeddings instead of Presidio and a local
model. Tested locally at 512 MB / 0.25 CPU, it started in about 40 s and used
about 100 MB. Its data lives in free managed services:

| Need | Service | Env var on Render |
|---|---|---|
| Postgres (teams, keys, usage, audit) | Neon | `DATABASE_URL` |
| Redis (auth cache, rate limits, spend, exact cache) | Upstash | `REDIS_URL` |
| Vectors (semantic cache) | Qdrant Cloud | `QDRANT_URL`, `QDRANT_API_KEY` |
| Embeddings, and LLM calls | Google AI Studio (Gemini) | `GEMINI_API_KEY` |
| Optional extra LLM providers | Groq, OpenRouter | `GROQ_API_KEY`, `OPENROUTER_API_KEY` |

Pick one region family for everything (for example Singapore / ap-southeast-1).
Free-tier limits change: check each provider's page when you sign up.

## 1. Create the accounts and fill `deploy/cloud.env`

```powershell
copy deploy\cloud.env.example deploy\cloud.env    # git-ignored; no quotes around values
```

- **Neon**: create a project. Copy the **direct (non-pooled)** connection
  string into `NEON_URL`. Leave `channel_binding=require` in if it's there; the
  gateway strips it.
- **Upstash**: create a Redis database in the same region. Copy the **TLS**
  URL (`rediss://default:<password>@<host>:6379`) into `UPSTASH_URL`. Don't add
  a payment method. The free quota is small, so never load-test the live URL.
- **Qdrant Cloud**: create a free cluster. Copy its URL into `QDRANT_URL`
  and an API key into `QDRANT_API_KEY`.
- **Gemini**: copy `GEMINI_API_KEY` from your `.env` (and Groq / OpenRouter,
  if you use them).
- **ADMIN_TOKEN**: generate a new one. Don't reuse the local token:
  ```powershell
  .\.venv313\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
  ```

## 2. Check the services and create the schema

```powershell
.\.venv313\Scripts\python.exe scripts\check_cloud.py                 # connectivity: 4 x PASS
.\.venv313\Scripts\python.exe scripts\check_cloud.py --apply-schema  # creates 5 tables in Neon (safe to re-run)
```

The checker prints PASS/FAIL only, never URLs or keys. If Upstash fails on
`EVAL with TIME`, the rate limiter can't run there; use another Redis host.

## 3. Push to GitHub

```powershell
.\.venv313\Scripts\python.exe scripts\scan_secrets.py   # must print CLEAN
git push origin day7
```

`render.yaml` deploys the `day7` branch. Edit `branch:` in it if you deploy
from `main`.

## 4. Create the service on Render

1. Sign in to https://render.com with GitHub.
2. **New → Blueprint**, pick this repository. Render reads `render.yaml`.
3. Fill in the secret values it asks for, from `deploy/cloud.env`:
   `NEON_URL` → `DATABASE_URL`, `UPSTASH_URL` → `REDIS_URL`; the others keep
   their names. Leave `GROQ_API_KEY` / `OPENROUTER_API_KEY` empty if you
   don't use them: models without a key are left out of routing. Gemini alone
   is enough (cheap → `gemini-flash-lite`, strong → `gemini-flash`). Groq models
   are also skipped until you add their prices to `config/pricing.yaml`.
4. **Apply**. The first build takes a few minutes.

## 5. Verify the live service

With `URL` as your service address (for example `https://llm-gateway-xxxx.onrender.com`):

- `URL/health` → `{"status":"ok"}`
- `URL/ready` → `postgres: ok`, `redis: ok`, `qdrant: ok`
- `URL/` → the web console. `URL/docs` returns 404 (Swagger is off in production).

## 6. Create demo teams on the live gateway

`seed_demo.py` overwrites `demo_keys.json`, so back up the local keys first:

```powershell
copy demo_keys.json demo_keys.local.json
$env:GATEWAY_URL = "https://llm-gateway-xxxx.onrender.com"
$env:ADMIN_TOKEN = "<the ADMIN_TOKEN from deploy\cloud.env>"
.\.venv313\Scripts\python.exe scripts\seed_demo.py
Remove-Item Env:GATEWAY_URL, Env:ADMIN_TOKEN
```

Or create teams and keys in the console (Admin → Teams).

## How the free tier behaves

- **Cold starts**: Render free services sleep after 15 minutes without
  traffic, and the first request then takes about a minute. Neon also pauses
  after about 5 idle minutes. Open `URL/ready` a minute before a demo.
- **Real models cost real quota**: live requests go to Gemini (and Groq /
  OpenRouter if keys are set). Give demo teams small budgets.
- **No Grafana or Jaeger** on the free deployment (`OTEL_ENABLED=false`). The
  console's account and admin pages show the usage data instead.
- **Redeploys are manual** (`autoDeploy: false`): use *Manual Deploy* in the
  Render dashboard after pushing.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `/ready` shows `postgres: down` | Wrong `DATABASE_URL`: use Neon's direct, not pooled, string |
| `/ready` shows `redis: down` | `REDIS_URL` must start with `rediss://` (TLS) |
| `qdrant: disabled` | Gemini key missing or invalid, so the semantic cache turned itself off |
| Deploy never turns healthy; log says *Routing tier 'cheap' has no models with configured provider API keys* | No LLM key is set: `GEMINI_API_KEY` alone is enough |
| Chat requests fail with 503 `all_providers_failed` | The provider rejected the call (invalid key, quota, model renamed): check the Render logs |
| Admin sign-in rejected | Render's `ADMIN_TOKEN` differs from the one you typed |
