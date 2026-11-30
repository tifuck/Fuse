-- The top-level names a chat's run_code REPL holds (app/code_mode.py), as
-- {name: what it holds}, so a REPL that ended with the server is announced
-- with what it held. One row per chat (its main agent's REPL), replaced as
-- the names change and removed when the chat's next REPL starts. No values.
-- Additive only.
--
-- Old code ignores the table; check_schema creates it where this file was not
-- applied.
CREATE TABLE IF NOT EXISTS code_repl_names (
  thread_id BIGINT(20) NOT NULL,
  user_id BIGINT(20) NOT NULL,
  names TEXT NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  PRIMARY KEY (thread_id),
  CONSTRAINT code_repl_names_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
