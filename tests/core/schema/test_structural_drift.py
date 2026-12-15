"""Same names do not prove the database still enforces the same constraints."""
from unittest.mock import MagicMock

import pymysql
import pytest

from app.config import settings
from scripts import check_schema, upgrade_db


SCHEMA = """CREATE TABLE `item` (
  `id` bigint(20) NOT NULL,
  `parent` bigint(20) DEFAULT NULL,
  `label` varchar(32) GENERATED ALWAYS AS (coalesce(`parent`,'No Parent')) STORED INVISIBLE,
  PRIMARY KEY (`id`),
  UNIQUE KEY `scope` (`parent`,`label`(8)),
  CONSTRAINT `link` FOREIGN KEY (`parent`) REFERENCES `item` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB;"""


def metadata(sql):
    if "information_schema.tables" in sql:
        return [("item",)]
    if "information_schema.columns" in sql:
        return [("item", "id", "bigint", "NO", None, "", "NEVER", None),
                ("item", "parent", "bigint", "YES", None, "", "NEVER", None),
                ("item", "label", "varchar(32)", "YES", None, "STORED GENERATED INVISIBLE", "ALWAYS",
                 "COALESCE(parent, 'No Parent')")]
    if "information_schema.statistics" in sql:
        return [("item", "PRIMARY", 0, "id", None), ("item", "scope", 0, "parent", None),
                ("item", "scope", 0, "label", 8)]
    assert "information_schema.referential_constraints" in sql
    return [("item", "link", "parent", 1, "item", "id", "CASCADE", "NO ACTION")]


@pytest.mark.parametrize("name,change", [
    ("PRIMARY", lambda t: t["keys"].pop("PRIMARY")),
    ("PRIMARY", lambda t: t["keys"]["PRIMARY"].update(cols=[("parent", None)])),
    ("scope", lambda t: t["keys"]["scope"].update(unique=False)),
    ("scope", lambda t: t["keys"]["scope"]["cols"].reverse()),
    ("scope", lambda t: t["keys"]["scope"]["cols"].pop()),
    ("link", lambda t: t["fks"]["link"].update(parent="other")),
    ("link", lambda t: t["fks"]["link"].update(refs=["parent"])),
    ("link", lambda t: t["fks"]["link"].update(delete="RESTRICT")),
    ("link", lambda t: t["fks"]["link"].update(local=False)),
    ("label", lambda t: t["columns"]["label"].update(generated=False)),
    ("label", lambda t: t["columns"]["label"].update(type="varchar(2)")),
    ("label", lambda t: t["columns"]["label"].update(extra="STORED GENERATED")),
    ("label", lambda t: t["columns"]["label"].update(extra="VIRTUAL GENERATED INVISIBLE")),
    ("label", lambda t: t["columns"]["label"].update(expression="coalesce(parent, 'no parent')")),
])
def test_wrong_structure_refused_without_rebuilding(tmp_path, monkeypatch, capsys, name, change):
    spec = tmp_path / "schema.sql"
    spec.write_text(SCHEMA)
    live = check_schema.live_schema(metadata)
    monkeypatch.setattr(check_schema, "live_schema", lambda query: live)
    monkeypatch.setattr(settings, "database_url", "mysql://db.invalid/example")
    assert check_schema.main([str(spec)]) == 0
    change(live["item"])
    assert check_schema.main([str(spec)]) == 1
    assert "item." + name in capsys.readouterr().err

    db = MagicMock()
    db.query.side_effect = [[("11.4-MariaDB",)], [], [("schema_meta",)], [], [(1,)], []]
    monkeypatch.setattr(upgrade_db, "Database", lambda *args, **kw: db)
    monkeypatch.setattr(upgrade_db, "live_schema", lambda query: live)
    with pytest.raises(upgrade_db.Refused, match="item." + name):
        upgrade_db.run(settings.database_url, expected_text=SCHEMA, steps=[])
    db.ddl.assert_not_called()
    db.execute.assert_not_called()


def test_upgrade_bounds_metadata_and_control_queries(monkeypatch):
    work, control = MagicMock(), MagicMock()
    connect = MagicMock(side_effect=[work, control])
    monkeypatch.setattr(pymysql, "connect", connect)
    db = upgrade_db.Database("mysql://db.invalid/example", lock_tries=1, max_seconds=7,
                             blocking_max_mb=64, allow_blocking=False)
    try:
        data, admin = (call.kwargs for call in connect.call_args_list)
        assert 7 <= data["read_timeout"] < 60
        assert upgrade_db.LOCK_WAIT < admin["read_timeout"] <= 15
        assert "max_statement_time=7" in data["init_command"]
        ctrl = control.cursor.return_value.__enter__.return_value
        ctrl.fetchall.side_effect = [((0,),), ((1,),), ()]
        assert db.acquire_lock(9)
        assert [call.args[1] for call in ctrl.execute.call_args_list] == [(5,), (4,)]
        work.thread_id.return_value = 17
        cursor = work.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            db.query("SELECT table_name FROM information_schema.tables")
        ctrl.execute.assert_called_with("KILL QUERY 17", None)
        assert db._current is None
    finally:
        db.close()
