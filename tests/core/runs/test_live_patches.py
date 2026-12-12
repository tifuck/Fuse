"""Live message patches: a changed text goes out as the suffix from its first
changed character, at an offset in browser (UTF-16) units."""
from app.chat_runs import _segments_patch


def _apply(old, change):
    kept = old.encode("utf-16-le")[: change["from"] * 2].decode("utf-16-le")
    return kept + change["text"]


def test_segment_patches_send_each_text_from_its_first_change_in_utf16_units():
    old = [{"type": "reasoning", "text": "plan 🙂 step one", "ms": 100},
           {"type": "content", "text": "answer 🙂 draft"},
           {"type": "reasoning", "text": "more 🙂"}]
    new = [{"type": "reasoning", "text": "plan 🙂 step one", "ms": 250},
           {"type": "content", "text": "answer 🙂 final, longer"},
           {"type": "reasoning", "text": "more 🙂 and more"},
           {"type": "content", "text": "tail"}]

    patch = _segments_patch(old, new)

    timed, rewritten, grown = patch["texts"]
    assert timed == {"index": 0, "from": 16, "text": "", "ms": 250}, "a timer tick alone sends no text"
    assert rewritten == {"index": 1, "from": 10, "text": "final, longer"}
    assert grown == {"index": 2, "from": 7, "text": " and more"}
    for change in (rewritten, grown):
        assert _apply(old[change["index"]]["text"], change) == new[change["index"]]["text"]
    assert patch["base"] == 3 and patch["append"] == new[3:]
