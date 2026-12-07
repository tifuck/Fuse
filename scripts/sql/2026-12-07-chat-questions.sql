-- Open questions (app/chat_questions.py): the agent's closing ask_user call
-- in a chat, one row per chat, so the assistant's board lists it without
-- reading transcripts. Additive.
CREATE TABLE IF NOT EXISTS chat_questions (
  thread_id BIGINT(20) NOT NULL,
  user_id BIGINT(20) NOT NULL,
  message_id VARCHAR(128) NOT NULL DEFAULT '',
  question VARCHAR(400) NOT NULL DEFAULT '',
  options TEXT NOT NULL,
  created_at VARCHAR(32) NOT NULL,
  PRIMARY KEY (thread_id),
  KEY chat_questions_recent (user_id, created_at),
  CONSTRAINT chat_questions_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE CASCADE,
  CONSTRAINT chat_questions_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
