-- Permission asks only the user may answer (app/permissions.py user_only): a
-- denylist hit or a command carrying a protected value. Kept in memory until
-- now; stored so "Allow all waiting from this agent" (answered by whichever
-- process serves the decision) never sweeps one up. Additive.
-- Apply as root, fuse_dev first, then production with its update:
--   mysql fuse_dev  < scripts/sql/2026-11-30-permission-ask-user-only.sql
ALTER TABLE chat_permission_asks
  ADD COLUMN IF NOT EXISTS user_only INTEGER NOT NULL DEFAULT 0, LOCK=NONE;
