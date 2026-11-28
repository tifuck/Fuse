"""An image attachment's pixel size (static/chat/composer/attachments.js) stays
with it, so the transcript lays the image out before it loads. Anything else
is refused on the way in and dropped from what is stored."""
import pytest

from app import chat_store, chats
from app.chat_schema import ATTACH_DIM_MAX, ChatValidationError, parse_attachments
from tests.core.helpers import quick_user

from ._support import image_attachment


def test_an_image_keeps_its_size_and_a_bad_size_is_refused():
    sized = {**image_attachment(1), "width": 640, "height": 480}
    kept = parse_attachments([sized], strict=True)[0]
    assert (kept["width"], kept["height"]) == (640, 480)
    assert "width" not in parse_attachments([image_attachment(1)], strict=True)[0]
    for bad in ({"width": 640}, {"width": 0, "height": 480}, {"width": True, "height": 480},
                {"width": "640", "height": 480}, {"width": ATTACH_DIM_MAX + 1, "height": 480}):
        with pytest.raises(ChatValidationError):
            parse_attachments([{**image_attachment(1), **bad}], strict=True)
        # Read leniently (a stored message): the size goes, the image stays.
        assert [set(att) & {"width", "height"} for att in parse_attachments([{**image_attachment(1), **bad}])] == [set()]
    text = {"name": "a.txt", "mime": "text/plain", "kind": "text", "data": "hi", "width": 1, "height": 1}
    with pytest.raises(ChatValidationError):
        parse_attachments([text], strict=True)
    assert "width" not in parse_attachments([text])[0]


def test_a_sent_image_keeps_its_size_in_the_thread(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", tools=[])
    sized = {**image_attachment(2), "width": 1280, "height": 720}
    chat_store.start_turn(uid, thread["id"], "what is this?", thread["revision"], None, attachments=[sized])
    stored = chats.get_thread(uid, thread["id"])["messages"][0]["attachments"][0]
    assert (stored["width"], stored["height"]) == (1280, 720)
