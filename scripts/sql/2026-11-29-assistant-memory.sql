-- Personal assistant memory (app/assistant_memory.py, docs/assistant.md › Memory):
-- assistant_messages archives the settled user and assistant messages of each
-- user's assistant thread word for word, for recall_conversation (FULLTEXT on
-- text, in a case-insensitive collation); assistant_memory holds the thread's
-- dated observation log and the last display row it covers. Rows go with their
-- thread and account. New tables only: additive, idempotent, nothing copied.
-- Apply as root, fuse_dev first, then fuse_live as its own reviewed step
-- (before promoting the code that reads it):
--   mysql fuse_dev  < scripts/sql/2026-11-29-assistant-memory.sql
--   mysql fuse_live < scripts/sql/2026-11-29-assistant-memory.sql
CREATE TABLE IF NOT EXISTS assistant_memory (
  thread_id BIGINT(20) NOT NULL,
  user_id BIGINT(20) NOT NULL,
  log MEDIUMTEXT NOT NULL,
  through_id VARCHAR(200) NOT NULL DEFAULT '',
  through_seq BIGINT(20) NOT NULL DEFAULT 0,
  version INT(11) NOT NULL DEFAULT 0,
  updated_at VARCHAR(32) NOT NULL,
  PRIMARY KEY (thread_id),
  KEY assistant_memory_user (user_id),
  CONSTRAINT assistant_memory_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE CASCADE,
  CONSTRAINT assistant_memory_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS assistant_messages (
  user_id BIGINT(20) NOT NULL,
  thread_id BIGINT(20) NOT NULL,
  message_id VARCHAR(200) NOT NULL,
  seq BIGINT(20) NOT NULL,
  role VARCHAR(16) NOT NULL,
  created_at VARCHAR(32) NOT NULL,
  `text` MEDIUMTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL,
  PRIMARY KEY (thread_id, seq),
  UNIQUE KEY assistant_messages_message (thread_id, message_id),
  KEY assistant_messages_user (user_id, created_at),
  FULLTEXT KEY assistant_messages_text (`text`),
  CONSTRAINT assistant_messages_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE CASCADE,
  CONSTRAINT assistant_messages_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
