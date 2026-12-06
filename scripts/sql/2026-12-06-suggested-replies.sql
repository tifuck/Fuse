-- Suggested replies (Settings › Chat defaults, chat Appearance): opt-in per
-- account (users.chat_suggestions, off by default). The recap job then also
-- stores up to three suggested next messages (chat_recaps.suggestions, a JSON
-- list). Additive.
ALTER TABLE users
  ADD COLUMN IF NOT EXISTS chat_suggestions BIGINT(20) NOT NULL DEFAULT 0;
ALTER TABLE chat_recaps
  ADD COLUMN IF NOT EXISTS suggestions TEXT NOT NULL DEFAULT '';
