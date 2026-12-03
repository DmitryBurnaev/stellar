"""Add provider integration settings and imported server snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("servers", "ip_address", existing_type=sa.String(45), nullable=True)
    op.add_column(
        "users",
        sa.Column("can_sync_providers", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "providers",
        sa.Column("provider_type", sa.String(32), nullable=False, server_default="manual"),
    )
    op.add_column("providers", sa.Column("encrypted_token", sa.Text()))
    op.create_check_constraint(
        "ck_provider_type",
        "providers",
        "provider_type IN ('manual', 'selectel_vds', 'selectel_cloud', 'digitalocean')",
    )
    op.add_column("servers", sa.Column("external_id", sa.String(128)))
    op.add_column("servers", sa.Column("provider_data", sa.JSON()))
    op.add_column("servers", sa.Column("provider_name_override", sa.String(255)))
    op.add_column("servers", sa.Column("provider_status_override", sa.String(128)))
    op.add_column("servers", sa.Column("provider_tags_override", sa.Text()))
    op.add_column("servers", sa.Column("provider_metadata_override", sa.JSON()))
    op.create_unique_constraint(
        "uq_servers_provider_external_id", "servers", ["provider_id", "external_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_servers_provider_external_id", "servers", type_="unique")
    for column in (
        "provider_metadata_override",
        "provider_tags_override",
        "provider_status_override",
        "provider_name_override",
        "provider_data",
        "external_id",
    ):
        op.drop_column("servers", column)
    op.drop_column("providers", "encrypted_token")
    op.drop_constraint("ck_provider_type", "providers", type_="check")
    op.drop_column("providers", "provider_type")
    op.drop_column("users", "can_sync_providers")
    op.alter_column("servers", "ip_address", existing_type=sa.String(45), nullable=False)
