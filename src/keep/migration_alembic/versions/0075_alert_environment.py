"""0075 adds the optional v2 alert environment (REV-85)."""

from keep.migrate import apply_sql

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None
sql_file = "0075_alert_environment.sql"


def upgrade():
    apply_sql(sql_file)


def downgrade():
    raise RuntimeError("Keep migrations are forward-only; use a reviewed forward migration")
