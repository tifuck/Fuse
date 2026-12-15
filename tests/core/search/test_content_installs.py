"""A repository skill is installed in full or not at all."""
import httpx
import pytest

from app.skill_install import MAX_FILE, fetch_github_skill
from app.skill_parse import SkillError

from ._support import run
from .test_skill_install import REPO, ZIPBALL, github, md, zipped


def test_an_oversized_script_invalidates_its_skill_but_not_a_sibling(github):
    archive = zipped({
        "repo/skills/demo/SKILL.md": md("demo"),
        "repo/skills/demo/scripts/main.py": b"x" * (MAX_FILE + 1),
        "repo/skills/other/SKILL.md": md("other"),
    })
    github.on(ZIPBALL, lambda request: httpx.Response(200, content=archive))
    with pytest.raises(SkillError, match="skill file too large"):
        run(fetch_github_skill("o/r", "demo", user_id=1))
    assert run(fetch_github_skill("o/r", "other", user_id=1)) == {"SKILL.md": md("other")}


@pytest.mark.parametrize("status, error", [(404, "Could not find"), (200, "invalid zip")])
def test_a_missing_or_broken_archive_never_installs_only_the_markdown(github, status, error):
    github.on(ZIPBALL, httpx.Response(status, content=b"broken"))
    with pytest.raises(SkillError, match=error):
        run(fetch_github_skill("o/r", "demo", user_id=1))
    assert github.urls() == [REPO, ZIPBALL]
