"""Persist provider sync jobs and retire jobs from the previous web worker."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("providers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime()),
        sa.Column("imported", sa.Integer()),
        sa.Column("conflicts", sa.Integer()),
        sa.Column("error", sa.Text()),
    )
    op.create_index("ix_provider_sync_runs_provider_id", "provider_sync_runs", ["provider_id"])
    op.execute(
        "UPDATE server_checks SET status = 'failed', finished_at = timezone('UTC', now()), "
        "error = 'Interrupted by the upgrade to background tasks. Start a new check.' "
        "WHERE status IN ('queued', 'running', 'submitting')"
    )


def downgrade() -> None:
    op.drop_table("provider_sync_runs")
