"""0072 stores Keep assistant chats and proposals and the "via assistant" marker (REV-79)."""

from keep.migrate import apply_sql

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None
sql_file = "0072_keep_assistant.sql"


def upgrade():
    apply_sql(sql_file)


def downgrade():
    raise RuntimeError("Keep migrations are forward-only; use a reviewed forward migration")
