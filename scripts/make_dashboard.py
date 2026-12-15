"""Generate grafana/dashboards/llm-gateway.json.

Every panel is just a SQL string, so the dashboard is readable and diffable.
Run:  python scripts/make_dashboard.py   then   docker compose restart grafana

Grafana macros used in the SQL:
  $__timeFilter(col)         -> col BETWEEN <dashboard time range>
  $__timeGroupAlias(col,'5m') -> 5-minute bucket, aliased as "time"
  ${team:csv}                -> the Team dropdown's selected ids, comma-separated
"""

import json
import pathlib

DS = {"type": "grafana-postgresql-datasource", "uid": "gateway-pg"}
W = "WHERE $__timeFilter(u.ts) AND u.team_id IN (${team:csv})"  # plain string, not an f-string

OUT = pathlib.Path(__file__).resolve().parents[1] / "grafana" / "dashboards" / "llm-gateway.json"


def target(sql, fmt):
    return [{"refId": "A", "datasource": DS, "format": fmt, "rawQuery": True,
             "editorMode": "code", "rawSql": sql}]


def base(pid, title, typ, sql, fmt, x, y, w, h, desc=""):
    return {"id": pid, "type": typ, "title": title, "description": desc, "datasource": DS,
            "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": target(sql, fmt)}


def stat(pid, title, sql, x, y, w=4, h=4, unit="short", decimals=None, desc=""):
    p = base(pid, title, "stat", sql, "table", x, y, w, h, desc)
    defaults = {"unit": unit}
    if decimals is not None:
        defaults["decimals"] = decimals
    p["fieldConfig"] = {"defaults": defaults, "overrides": []}
    p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": "value", "graphMode": "none", "textMode": "auto", "orientation": "auto"}
    return p


def ts(pid, title, sql, x, y, w, h, unit="short", bars=False, stack=False, desc="", time_from=None):
    p = base(pid, title, "timeseries", sql, "time_series", x, y, w, h, desc)
    if time_from:
        p["timeFrom"] = time_from  # panel-level range, shown as a badge on the panel
    p["fieldConfig"] = {"defaults": {"unit": unit, "custom": {
        "drawStyle": "bars" if bars else "line", "fillOpacity": 60 if bars else 10, "lineWidth": 1,
        "stacking": {"mode": "normal" if stack else "none", "group": "A"}}}, "overrides": []}
    p["options"] = {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}}
    return p


def table(pid, title, sql, x, y, w, h, desc=""):
    p = base(pid, title, "table", sql, "table", x, y, w, h, desc)
    p["fieldConfig"] = {"defaults": {}, "overrides": []}
    p["options"] = {"showHeader": True}
    return p


