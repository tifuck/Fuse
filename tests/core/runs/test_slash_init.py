"""`/init` expands for the model into the prompt for the project's own
instruction file: the one Fuse loaded, else AGENTS.md."""
from app.chat_prompts import expand_slash_messages


def _expand(text, **kw):
    return expand_slash_messages([{"role": "user", "content": text}], project_session=True, bound_cwd="/srv/app", **kw)[0]["content"]


def test_init_targets_the_loaded_file_or_agents_md():
    assert "`CLAUDE.md` at `/srv/app`" in _expand("/init", agents_name="CLAUDE.md")
    assert "`AGENTS.md` at `/srv/app`" in _expand("/init")


def test_init_arguments_are_inserted_once_and_not_reexpanded():
    out = _expand("/init focus on ${name} and $ARGUMENTS")
    assert "honor these):\nfocus on ${name} and $ARGUMENTS\n\nRead" in out and "`AGENTS.md` at" in out
