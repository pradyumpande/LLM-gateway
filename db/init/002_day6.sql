-- Day 6 migration. Idempotent: safe to run more than once.

-- usage_logs: new columns
ALTER TABLE usage_logs
  ADD COLUMN IF NOT EXISTS provider_ms INT,
  ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS route_tier TEXT,
  ADD COLUMN IF NOT EXISTS route_score INT,
  ADD COLUMN IF NOT EXISTS usage_estimated BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS stream BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS error_code TEXT,
  ADD COLUMN IF NOT EXISTS output_action TEXT,   -- NULL = not scanned | none | flagged | redacted | replaced
  ADD COLUMN IF NOT EXISTS variant TEXT,
  ADD COLUMN IF NOT EXISTS prompt_ref TEXT,
  ADD COLUMN IF NOT EXISTS trace_id TEXT;
CREATE INDEX IF NOT EXISTS usage_logs_request_id_idx ON usage_logs (request_id);

-- teams: output guardrail policy
ALTER TABLE teams ADD COLUMN IF NOT EXISTS output_action TEXT NOT NULL DEFAULT 'flag';
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'teams_output_action_chk') THEN
    ALTER TABLE teams ADD CONSTRAINT teams_output_action_chk
      CHECK (output_action IN ('off','flag','redact','replace'));
  END IF;
END $$;

-- audit_log: hash chain + append-only. First run only: drop pre-chain test rows.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'audit_no_truncate') THEN
    TRUNCATE audit_log RESTART IDENTITY;
  END IF;
END $$;
ALTER TABLE audit_log ALTER COLUMN prev_hash SET NOT NULL;
ALTER TABLE audit_log ALTER COLUMN hash SET NOT NULL;

CREATE OR REPLACE FUNCTION audit_log_immutable() RETURNS trigger AS $$
BEGIN RAISE EXCEPTION 'audit_log is append-only'; END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_no_update_delete ON audit_log;
CREATE TRIGGER audit_no_update_delete BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
DROP TRIGGER IF EXISTS audit_no_truncate ON audit_log;
CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON audit_log
  FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();

-- read-only role for Grafana (local-only password; use a real secret in the cloud)
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro') THEN
    CREATE ROLE grafana_ro LOGIN PASSWORD 'grafana_ro';
  END IF;
END $$;
DO $$ BEGIN EXECUTE format('GRANT CONNECT ON DATABASE %I TO grafana_ro', current_database()); END $$;
GRANT USAGE ON SCHEMA public TO grafana_ro;
GRANT SELECT ON usage_logs, audit_log TO grafana_ro;
GRANT SELECT (id, name) ON teams TO grafana_ro;   -- never expose keys or budgets
