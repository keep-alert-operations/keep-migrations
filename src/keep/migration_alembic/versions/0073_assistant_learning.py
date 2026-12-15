"""0073 stores what the assistant knows about a user, its problems and the review state (REV-82)."""

from keep.migrate import apply_sql

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None
sql_file = "0073_assistant_learning.sql"


def upgrade():
    apply_sql(sql_file)


def downgrade():
    raise RuntimeError("Keep migrations are forward-only; use a reviewed forward migration")
