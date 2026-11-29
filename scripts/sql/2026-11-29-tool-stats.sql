-- Hourly counts of dashboard tool calls (app/tool_stats.py). Additive only.
--
-- One row per UTC hour, tool, phase ('' a direct call, 'code' a call a
-- run_code snippet made, 'code_bg' one it made after moving to the
-- background, 'job' how a background command or monitor ended), model,
-- status (ok, error, exit, interrupted, not_run, refused, note), kind (an
-- error's tool_failures bucket, an exit code's bucket, why run_code refused a
-- call, or what a note counts) and sig (an error's scrubbed first line, or a
-- failed command's program name), with call counts, summed and longest
-- latency, and argument and output size. No user, thread, arguments or
-- output: counts without content. The writer prunes rows older than a year.
-- tool_failures still keeps each failure's detail.
--
-- Old code ignores the table; check_schema creates it where this file was not
-- applied.
CREATE TABLE IF NOT EXISTS tool_stats_hourly (
  hour CHAR(20) NOT NULL,
  tool VARCHAR(64) NOT NULL,
  phase VARCHAR(16) NOT NULL,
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
  PRIMARY KEY (hour, tool, phase, model, status, kind, sig),
  KEY tool_stats_hourly_tool (tool, hour)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
