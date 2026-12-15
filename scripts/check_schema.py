"""Read-only check for tables, columns, indexes and foreign keys the code needs.

Usage: python -m scripts.check_schema [schema.sql]
DATABASE_URL comes from .env or the environment. Extra schema objects are fine.
Use python -m scripts.upgrade_db to make changes.
"""
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

SCHEMA_SQL = Path(__file__).resolve().parent / "sql" / "schema.sql"

_TABLE = re.compile(r"^CREATE TABLE `([^`]+)` \($")
_KEY_COLS = re.compile(r"`([^`]+)`(?:\((\d+)\))?")
_COLUMN = re.compile(r"^\s+`([^`]+)` ")
_KEY = re.compile(r"^\s+((?:(?:UNIQUE |FULLTEXT |SPATIAL )?KEY `([^`]+)`|PRIMARY KEY) .*?),?$")
_CONSTRAINT = re.compile(r"^\s+(CONSTRAINT `([^`]+)` FOREIGN KEY .*?),?$")
_GENERATED = re.compile(r" GENERATED ALWAYS AS \((.*)\) (VIRTUAL|STORED|PERSISTENT)\b")
_FK = re.compile(r" FOREIGN KEY \((.+?)\) REFERENCES `([^`]+)` \((.+?)\)")
_TOKEN = re.compile(r"'(?:''|\\.|[^'])*'|`[^`]*`|\w+|\S")
_MIGRATION_ONLY = re.compile(r" GENERATED ALWAYS AS | INVISIBLE\b")


def expected_schema(text):
    """{table: {"create": sql, "columns": {name: definition}, "keys": {name: definition},
    "constraints": {name: definition}}} (constraints are foreign keys) from a dump_schema.sh
    file, in file order."""
    tables, current, lines = {}, None, []
    for line in text.splitlines():
        match = _TABLE.match(line)
        if match:
            current = tables.setdefault(match.group(1), {"create": "", "columns": {}, "keys": {},
                                                          "constraints": {}})
            lines = [line]
        elif current is not None:
            lines.append(line)
            if line.startswith(")"):
                current["create"] = "\n".join(lines).rstrip(";")
                current = None
            elif match := _COLUMN.match(line):
                current["columns"][match.group(1)] = line.strip().rstrip(",")
            elif match := _KEY.match(line):
                current["keys"][match.group(2) or "PRIMARY"] = match.group(1)
            elif match := _CONSTRAINT.match(line):
                current["constraints"][match.group(2)] = match.group(1)
    return tables


def expected_columns(text):
    """{table: [column, ...]} from a dump_schema.sh file, in file order."""
    return {table: list(spec["columns"]) for table, spec in expected_schema(text).items()}


def missing(expected, actual):
    """Expected tables absent from actual, then table.column for present tables."""
    gone = [table for table in expected if table not in actual]
    gone += [f"{table}.{column}" for table, columns in expected.items()
             if table in actual for column in columns if column not in actual[table]]
    return gone


def missing_keys(expected, actual_columns, actual_keys, actual_constraints):
    """table.key (index) and table.constraint (foreign key) names schema.sql has that a
    present table lacks."""
    return [f"{table}.{name}" for table, spec in expected.items() if table in actual_columns
            for kind, actual in (("keys", actual_keys), ("constraints", actual_constraints))
            for name in spec[kind] if name not in actual.get(table, set())]


def pending_migrations(expected, actual_columns, actual_generated):
    """table.column of a present table that only a migration may create or convert:
    a missing generated or INVISIBLE column, or one schema.sql generates that is plain."""
    return [f"{table}.{column}" for table, spec in expected.items() if table in actual_columns
            for column, definition in spec["columns"].items()
            if (_MIGRATION_ONLY.search(definition) and column not in actual_columns[table])
            or (_GENERATED.search(definition) and column in actual_columns[table]
                and column not in actual_generated.get(table, set()))]


