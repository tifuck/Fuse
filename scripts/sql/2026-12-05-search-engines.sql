-- Web search engines per connector (app/search/health.py) and searches kept
-- across restarts (app/search/engine.py). Additive only.
--
-- search_engine_stats: one row per UTC day, machine and engine: how its
-- requests ended, their summed latency, the last outcome and when a rest
-- (after a block or rate limit) ends. Rows past 14 days are pruned by the
-- writer; a deleted machine takes its rows with it.
--
-- search_cache: a user's search results by query key, until expires_at.
-- Everything a connector fetched is that user's only, so rows are per user
-- and go with the user. Expired rows are pruned by the writer.
--
-- Old code ignores both tables; check_schema creates them where this file
-- was not applied.
CREATE TABLE IF NOT EXISTS search_engine_stats (
  day CHAR(10) NOT NULL,
  host_id BIGINT(20) NOT NULL,
  engine VARCHAR(32) NOT NULL,
  ok BIGINT(20) NOT NULL DEFAULT 0,
  empty BIGINT(20) NOT NULL DEFAULT 0,
  blocked BIGINT(20) NOT NULL DEFAULT 0,
  rate BIGINT(20) NOT NULL DEFAULT 0,
  failed BIGINT(20) NOT NULL DEFAULT 0,
  timeout BIGINT(20) NOT NULL DEFAULT 0,
  late BIGINT(20) NOT NULL DEFAULT 0,
  total_ms BIGINT(20) NOT NULL DEFAULT 0,
  timed BIGINT(20) NOT NULL DEFAULT 0,
  last_outcome VARCHAR(16) NOT NULL DEFAULT '',
  rest_until CHAR(20) NOT NULL DEFAULT '',
  PRIMARY KEY (day, host_id, engine),
  KEY search_engine_stats_host (host_id, day),
  CONSTRAINT fk_search_engine_stats_host FOREIGN KEY (host_id) REFERENCES user_hosts (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS search_cache (
  cache_key CHAR(64) NOT NULL,
  user_id BIGINT(20) NOT NULL,
  expires_at CHAR(20) NOT NULL,
  body MEDIUMTEXT NOT NULL,
  PRIMARY KEY (cache_key),
  KEY search_cache_expires (expires_at),
  KEY search_cache_user (user_id),
  CONSTRAINT fk_search_cache_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
