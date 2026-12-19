"""Create Fuse's tables in an empty MariaDB schema (fresh install).

Usage: python -m scripts.init_db        (DATABASE_URL from .env or the environment)

Idempotent: an initialized schema is left alone. schema_meta is created first
and holds an install_in_progress row until the version marker is written last:
a load that dies midway never looks done, and the next run finishes it. A
schema holding any other tables is refused rather than touched.
The new schema owns its pooled OAuth refresh tokens (schema_meta
oauth_token_owner); see app/sources/token_store.claim_refresh_ownership.
"""
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

from app.config import settings
from app.mysql_compat import SCHEMA_VERSION, _raw_connect

SCHEMA_SQL = Path(__file__).resolve().parent / "sql" / "schema.sql"


def statements(text):
    body = "\n".join(line for line in text.splitlines() if not line.startswith("--"))
    return [s.strip().rstrip(";") for s in body.split(";\n") if s.strip()]


IN_PROGRESS = "install_in_progress"


def install_in_progress(query) -> bool:
    """Whether schema_meta says a load started and has not finished. query(sql, args) -> rows."""
    rows = {key for key, in query("SELECT `key` FROM schema_meta WHERE `key` IN (%s, %s)", (IN_PROGRESS, SCHEMA_VERSION))}
    return IN_PROGRESS in rows and SCHEMA_VERSION not in rows


def init(url):
    """Return "created", "resumed" or "exists"; raise RuntimeError for a foreign schema."""
    conn = _raw_connect(urlsplit(url))
    try:
        with conn.cursor() as cur:
            def query(sql, args=None):
                cur.execute(sql, args)
                return cur.fetchall()

            tables = {row[0] for row in query("SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()")}
            resumed = False
            if tables:
                if "schema_meta" in tables:
                    if query("SELECT 1 FROM schema_meta WHERE `key`=%s", (SCHEMA_VERSION,)):
                        return "exists"
                    resumed = install_in_progress(query)
                if not resumed:
                    raise RuntimeError(
                        f"database already holds {len(tables)} tables but is not an initialized Fuse schema; "
                        "point DATABASE_URL at an empty database"
                    )
            sql = statements(SCHEMA_SQL.read_text(encoding="utf-8"))
            meta = next(stmt for stmt in sql if stmt.startswith("CREATE TABLE `schema_meta`"))
            if "schema_meta" not in tables:
                # DDL commits independently. Publish the table and its recovery
                # marker in the same statement so an interrupted load can resume.
                cur.execute(meta + " AS SELECT %s AS `key`, '1' AS `value`", (IN_PROGRESS,))
                conn.commit()
            for stmt in sql:
                name = stmt.split("`")[1] if stmt.startswith("CREATE TABLE") else None
                if stmt is meta or (name and name in tables):
                    continue
                cur.execute(stmt)
            created = sum(stmt.startswith("CREATE TABLE") for stmt in sql)
            cur.execute(
                "INSERT INTO schema_meta(`key`, value) VALUES (%s, %s), ('oauth_token_owner', DATABASE())",
                (SCHEMA_VERSION, json.dumps({"tables": created, "fresh": True})),
            )
            cur.execute("DELETE FROM schema_meta WHERE `key`=%s", (IN_PROGRESS,))
        conn.commit()
        return "resumed" if resumed else "created"
    finally:
        conn.close()


def main():
    url = settings.database_url.strip()
    if not url.startswith("mysql://"):
        sys.exit("DATABASE_URL must be mysql://user:password@host:port/database")
    try:
        result = init(url)
    except RuntimeError as exc:
        sys.exit(f"init_db: {exc}")
    schema = urlsplit(url).path.strip("/")
    print(f"init_db: schema {schema!r} " + {"created": "created", "resumed": "finished (an earlier load had stopped midway)"}.get(result, "already initialized"))


if __name__ == "__main__":
    main()