def additions(expected, actual_columns, actual_keys, actual_constraints):
    """The statements that add every missing table, column, index and foreign key,
    except the columns pending_migrations names."""
    sql = []
    for table, spec in expected.items():
        if table not in actual_columns:
            sql.append(spec["create"])
            continue
        parts = [f"ADD COLUMN {definition}" for column, definition in spec["columns"].items()
                 if column not in actual_columns[table] and not _MIGRATION_ONLY.search(definition)]
        parts += [f"ADD {definition}" for key, definition in spec["keys"].items()
                  if key not in actual_keys.get(table, set())]
        # Foreign keys last, after the columns and indexes they use.
        parts += [f"ADD {definition}" for name, definition in spec["constraints"].items()
                  if name not in actual_constraints.get(table, set())]
        if parts:
            sql.append(f"ALTER TABLE `{table}` " + ", ".join(parts))
    return sql


def _connect(url):
    from app.mysql_compat import _raw_connect

    return _raw_connect(urlsplit(url))


def _query(url, sql):
    conn = _connect(url)
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()
    finally:
        conn.close()


def live_columns(url):
    actual = {}
    for table, column in _query(url, "SELECT table_name, column_name FROM information_schema.columns "
                                     "WHERE table_schema=DATABASE()"):
        actual.setdefault(table, set()).add(column)
    return actual


def key_spec(definition: str) -> dict:
    """{"unique", "cols": [(column, prefix or None)]} of a schema.sql KEY line."""
    # After the name only the column list has backticks (then USING HASH or nothing).
    body = definition[definition.index("("):]
    return {"unique": definition.startswith(("UNIQUE ", "PRIMARY ")),
            "cols": [(name, int(n) if n else None) for name, n in _KEY_COLS.findall(body)]}


def _rule(action):
    # MariaDB treats an omitted action, NO ACTION and RESTRICT identically.
    return "RESTRICT" if action in (None, "NO ACTION") else action


def fk_spec(definition):
    columns, parent, refs = _FK.search(definition).groups()
    actions = dict(re.findall(r"ON (UPDATE|DELETE) (NO ACTION|RESTRICT|CASCADE|SET NULL|SET DEFAULT)", definition))
    return {"parent": parent, "local": True, "columns": re.findall(r"`([^`]+)`", columns),
            "refs": re.findall(r"`([^`]+)`", refs), "delete": _rule(actions.get("DELETE")),
            "update": _rule(actions.get("UPDATE"))}


def live_schema(query) -> dict:
    """Read the same structural metadata for the checker and the boot upgrade."""
    out: dict = {}
    for table, in query("SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema=DATABASE() AND table_type='BASE TABLE'"):
        out[table] = {"columns": {}, "keys": {}, "fks": {}}
    for table, name, ctype, nullable, default, extra, generated, expression in query(
            "SELECT table_name, column_name, column_type, is_nullable, column_default, extra, is_generated, "
            "generation_expression "
            "FROM information_schema.columns WHERE table_schema=DATABASE() ORDER BY table_name, ordinal_position"):
        if table in out:
            out[table]["columns"][name] = {"type": ctype.lower(), "null": nullable == "YES", "default": default,
                                           "extra": (extra or "").upper(), "generated": generated == "ALWAYS",
                                           "expression": expression}
    for table, name, non_unique, column, sub_part in query(
            "SELECT table_name, index_name, non_unique, column_name, sub_part FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() ORDER BY table_name, index_name, seq_in_index"):
        if table in out:
            spec = out[table]["keys"].setdefault(name, {"unique": not int(non_unique), "cols": []})
            spec["cols"].append((column, int(sub_part) if sub_part is not None else None))
    for table, name, column, local, parent, ref, delete, update in query(
            "SELECT k.table_name, k.constraint_name, k.column_name, k.referenced_table_schema=DATABASE(), "
            "k.referenced_table_name, k.referenced_column_name, r.delete_rule, r.update_rule "
            "FROM information_schema.key_column_usage k JOIN information_schema.referential_constraints r "
            "USING (constraint_schema, table_name, constraint_name) "
            "WHERE k.table_schema=DATABASE() AND r.constraint_schema=DATABASE() "
            "ORDER BY k.table_name, k.constraint_name, k.ordinal_position"):
        if table in out:
            fk = out[table]["fks"].setdefault(name, {"parent": parent, "local": bool(local), "columns": [],
                                                    "refs": [], "delete": _rule(delete), "update": _rule(update)})
            fk["columns"].append(column)
            fk["refs"].append(ref)
    return out


