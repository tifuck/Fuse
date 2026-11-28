-- Web Push: when a subscribed browser last loaded a Fuse page
-- (app/push.py owns). The per-user cap evicts the devices longest unused
-- instead of the oldest subscribed. NULL (rows from before) falls back to
-- created_at. Additive, idempotent, no backfill. Not online: the table's
-- UNIQUE ... USING HASH key makes MariaDB copy it for any ADD COLUMN, as for
-- users; push_subscriptions is far below the updater's 64 MB limit.
-- Apply as root, fuse_dev first, then fuse_live as its own reviewed step:
--   mysql fuse_dev  < scripts/sql/2026-11-28-push-seen.sql
--   mysql fuse_live < scripts/sql/2026-11-28-push-seen.sql
ALTER TABLE push_subscriptions
  ADD COLUMN IF NOT EXISTS seen_at longtext DEFAULT NULL;
