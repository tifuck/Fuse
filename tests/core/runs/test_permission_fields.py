from app import chat_output, chat_schema


def test_a_live_permission_ask_keeps_what_it_asks_for_its_group_and_who_may_answer():
    # permissions._ask_card sends these; the tab's card copy and Allow all read them.
    out = chat_output.Output({})
    out.apply({"fuse": {"event": "permission", "kind": "tool_permission", "id": "pa_1", "status": "pending",
                        "perm_kind": "env", "group": "run-1", "user_only": True, "tool": "run_terminal_command",
                        "expires_at": "2999-01-01T00:00:00Z"}})
    rec = out.message["permissions"][0]
    assert (rec["perm_kind"], rec["group"], rec["user_only"]) == ("env", "run-1", True)
    # The tab saves the card back with its transcript: a strict parse accepts it.
    assert chat_schema._parse_permissions([rec], strict=True)[0]["perm_kind"] == "env"
