"""Store Fast scan priorities and per-workspace scan pacing."""
import sqlalchemy as sa
from alembic import op

revision: str = "20261219_0054"
down_revision: str = "20261112_0053"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fast_dumping_states", sa.Column("scan_priority", sa.String(1)))
    op.add_column("fast_dumping_states", sa.Column("priority_scan_interval_seconds", sa.Integer()))
    op.add_column("workspaces", sa.Column("fast_scan_priority_refreshed_at", sa.DateTime(timezone=True)))
    op.add_column("workspaces", sa.Column("fast_next_scan_claim_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("workspaces", "fast_next_scan_claim_at")
    op.drop_column("workspaces", "fast_scan_priority_refreshed_at")
    op.drop_column("fast_dumping_states", "priority_scan_interval_seconds")
    op.drop_column("fast_dumping_states", "scan_priority")
