from unittest.mock import patch

from aiops import db_bootstrap
from aiops.core import store


def test_database_bootstrap_orders_schema_and_migration_without_live_database():
    executed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql):
            executed.append(sql)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return Cursor()

    with patch.object(store, "init") as init, \
         patch.object(store, "_connect", side_effect=Connection):
        db_bootstrap.initialize()

    init.assert_called_once_with()
    assert executed == [
        db_bootstrap.EXPERIMENT_SCHEMA.read_text(encoding="utf-8"),
        db_bootstrap.INFERENCE_MIGRATION.read_text(encoding="utf-8"),
    ]


def test_unique_migration_is_repeatable_and_preserves_existing_rows():
    migration = db_bootstrap.INFERENCE_MIGRATION.read_text(encoding="utf-8")
    assert "DO $migration$" in migration
    assert "pg_get_constraintdef" in migration
    assert "HAVING COUNT(*) > 1" in migration
    assert migration.index("IF EXISTS (\n        SELECT 1 FROM pg_constraint") < migration.index("ALTER TABLE inference ADD CONSTRAINT")
    assert migration.index("HAVING COUNT(*) > 1") < migration.index("ALTER TABLE inference ADD CONSTRAINT")
    assert "existing_valid IS DISTINCT FROM TRUE" in migration
    assert "UNIQUE (ts, module, service, kind)" in migration
    assert "DROP TABLE" not in migration.upper()
    assert "TRUNCATE" not in migration.upper()
    assert "DELETE FROM" not in migration.upper()
    assert "UPDATE inference" not in migration.lower()
