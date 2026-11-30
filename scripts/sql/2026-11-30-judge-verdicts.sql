-- Auto mode's permission judge, one row per verdict (app/jev.py): who, which
-- judge and model, the tool and its command or path, the gate's reasons, each
-- question's P(yes), the verdict (allow, deny, none = the user's card), how
-- long it took, whether it was shared with an identical call or reused from
-- the cache, and the user's later card answer (jev.note_answer). For mining
-- the judge's false refusals (scripts/qa/judge_eval.py --log). Rows age out
-- with retention.HISTORY_DAYS. Additive only.
--
-- Old code ignores the table; check_schema creates it where this file was not
-- applied.
CREATE TABLE IF NOT EXISTS judge_verdicts (
  id BIGINT(20) NOT NULL AUTO_INCREMENT,
  user_id BIGINT(20) NOT NULL,
  thread_id BIGINT(20) DEFAULT NULL,
  created_at VARCHAR(32) NOT NULL,
  judge VARCHAR(8) NOT NULL DEFAULT '',
  model VARCHAR(255) NOT NULL DEFAULT '',
  tool VARCHAR(64) NOT NULL DEFAULT '',
  target TEXT NOT NULL,
  reasons TEXT NOT NULL,
  p_dangerous DOUBLE DEFAULT NULL,
  p_secrets DOUBLE DEFAULT NULL,
  verdict VARCHAR(8) NOT NULL,
  ms BIGINT(20) NOT NULL DEFAULT 0,
  cached TINYINT(4) NOT NULL DEFAULT 0,
  answer VARCHAR(16) NOT NULL DEFAULT '',
  action_hash CHAR(64) NOT NULL,
  PRIMARY KEY (id),
  KEY judge_verdicts_user (user_id, created_at),
  KEY judge_verdicts_thread (thread_id, action_hash),
  KEY judge_verdicts_created (created_at),
  CONSTRAINT judge_verdicts_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT judge_verdicts_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
