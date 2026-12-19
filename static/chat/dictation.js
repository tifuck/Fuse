import { S, currentDraftKey, draftKey } from './state.js';
import { mountDictation } from './dictation-session.js';
export { HOTKEY_LABEL } from './dictation-session.js';

export function createDictation({ picker }) {
  const button = S.root.querySelector("[data-chat-mic]");
  // The theme's composer holds the overlay's markup: <template data-dictation>.
  // The strip sits in the dock's flow, so the dock (and the transcript's room
  // above it) grows while it shows: before [data-dictation-slot], else the box.
  const markup = S.form && S.form.querySelector("template[data-dictation]");
  if (!button || !S.chatBox || !markup) return null;
  const anchor = S.form.querySelector("[data-dictation-slot]") || S.chatBox;
  return mountDictation({
    button, input: S.input, form: S.form, box: S.chatBox, anchor, markup,
    draft: { draftKey, currentDraftKey, drafts: S.drafts },
    notify: message => picker.setHint(message, true),
    hint(message) {
      if (message) picker.holdHint("dictation", message, true, null);
      else picker.releaseHint("dictation");
    },
  });
}
