-- Inline artifacts (app/artifacts.py): display says where the chat shows an
-- artifact: 'panel' (a card that opens the side pane, as before) or 'inline'
-- (drawn in full inside the reply). Existing artifacts stay panels. Additive.
ALTER TABLE artifacts
  ADD COLUMN IF NOT EXISTS display VARCHAR(16) NOT NULL DEFAULT 'panel';