def drifted_keys(expected: dict, live: dict) -> list[tuple[str, str, dict, dict]]:
    """(table, key, wanted, actual) for indexes schema.sql defines differently than the database."""
    out = []
    for table, spec in expected.items():
        for name, definition in spec["keys"].items():
            have = live.get(table, {}).get("keys", {}).get(name)
            want = key_spec(definition)
            if have and (have["unique"] != want["unique"] or have["cols"] != want["cols"]):
                out.append((table, name, want, have))
    return out


def type_changed(definition, info):
    # Integer display widths differ between MariaDB versions.
    def norm(t):
        return re.sub(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", t.split(" ")[0].lower())
    return norm(info["type"]) != norm(definition.split("`", 2)[2].strip())


def _expression(sql):
    # Ignore formatting, not the case or whitespace of string literals (JSON paths, statuses).
    return [t if t.startswith("'") else t.strip("`").lower() for t in _TOKEN.findall(sql or "")]


def structural_drift(expected, live):
    """Existing objects that cannot safely be repaired by adding or rebuilding plain indexes."""
    changed = [f"{table}.{name}" for table, name, want, have in drifted_keys(expected, live)
               if want["unique"] or have["unique"]]
    for table, spec in expected.items():
        if table not in live:
            continue
        actual = live[table]
        if "PRIMARY" in spec["keys"] and "PRIMARY" not in actual["keys"]:
            changed.append(f"{table}.PRIMARY")
        for name, definition in spec["constraints"].items():
            if name in actual["fks"] and actual["fks"][name] != fk_spec(definition):
                changed.append(f"{table}.{name}")
        for name, definition in spec["columns"].items():
            info = actual["columns"].get(name)
            if not info:
                continue
            generated = _GENERATED.search(definition)
            if (bool(generated) != info["generated"]
                    or (" INVISIBLE" in definition) != ("INVISIBLE" in info["extra"])
                    or generated and type_changed(definition, info)
                    or generated and (generated[2] == "VIRTUAL") != ("VIRTUAL" in info["extra"])
                    or generated and _expression(generated[1]) != _expression(info["expression"])):
                changed.append(f"{table}.{name}")
    return changed


def missing_after(expected: dict, live: dict) -> list[str]:
    gone = [t for t in expected if t not in live]
    for table, spec in expected.items():
        if table in live:
            gone += [f"{table}.{c}" for c in spec["columns"] if c not in live[table]["columns"]]
            gone += [f"{table}.{k}" for k in spec["keys"] if k not in live[table]["keys"]]
            gone += [f"{table}.{f}" for f in spec["constraints"] if f not in live[table]["fks"]]
    return gone


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "--apply" in args:
        print("check_schema: --apply is disabled; use python -m scripts.upgrade_db", file=sys.stderr)
        return 1

    from app.config import settings

    path = Path(args[0]) if args else SCHEMA_SQL
    url = settings.database_url.strip()
    if not url.startswith("mysql://"):
        sys.exit("check_schema: DATABASE_URL must be mysql://user:password@host:port/database")
    expected = expected_schema(path.read_text(encoding="utf-8"))
    if not expected:
        sys.exit(f"check_schema: no CREATE TABLE in {path}")
    schema = urlsplit(url).path.strip("/")
    live = live_schema(lambda sql: _query(url, sql))
    columns = {t: spec["columns"] for t, spec in live.items()}
    generated = {t: {c for c, info in cols.items() if info["generated"]} for t, cols in columns.items()}
    pending = pending_migrations(expected, columns, generated)
    if pending:
        print(f"check_schema: {schema!r} needs a migration before the code can run (nothing was added):",
              file=sys.stderr)
        for name in pending:
            print(f"  {name}", file=sys.stderr)
        print("Use python -m scripts.upgrade_db, then rerun.", file=sys.stderr)
        return 1
    gone = missing_after(expected, live)
    if gone:
        print(f"check_schema: {schema!r} is missing {len(gone)} of what the code expects:", file=sys.stderr)
        for name in gone:
            print(f"  {name}", file=sys.stderr)
        print("Use python -m scripts.upgrade_db, then rerun.", file=sys.stderr)
        return 1
    changed = structural_drift(expected, live)
    if changed:
        print(f"check_schema: {schema!r} differs from schema.sql: " + ", ".join(changed), file=sys.stderr)
        return 1
    print(f"check_schema: {schema!r} has all {len(expected)} tables, their columns, indexes and foreign keys")
    return 0


if __name__ == "__main__":
    sys.exit(main())
