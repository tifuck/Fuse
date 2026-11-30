-- User endpoints (app/endpoints.py): who may use an endpoint another user
-- shares, and whether they turned it on. One row per endpoint and user:
-- invited (the owner picked them), enabled (they turned it on after the
-- warning, warned_at), hidden (they hid it on Sources). Additive only.
--
-- The endpoints themselves are sources rows of type 'endpoint'. Old code
-- ignores the table; check_schema creates it where this file was not applied.
CREATE TABLE IF NOT EXISTS endpoint_access (
  source_id BIGINT(20) NOT NULL,
  user_id BIGINT(20) NOT NULL,
  invited BIGINT(20) NOT NULL DEFAULT 0,
  enabled BIGINT(20) NOT NULL DEFAULT 0,
  hidden BIGINT(20) NOT NULL DEFAULT 0,
  warned_at VARCHAR(32) NOT NULL DEFAULT '',
  updated_at VARCHAR(32) NOT NULL,
  PRIMARY KEY (source_id, user_id),
  KEY endpoint_access_user (user_id),
  CONSTRAINT endpoint_access_source FOREIGN KEY (source_id) REFERENCES sources (id) ON DELETE CASCADE,
  CONSTRAINT endpoint_access_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
