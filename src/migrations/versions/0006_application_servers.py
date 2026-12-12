"""Add URLs and availability to server applications."""

from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "application_servers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "server_id",
            sa.Integer(),
            sa.ForeignKey("servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "application_id",
            sa.Integer(),
            sa.ForeignKey("applications.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("url", sa.String(2048)),
        sa.Column("available", sa.Boolean()),
        sa.Column("checked_at", sa.DateTime()),
        sa.UniqueConstraint("server_id", "application_id"),
    )
    op.execute(
        "INSERT INTO application_servers (server_id, application_id) SELECT server_id, application_id FROM server_applications"
    )
    op.drop_table("server_applications")


def downgrade() -> None:
    op.create_table(
        "server_applications",
        sa.Column(
            "server_id",
            sa.Integer(),
            sa.ForeignKey("servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "application_id",
            sa.Integer(),
            sa.ForeignKey("applications.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
    )
    op.execute(
        "INSERT INTO server_applications (server_id, application_id) SELECT server_id, application_id FROM application_servers"
    )
    op.drop_table("application_servers")
