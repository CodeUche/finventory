"""
Database-level "add only" rule for ledger-style tables (security finding F5).

The Python models already refuse to change or delete these rows, but anyone with database
access (a script, a console, a bug that uses .update() or raw SQL) could still rewrite the
trail. This trigger refuses it in the database itself, the same idea as the posted-journal
trigger in accounting/migrations/0005.

Rules for a protected table:
  * DELETE is always refused.
  * UPDATE is refused, with ONE exception: a foreign-key column being cleared to NULL while every
    other column stays exactly as it was. That is what Django does when the thing a row points to
    (a user, an invoice, a till shift) is deleted with on_delete=SET_NULL; refusing it would make
    those deletions fail.

On anything other than PostgreSQL (the SQLite used by the quick tests) every operation is a no-op.
"""
from django.db import migrations

FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION audity_append_only() RETURNS trigger AS $$
DECLARE
    fk_cols text[] := TG_ARGV;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Rows in % are add-only and cannot be deleted.', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF (to_jsonb(NEW) - fk_cols) = (to_jsonb(OLD) - fk_cols)
       AND NOT EXISTS (
            SELECT 1 FROM unnest(fk_cols) AS k
            WHERE to_jsonb(NEW) -> k <> 'null'::jsonb
              AND (to_jsonb(NEW) -> k) IS DISTINCT FROM (to_jsonb(OLD) -> k)
       ) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'Rows in % are add-only and cannot be changed.', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql;
"""


class RunSQLIfPostgres(migrations.RunSQL):
    """RunSQL that silently skips execution on non-PostgreSQL databases."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)


def add_only_trigger(table, fk_columns):
    """The migration operation that makes `table` add-only (fk_columns may be set to NULL)."""
    args = ", ".join("'%s'" % c for c in fk_columns)
    name = f"{table}_add_only"
    return RunSQLIfPostgres(
        sql=FUNCTION_SQL + f"""
        DROP TRIGGER IF EXISTS {name} ON {table};
        CREATE TRIGGER {name} BEFORE UPDATE OR DELETE ON {table}
        FOR EACH ROW EXECUTE FUNCTION audity_append_only({args});
        """,
        reverse_sql=f"DROP TRIGGER IF EXISTS {name} ON {table};",
    )
