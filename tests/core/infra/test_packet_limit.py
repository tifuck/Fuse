import pytest

from app import chat_tx, db, mysql_compat
from app.chat_schema import ChatValidationError
from tests.core.helpers import quick_user


def test_rendered_packet_refusal_rolls_back_the_whole_turn(fresh_db, monkeypatch):
    uid = quick_user()
    text = chat_tx.dumps("\U00010000" * 6000)
    # Both the original UTF-8 and the JSON fit, but not the encoded statement.
    assert len(text) < 100_000
    monkeypatch.setattr(mysql_compat.Conn, "packet_limit", lambda self: 100_000)
    with pytest.raises(ChatValidationError, match="packet limit") as caught:
        with chat_tx.transaction() as conn:
            conn.execute("UPDATE users SET chat_profile='before' WHERE id=?", (uid,))
            conn.execute("UPDATE users SET chat_profile=? WHERE id=?", (text, uid))
    assert caught.value.status_code == 413
    assert db.fetchone("SELECT chat_profile FROM users WHERE id=?", (uid,))[0] == ""


def test_large_utf8_write_round_trips_literals_and_percent_signs(fresh_db):
    uid = quick_user()
    text = "é\\'%s" * 15000
    with db.tx() as conn:
        assert conn.packet_limit() > 0
        conn.execute("UPDATE users SET chat_profile=? WHERE id=?", (text, uid))
    assert db.fetchone("SELECT chat_profile FROM users WHERE id=?", (uid,))[0] == text
