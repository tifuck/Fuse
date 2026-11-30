-- Choose a model first (Settings › Chat defaults, chat Appearance ›
-- Composer): opt-in per account (users.chat_pick_model, off by default). New
-- chats and project sessions then start with no model, and Send opens the
-- model picker until one is picked. Additive.
--   mysql fuse_dev < scripts/sql/2026-11-30-pick-model.sql
ALTER TABLE users
  ADD COLUMN IF NOT EXISTS chat_pick_model BIGINT(20) NOT NULL DEFAULT 0;
