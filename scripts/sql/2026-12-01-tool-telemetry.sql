-- Tool-call telemetry upgrades (app/tool_stats.py). Additive only.
--
-- tool_call_stats gets four latency buckets, counted for calls that ran
-- (ok, error, exit): under 100 ms, under 1 s, under 10 s, 10 s or more.
-- They give the p50 and p95 estimates the admin telemetry page shows.
--
-- tool_call_stats_daily keeps what hourly rows become once they are older
-- than TOOL_STATS_HOURLY_DAYS (whole UTC days): the same dimensions without
-- the signature, one row per day. The writer moves a day from one table to
-- the other in a single transaction, so a day is in exactly one of them; it
-- prunes daily rows older than TOOL_STATS_DAILY_DAYS.
--
-- Old code ignores the new columns and table; check_schema creates them where
-- this file was not applied. No backfill: rows written before this have zero
-- buckets.
ALTER TABLE tool_call_stats
  ADD COLUMN IF NOT EXISTS ms_lt100 BIGINT(20) NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS ms_lt1s BIGINT(20) NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS ms_lt10s BIGINT(20) NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS ms_ge10s BIGINT(20) NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS tool_call_stats_daily (
  day CHAR(10) NOT NULL,
  tool VARCHAR(64) NOT NULL,
  phase VARCHAR(16) NOT NULL,
  mode VARCHAR(16) NOT NULL DEFAULT '',
  agent VARCHAR(16) NOT NULL DEFAULT '',
  os VARCHAR(16) NOT NULL DEFAULT '',
  source VARCHAR(32) NOT NULL DEFAULT '',
  model VARCHAR(255) NOT NULL,
  status VARCHAR(16) NOT NULL,
  kind VARCHAR(32) NOT NULL,
  calls BIGINT(20) NOT NULL DEFAULT 0,
  total_ms BIGINT(20) NOT NULL DEFAULT 0,
  max_ms BIGINT(20) NOT NULL DEFAULT 0,
  in_chars BIGINT(20) NOT NULL DEFAULT 0,
  out_chars BIGINT(20) NOT NULL DEFAULT 0,
  truncated BIGINT(20) NOT NULL DEFAULT 0,
  repeats BIGINT(20) NOT NULL DEFAULT 0,
  ms_lt100 BIGINT(20) NOT NULL DEFAULT 0,
  ms_lt1s BIGINT(20) NOT NULL DEFAULT 0,
  ms_lt10s BIGINT(20) NOT NULL DEFAULT 0,
  ms_ge10s BIGINT(20) NOT NULL DEFAULT 0,
  PRIMARY KEY (day, tool, phase, mode, agent, os, source, model, status, kind),
  KEY tool_call_stats_daily_tool (tool, day)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
