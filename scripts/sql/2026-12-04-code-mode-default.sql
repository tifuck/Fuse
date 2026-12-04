-- Default code mode (the chat's code mode menu › Make default): the mode of
-- every chat and project session that has not picked its own
-- (users.chat_code_mode: only, mixed or none). Additive.
ALTER TABLE users
  ADD COLUMN IF NOT EXISTS chat_code_mode VARCHAR(8) NOT NULL DEFAULT 'only';
