-- Frozen display legs of a subagent: the view its transcript can no longer
-- rebuild (pre-compaction work, earlier resume and follow-up legs). Additive
-- only. No ALGORITHM/LOCK clause: the production updater appends LOCK=NONE,
-- and adding a nullable column at the end is online.

ALTER TABLE chat_runs
  ADD COLUMN IF NOT EXISTS display_legs LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin DEFAULT NULL;
