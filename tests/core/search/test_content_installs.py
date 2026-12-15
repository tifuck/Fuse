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


TREE = REPO + "/git/trees/main?recursive=1"
FOLDER = REPO + "/contents/skills/demo"
RAW = "https://raw.githubusercontent.com/o/r/main/skills/demo/"
ENTRY = {"name": "SKILL.md", "type": "file", "path": "skills/demo/SKILL.md", "size": len(md("demo"))}
SCRIPT = {"name": "run.py", "type": "file", "path": "skills/demo/run.py", "size": 7}
LISTING = [REPO, ZIPBALL, TREE, FOLDER + "/SKILL.md?ref=main", FOLDER + "?ref=main"]


def fallback(github, listing):
    github.on(ZIPBALL, httpx.Response(404))
    github.on(TREE, httpx.Response(200, json={"truncated": True}))
    github.on(FOLDER + "/SKILL.md?ref=main", httpx.Response(200, json=ENTRY))
    github.on(FOLDER + "?ref=main", listing)
    github.on(RAW + "SKILL.md", httpx.Response(200, content=md("demo")))


@pytest.mark.parametrize("status, error", [(404, "incomplete GitHub listing"), (200, "invalid zip")])
def test_a_missing_or_broken_archive_never_installs_only_the_markdown(github, status, error):
    fallback(github, httpx.Response(404))
    github.on(ZIPBALL, httpx.Response(status, content=b"broken"))
    with pytest.raises(SkillError, match=error):
        run(fetch_github_skill("o/r", "demo", user_id=1))
    assert github.urls() == (LISTING if status == 404 else [REPO, ZIPBALL])


@pytest.mark.parametrize("items, error", [
    ([ENTRY, dict(SCRIPT, size=MAX_FILE + 1)], "skill file too large"),
    ([ENTRY, dict(SCRIPT, path="skills/other/run.py")], "invalid GitHub skill path"),
    ([ENTRY, dict(SCRIPT, type="symlink")], "invalid GitHub skill file"),
    ([ENTRY] * 1000, "incomplete GitHub listing"),
])
def test_an_unsafe_or_truncated_listing_stops_before_downloading_files(github, items, error):
    fallback(github, httpx.Response(200, json=items))
    with pytest.raises(SkillError, match=error):
        run(fetch_github_skill("o/r", "demo", user_id=1))
    assert github.urls() == LISTING


@pytest.mark.parametrize("status", [200, 404])
def test_a_missing_or_short_supporting_file_invalidates_the_whole_skill(github, status):
    fallback(github, httpx.Response(200, json=[ENTRY, dict(SCRIPT, download_url="https://evil.example/run.py")]))
    github.on(RAW + "run.py", httpx.Response(status, content=b"short"))
    with pytest.raises(SkillError, match="incomplete GitHub skill file"):
        run(fetch_github_skill("o/r", "demo", user_id=1))
    assert github.urls() == LISTING + [RAW + "SKILL.md", RAW + "run.py"]
