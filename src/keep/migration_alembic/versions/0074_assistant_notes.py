"""0074 lets the assistant keep notes that the user asked it to remember (REV-83)."""

from keep.migrate import apply_sql

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None
sql_file = "0074_assistant_notes.sql"


def upgrade():
    apply_sql(sql_file)


def downgrade():
    raise RuntimeError("Keep migrations are forward-only; use a reviewed forward migration")
