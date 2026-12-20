"""0076 lets presets and dashboards delete without recovery evidence (REV-87)."""

from keep.migrate import apply_sql

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None
sql_file = "0076_configuration_delete_committed.sql"


def upgrade():
    apply_sql(sql_file)


def downgrade():
    raise RuntimeError("Keep migrations are forward-only; use a reviewed forward migration")
