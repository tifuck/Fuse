-- Machine order (Machines page: drag a machine or Alt+Arrow): the account's
-- own order for its machines, shown the same on every device. 0 (never
-- reordered) sorts first, by alias. Additive.
ALTER TABLE user_hosts
  ADD COLUMN IF NOT EXISTS sort_order BIGINT NOT NULL DEFAULT 0;
