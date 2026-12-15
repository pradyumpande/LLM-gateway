-- Day 7: versioned prompts. Idempotent: safe to run more than once.
-- Rows are never updated: a new text is a new version.
CREATE TABLE IF NOT EXISTS prompts (
  name       TEXT        NOT NULL,
  version    INT         NOT NULL,
  text       TEXT        NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (name, version)
);
