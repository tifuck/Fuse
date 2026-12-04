-- Permission asks only the user may answer (app/permissions.py user_only): a
-- denylist hit or a command carrying a protected value. Kept in memory until
-- now; stored so "Allow all waiting from this agent" (answered by whichever
-- process serves the decision) never sweeps one up. Additive.
ALTER TABLE chat_permission_asks
  ADD COLUMN IF NOT EXISTS user_only BIGINT NOT NULL DEFAULT 0, LOCK=NONE;
