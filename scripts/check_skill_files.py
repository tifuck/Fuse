"""Check a restored skills directory against the matching database before starting Fuse."""
from pathlib import Path

from app.config import settings
from app.mysql_compat import connect
from app.skill_install import _tree_hash
from app.skill_parse import NAME_RE


def verify(root: Path, rows) -> None:
    for uid, slug, digest in rows:
        if not NAME_RE.fullmatch(slug):
            raise ValueError(f"Invalid skill name for user {uid}")
        tree = root / str(int(uid)) / slug
        if (tree.parent.is_symlink() or tree.is_symlink() or not (tree / "SKILL.md").is_file()
                or any(p.is_symlink() for p in tree.rglob("*")) or _tree_hash(tree) != digest):
            raise ValueError(f"Missing or mismatched skill files: {uid}/{slug}")


def main():
    conn = connect(settings.database_url)
    try:
        rows = conn.execute("SELECT user_id, slug, content_hash FROM user_skills WHERE origin <> 'bundled'").fetchall()
        verify(Path(settings.skills_directory).expanduser().resolve(),
               ((row["user_id"], row["slug"], row["content_hash"]) for row in rows))
        print(f"Verified {len(rows)} installed skill trees.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
