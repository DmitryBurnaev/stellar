"""Verify the real PostgreSQL migration chain in a rolled-back private schema."""

import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from src.constants import APP_DIR
from src.db.models import User
from src.modules.auth.permissions import Permission
from src.settings.db import get_db_settings


@pytest.mark.postgresql
async def test_permission_schema_at_migration_head() -> None:
    if os.getenv("TEST_POSTGRES_MIGRATIONS") != "1":
        pytest.skip("Set TEST_POSTGRES_MIGRATIONS=1 to run the PostgreSQL migration-chain check")
    engine = create_async_engine(get_db_settings().database_dsn)
    schema = f"permission_test_{uuid4().hex}"

    def upgrade_and_check(connection: sa.Connection) -> None:
        config = Config()
        config.set_main_option("script_location", str(APP_DIR / "migrations"))
        config.attributes["connection"] = connection
        command.upgrade(config, "0001")
        connection.execute(
            sa.text(
                "INSERT INTO users (username, password, created_at) VALUES ('legacy-user', 'unused', NOW())"
            )
        )
        command.upgrade(config, "0003")
        connection.execute(sa.text("INSERT INTO providers (name) VALUES ('legacy-provider')"))
        connection.execute(
            sa.text(
                "INSERT INTO servers (ssh_alias, provider_id) "
                "SELECT 'legacy-server', id FROM providers WHERE name = 'legacy-provider'"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO server_checks (server_id, kind, status, started_at) "
                "SELECT id, 'ports', 'running', NOW() FROM servers WHERE ssh_alias = 'legacy-server'"
            )
        )
        connection.execute(sa.text("INSERT INTO applications (name) VALUES ('legacy-app')"))
        connection.execute(
            sa.text(
                "INSERT INTO server_applications (server_id, application_id) SELECT servers.id, applications.id FROM servers, applications WHERE servers.ssh_alias = 'legacy-server' AND applications.name = 'legacy-app'"
            )
        )
        command.upgrade(config, "head")
        assert connection.scalar(sa.text("SELECT use_agent FROM servers")) is False
        assert (
            connection.scalar(sa.text("SELECT count(*) FROM application_servers WHERE url IS NULL"))
            == 1
        )
        assert (
            connection.scalar(sa.text("SELECT name FROM servers WHERE ssh_alias = 'legacy-server'"))
            == "legacy-server"
        )
        status, finished_at = connection.execute(
            sa.text("SELECT status, finished_at FROM server_checks")
        ).one()
        assert status == "failed" and finished_at is not None
        columns = {column["name"]: column for column in sa.inspect(connection).get_columns("users")}
        permission_names = {permission.value for permission in Permission}
        assert {name for name in columns if name.startswith("can_")} == permission_names
        assert {
            column.key for column in sa.inspect(User).columns if column.key.startswith("can_")
        } == permission_names
        for name in permission_names:
            assert isinstance(columns[name]["type"], sa.Boolean)
            assert columns[name]["nullable"] is False
            assert columns[name]["default"] == "false"
        row = connection.execute(
            sa.text(
                "SELECT can_view_inventory, can_manage_inventory, can_run_server_checks, can_sync_providers FROM users WHERE username = 'legacy-user'"
            )
        ).one()
        assert tuple(row) == (False, False, False, False)
        assert {
            "servers",
            "groups",
            "providers",
            "applications",
            "server_groups",
            "application_servers",
            "server_domains",
            "server_checks",
            "favorite_components",
            "provider_sync_runs",
            "tags",
            "server_tags",
        } <= set(sa.inspect(connection).get_table_names())

    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                # Generated identifier; no input or application tables enter this schema.
                await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                await connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
                await connection.run_sync(upgrade_and_check)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
