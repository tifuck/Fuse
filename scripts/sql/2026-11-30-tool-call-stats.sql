-- Hourly tool-call counts with the dimensions that say where a failure lives
-- (app/tool_stats.py). Additive only.
--
-- Replaces tool_stats_hourly (2026-11-29), which the new code no longer
-- writes or reads; it stays until no released code uses it. One row per UTC
-- hour, tool, phase ('' direct, 'code' a call a run_code snippet made,
-- 'code_bg' one made after it moved to the background, 'job' how a
-- background command or monitor ended), mode (chat, coding, code_only),
-- agent (main, sub, auto, assistant), os (the host's, for host tools),
-- source (the model's source type), model, status, kind and sig (a scrubbed
-- signature), with call counts, summed and longest latency, argument and
-- output size, and repeats: failures their run had already hit. No user,
-- thread, run, arguments or output. The writer prunes rows older than a year.
--
-- Old code ignores the table; check_schema creates it where this file was not
-- applied.
CREATE TABLE IF NOT EXISTS tool_call_stats (
  hour CHAR(20) NOT NULL,
  tool VARCHAR(64) NOT NULL,
  phase VARCHAR(16) NOT NULL,
  mode VARCHAR(16) NOT NULL DEFAULT '',
  agent VARCHAR(16) NOT NULL DEFAULT '',
  os VARCHAR(16) NOT NULL DEFAULT '',
  source VARCHAR(32) NOT NULL DEFAULT '',
  model VARCHAR(255) NOT NULL,
  status VARCHAR(16) NOT NULL,
  kind VARCHAR(32) NOT NULL,
  sig VARCHAR(128) NOT NULL DEFAULT '',
  calls BIGINT(20) NOT NULL DEFAULT 0,
  total_ms BIGINT(20) NOT NULL DEFAULT 0,
  max_ms BIGINT(20) NOT NULL DEFAULT 0,
  in_chars BIGINT(20) NOT NULL DEFAULT 0,
  out_chars BIGINT(20) NOT NULL DEFAULT 0,
  truncated BIGINT(20) NOT NULL DEFAULT 0,
  repeats BIGINT(20) NOT NULL DEFAULT 0,
  PRIMARY KEY (hour, tool, phase, mode, agent, os, source, model, status, kind, sig),
  KEY tool_call_stats_tool (tool, hour)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
