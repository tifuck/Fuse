-- Tasks v2: watch tasks, stop rules, in-chat task drafts. Additive only.
-- No LOCK=NONE: chat_schedules has a UNIQUE ... USING HASH key, which makes
-- MariaDB refuse it; the table is small, so the alter is near-instant.

ALTER TABLE chat_schedules
  ADD COLUMN IF NOT EXISTS ends_at varchar(32) DEFAULT NULL,
  ADD COLUMN IF NOT EXISTS max_fires bigint(20) DEFAULT NULL,
  ADD COLUMN IF NOT EXISTS fire_count bigint(20) NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS task_watches (
  schedule_id bigint(20) NOT NULL,
  user_id bigint(20) NOT NULL,
  host_id bigint(20) DEFAULT NULL,
  command longtext NOT NULL,
  cwd longtext NOT NULL DEFAULT '',
  every_seconds bigint(20) NOT NULL DEFAULT 300,
  rule varchar(16) NOT NULL,
  pattern longtext NOT NULL DEFAULT '',
  cooldown_seconds bigint(20) NOT NULL DEFAULT 900,
  next_check_at varchar(32) DEFAULT NULL,
  checking_at varchar(32) DEFAULT NULL,
  last_check_at varchar(32) DEFAULT NULL,
  last_exit bigint(20) DEFAULT NULL,
  last_hash varchar(64) NOT NULL DEFAULT '',
  last_output longtext NOT NULL DEFAULT '',
  last_error longtext NOT NULL DEFAULT '',
  fail_streak bigint(20) NOT NULL DEFAULT 0,
  last_fired_at varchar(32) DEFAULT NULL,
  PRIMARY KEY (schedule_id),
  KEY task_watches_due (next_check_at),
  KEY task_watches_user (user_id),
  KEY task_watches_host (host_id),
  CONSTRAINT task_watches_schedule FOREIGN KEY (schedule_id) REFERENCES chat_schedules (id) ON DELETE CASCADE,
  CONSTRAINT task_watches_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT task_watches_host FOREIGN KEY (host_id) REFERENCES user_hosts (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS task_proposals (
  id varchar(191) NOT NULL,
  user_id bigint(20) NOT NULL,
  thread_id bigint(20) NOT NULL,
  run_id longtext DEFAULT NULL,
  message_id longtext DEFAULT NULL,
  spec longtext NOT NULL,
  card longtext NOT NULL,
  status varchar(16) NOT NULL DEFAULT 'pending',
  schedule_id varchar(64) NOT NULL DEFAULT '',
  error longtext NOT NULL DEFAULT '',
  created_at varchar(32) NOT NULL,
  resolved_at varchar(32) DEFAULT NULL,
  PRIMARY KEY (id),
  KEY task_proposals_user (user_id, status, created_at),
  KEY task_proposals_thread (thread_id),
  CONSTRAINT task_proposals_thread FOREIGN KEY (thread_id) REFERENCES chat_threads (id) ON DELETE CASCADE,
  CONSTRAINT task_proposals_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