panels = [
    # ---- row 1: headline numbers -------------------------------------------------
    stat(1, "Requests", "SELECT count(*)::float8 AS requests FROM usage_logs u " + W, 0, 0),
    stat(2, "Spend (notional)", "SELECT COALESCE(SUM(u.cost_usd),0)::float8 AS spend FROM usage_logs u " + W,
         4, 0, unit="currencyUSD", decimals=4,
         desc="Tokens x published prices. Free tiers bill $0, so this is what it WOULD cost."),
    stat(3, "Saved by cache", "SELECT COALESCE(SUM(u.saved_usd),0)::float8 AS saved FROM usage_logs u " + W,
         8, 0, unit="currencyUSD", decimals=4),
    stat(4, "Cache hit rate",
         "SELECT COALESCE(AVG((u.cache_status IN ('exact_hit','semantic_hit'))::int),0)::float8 AS hit_rate "
         "FROM usage_logs u " + W + " AND u.cache_status IS NOT NULL",
         12, 0, unit="percentunit", decimals=1, desc="Hits / requests that reached the cache stage."),
    stat(5, "Gateway overhead p95",
         "SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY u.overhead_ms) AS overhead_p95 FROM usage_logs u "
         + W + " AND NOT u.stream AND u.cache_status = 'miss' AND u.attempts = 1 AND u.status = 200",
         16, 0, unit="ms", decimals=1,
         desc="Total latency minus provider time; cache misses, single attempt, non-stream, 200 only."),
    stat(6, "Guardrail hits",
         "SELECT count(*) FILTER (WHERE u.pii_found)::float8 AS pii_seen, "
         "count(*) FILTER (WHERE u.injection_flag)::float8 AS injection_flagged, "
         "count(*) FILTER (WHERE u.output_action IN ('flagged','redacted','replaced'))::float8 AS output_actions "
         "FROM usage_logs u " + W, 20, 0),

    # ---- row 2: money and volume ----------------------------------------------------
    ts(7, "Spend per team per day",
       "SELECT date_trunc('day', u.ts) AS time, t.name AS metric, SUM(u.cost_usd)::float8 AS spend "
       "FROM usage_logs u JOIN teams t ON t.id = u.team_id " + W + " GROUP BY 1, 2 ORDER BY 1",
       0, 4, 12, 8, unit="currencyUSD", bars=True, stack=True, time_from="7d",
       desc="Always the last 7 days (a daily bar would fall outside short ranges). "
            "Days are UTC: date_trunc runs in the database session's time zone."),
    ts(8, "Tokens by model (5 min)",
       "SELECT $__timeGroupAlias(u.ts,'5m'), u.model_used AS metric, "
       "SUM(u.prompt_tokens + u.completion_tokens)::float8 AS tokens FROM usage_logs u " + W +
       " AND u.prompt_tokens + u.completion_tokens > 0 GROUP BY 1, 2 ORDER BY 1",
       12, 4, 12, 8, bars=True, stack=True),

    # ---- row 3: cache and latency ---------------------------------------------------
    ts(9, "Cache hit rate over time",
       "SELECT $__timeGroupAlias(u.ts,'5m'), "
       "AVG((u.cache_status IN ('exact_hit','semantic_hit'))::int)::float8 AS hit_rate "
       "FROM usage_logs u " + W + " AND u.cache_status IS NOT NULL GROUP BY 1 ORDER BY 1",
       0, 12, 8, 8, unit="percentunit"),
    ts(10, "Latency p50 / p95 (non-stream, 200)",
       "SELECT $__timeGroupAlias(u.ts,'5m'), "
       "percentile_cont(0.5)  WITHIN GROUP (ORDER BY u.latency_ms) FILTER (WHERE u.cache_status = 'miss') AS miss_p50, "
       "percentile_cont(0.95) WITHIN GROUP (ORDER BY u.latency_ms) FILTER (WHERE u.cache_status = 'miss') AS miss_p95, "
       "percentile_cont(0.5)  WITHIN GROUP (ORDER BY u.latency_ms) FILTER (WHERE u.cache_status <> 'miss') AS hit_p50, "
       "percentile_cont(0.95) WITHIN GROUP (ORDER BY u.latency_ms) FILTER (WHERE u.cache_status <> 'miss') AS hit_p95 "
       "FROM usage_logs u " + W + " AND NOT u.stream AND u.status = 200 GROUP BY 1 ORDER BY 1",
       8, 12, 8, 8, unit="ms", desc="Misses and hits are separate distributions; never average them together."),
    ts(11, "Money saved by cache",
       "SELECT $__timeGroupAlias(u.ts,'5m'), SUM(u.saved_usd)::float8 AS saved_usd "
       "FROM usage_logs u " + W + " GROUP BY 1 ORDER BY 1",
       16, 12, 8, 8, unit="currencyUSD", bars=True),

    # ---- row 4: reliability ---------------------------------------------------------
    ts(12, "Errors and rejections (share of requests)",
       "SELECT $__timeGroupAlias(u.ts,'5m'), "
       "AVG((u.status >= 500)::int)::float8 AS server_errors, "
       "AVG((u.status = 429)::int)::float8 AS rate_or_budget_limited, "
       "AVG((u.status BETWEEN 400 AND 499 AND u.status <> 429)::int)::float8 AS client_errors "
       "FROM usage_logs u " + W + " GROUP BY 1 ORDER BY 1",
       0, 20, 12, 8, unit="percentunit"),
    ts(13, "Fallback rate",
       "SELECT $__timeGroupAlias(u.ts,'5m'), "
       "AVG((position('>' in u.fallback_chain) > 0)::int)::float8 AS fallback_rate "
       "FROM usage_logs u " + W + " AND u.fallback_chain IS NOT NULL GROUP BY 1 ORDER BY 1",
       12, 20, 12, 8, unit="percentunit",
       desc="Share of provider-bound requests that needed more than one candidate."),

    # ---- row 5: breakdowns ----------------------------------------------------------
    table(14, "Outcomes",
          "SELECT u.status, COALESCE(u.error_code, '') AS error_code, count(*) AS requests "
          "FROM usage_logs u " + W + " GROUP BY 1, 2 ORDER BY 3 DESC", 0, 28, 8, 8),
    table(15, "Routing mix",
          "SELECT u.route_tier, u.model_used, count(*) AS requests, round(avg(u.cost_usd)::numeric, 6) AS avg_cost "
          "FROM usage_logs u " + W + " AND u.route_tier IS NOT NULL AND u.provider <> 'cache' "
          "GROUP BY 1, 2 ORDER BY 3 DESC", 8, 28, 8, 8),
    table(16, "Security events (audit log)",
          "SELECT event, count(*) AS events FROM audit_log WHERE $__timeFilter(ts) "
          "AND actor NOT LIKE 'test:%' GROUP BY 1 ORDER BY 2 DESC",
          16, 28, 8, 8, desc="Excludes rows written by the test suite (actor test:*)."),
    table(17, "A/B variants (cache misses only)",
          "SELECT u.variant, count(*) AS requests, round(avg(u.cost_usd), 6) AS avg_cost_usd, "
          "percentile_cont(0.5) WITHIN GROUP (ORDER BY u.latency_ms) AS p50_ms, "
          "round(100.0 * avg((u.status <> 200)::int), 1) AS error_pct "
          "FROM usage_logs u " + W + " AND u.variant IS NOT NULL AND u.cache_status = 'miss' "
          "GROUP BY 1 ORDER BY 1",
          0, 36, 24, 6,
          desc="Cache hits never ran a model, so they are excluded. "
               "A 10% arm of 200 requests is ~20 samples: too few to conclude anything."),
]

team_q = "SELECT name AS __text, id AS __value FROM teams ORDER BY name"
dashboard = {
    "uid": "llm-gateway", "title": "LLM Gateway", "tags": ["llm", "gateway"], "editable": True,
    "timezone": "browser", "schemaVersion": 39, "version": 1, "refresh": "10s",
    "time": {"from": "now-6h", "to": "now"}, "annotations": {"list": []},
    "templating": {"list": [{
        "name": "team", "label": "Team", "type": "query", "datasource": DS,
        "query": team_q, "definition": team_q, "refresh": 1, "sort": 1,
        "multi": True, "includeAll": True,
        "current": {"selected": True, "text": ["All"], "value": ["$__all"]}}]},
    "panels": panels,
}

if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(dashboard, indent=2) + "\n", encoding="utf-8")
    print("wrote", OUT.relative_to(OUT.parents[2]), "with", len(panels), "panels")
