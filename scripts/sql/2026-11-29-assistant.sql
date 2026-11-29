-- Personal assistant profiles (app/assistant.py, docs/assistant.md › Core):
-- one row per user with the assistant's name, its avatar spec (compact JSON,
-- at most 400 bytes), its settings JSON, whether setup ran, and its hidden
-- thread (a chat_threads row with kind='assistant'; NULL until first use, and
-- again if that thread is deleted). Rows go with their account. New table
-- only: additive, idempotent, nothing copied.
-- Apply as root, fuse_dev first, then fuse_live as its own reviewed step
-- (before promoting the code that reads it):
--   mysql fuse_dev  < scripts/sql/2026-11-29-assistant.sql
--   mysql fuse_live < scripts/sql/2026-11-29-assistant.sql
CREATE TABLE IF NOT EXISTS assistant_profiles (
  user_id BIGINT(20) NOT NULL,
  name VARCHAR(40) NOT NULL DEFAULT '',
  avatar VARCHAR(400) NOT NULL DEFAULT '{}',
  settings TEXT NOT NULL DEFAULT '{}',
  setup_done TINYINT(1) NOT NULL DEFAULT 0,
  thread_id BIGINT(20) DEFAULT NULL,
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  PRIMARY KEY (user_id),
  KEY assistant_profiles_thread (thread_id),
  CONSTRAINT assistant_profiles_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE SET NULL,
  CONSTRAINT assistant_profiles_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
