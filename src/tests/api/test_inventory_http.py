"""Exercise inventory routes against an isolated PostgreSQL schema."""

import os
import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application import StellarAPP
from src.db import session as db_session
from src.db.models import (
    BaseModel,
    FavoriteComponent,
    Provider,
    ProviderSyncRun,
    Server,
    ServerCheck,
    User,
    Tag,
    ServerGroup,
)
from src.modules.web import auth
from src.modules.ssh import SSHError
from src.modules import tasks
from src.modules.port_scanner import SCANNER
from src.modules.providers import ProviderServer, apply_snapshot, encrypt_token
from src.settings import get_task_settings
from src.settings.db import get_db_settings
from src.utils import utcnow


@pytest.fixture
def publish_check(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    publish = AsyncMock()
    monkeypatch.setattr(tasks.run_server_check, "kiq", publish)
    return publish


@pytest.fixture
def publish_sync(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    publish = AsyncMock()
    monkeypatch.setattr(tasks.run_provider_sync, "kiq", publish)
    return publish


@pytest.mark.postgresql
async def test_provider_import_handles_manual_matches_conflicts_and_missing_ip(
    inventory_database: async_sessionmaker,
) -> None:
    async with inventory_database() as session:
        manual = Provider(name="manual", provider_type="manual")
        target = Provider(name="target", provider_type="digitalocean")
        other = Provider(name="other", provider_type="selectel_vds")
        existing = Server(ip_address="192.0.2.1", ssh_alias="keep-me", provider=manual)
        linked = Server(
            ip_address="192.0.2.2", ssh_alias="other", provider=other, external_id="original"
        )
        session.add_all([target, existing, linked])
        await session.flush()
        result = await apply_snapshot(
            session,
            target,
            [
                ProviderServer("1", "imported", "active", "192.0.2.1", (), {}),
                ProviderServer("2", "conflict", "active", "192.0.2.2", (), {}),
                ProviderServer("3", "no-address", "active", None, (), {}),
            ],
        )
        await session.commit()
        assert result == (2, 1)
        assert existing.provider_id == target.id and existing.ssh_alias == "keep-me"
        assert existing.external_id == "1" and linked.external_id == "original"
        assert await session.scalar(sa.select(sa.func.count()).select_from(Server)) == 3
        without_ip = await session.scalar(sa.select(Server).where(Server.external_id == "3"))
        assert without_ip is not None and without_ip.ip_address is None


@pytest.mark.postgresql
async def test_server_filters_combine_local_and_provider_tags(
    inventory_database: async_sessionmaker, test_app: StellarAPP, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with inventory_database() as session:
        provider = Provider(name="Provider", provider_type="digitalocean")
        group = ServerGroup(name="Production")
        tag = Tag(name="local")
        server = Server(
            name="friendly",
            ssh_alias="alias",
            provider=provider,
            groups=[group],
            tags=[tag],
            provider_data={"tags": ["old"]},
            provider_tags_override="remote, shared",
        )
        other = Server(name="other", ssh_alias="other", provider=provider)
        session.add_all([server, other])
        await session.commit()
        provider_id, group_id, server_id = provider.id, group.id, server.id
    user = User(username="admin", password="unused", is_active=True, is_admin=True)
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="https://testserver"
    ) as client:
        response = await client.get(
            "/servers",
            params=[
                ("provider", str(provider_id)),
                ("group", str(group_id)),
                ("tag", "local"),
                ("tag", "remote"),
            ],
        )
        assert response.status_code == 200
        assert ">friendly</a>" in response.text
        assert ">other</a>" not in response.text
        assert "No domains" not in response.text
        assert 'href="/servers">Servers</a>' in response.text
        assert "group: Production" in response.text
        assert "provider: Provider" in response.text
        assert ">No updates</span>" in response.text
        excluded = await client.get("/servers", params=[("tag", "old")])
        assert ">friendly</a>" not in excluded.text
        detail = await client.get(f"/servers/{server_id}")
        assert detail.status_code == 200
        assert 'role="tablist"' in detail.text
        assert 'data-tab-panel="summary"' in detail.text
        assert ">local</span>" in detail.text and ">remote</span>" in detail.text
        assert ">old</span>" not in detail.text


@pytest.mark.postgresql
async def test_runtime_and_inventory_jobs_are_independently_deduplicated(
    inventory_database: async_sessionmaker, publish_check: AsyncMock
) -> None:
    async with inventory_database() as session:
        server = Server(ssh_alias="example", provider=Provider(name="Test"))
        session.add(server)
        await session.commit()
        server_id = server.id
    await tasks.enqueue_server_check(server_id, "ssh")
    await tasks.enqueue_server_check(server_id, "ssh")
    await tasks.enqueue_server_check(server_id, "inventory")
    await tasks.enqueue_server_check(server_id, "inventory")
    assert publish_check.await_count == 2
    async with inventory_database() as session:
        kinds = (await session.scalars(sa.select(ServerCheck.kind))).all()
        assert sorted(kinds) == ["inventory", "ssh"]


@pytest.mark.postgresql
async def test_last_update_is_consistent_between_list_and_detail(
    inventory_database: async_sessionmaker, test_app: StellarAPP, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with inventory_database() as session:
        provider = Provider(name="Updates")
        server = Server(
            name="Old server",
            ssh_alias="old",
            provider=provider,
            last_updated_at=utcnow() - timedelta(days=40),
        )
        session.add(server)
        await session.flush()
        session.add(
            ServerCheck(
                server_id=server.id,
                kind="inventory",
                status="succeeded",
                result={
                    "sections": {"packages_updated_at": (utcnow() - timedelta(days=45)).isoformat()}
                },
            )
        )
        await session.commit()
        server_id = server.id
    user = User(username="admin", password="unused", is_active=True, is_admin=True)
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="https://testserver"
    ) as client:
        server_list = await client.get("/servers")
        assert "inventory-row-stale" in server_list.text
        assert "server-check-badge-issue" in server_list.text
        detail = await client.get(f"/servers/{server_id}")
        assert 'overview-status-issue"><span class="muted">Last update' in detail.text
        assert "Manual</small>" in detail.text
        async with inventory_database() as session:
            session.add(
                ServerCheck(
                    server_id=server_id,
                    kind="inventory",
                    status="succeeded",
                    result={
                        "sections": {
                            "packages_updated_at": (utcnow() - timedelta(days=5)).isoformat()
                        }
                    },
                )
            )
            await session.commit()
        server_list = await client.get("/servers")
        assert "inventory-row-stale" not in server_list.text
        assert 'server-check-badge-ok" title="Automatic">⏳ ' in server_list.text
        detail = await client.get(f"/servers/{server_id}")
        assert 'overview-status-ok"><span class="muted">Last update' in detail.text
        assert "Automatic</small>" in detail.text


@pytest.mark.postgresql
async def test_provider_sync_links_by_ip_preserves_overrides_and_enforces_permission(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    publish_sync: AsyncMock,
) -> None:
    key = Fernet.generate_key().decode()
    test_app.settings.provider_encryption_key = SecretStr(key)
    async with inventory_database() as session:
        provider = Provider(
            name="VDS",
            provider_type="selectel_vds",
            encrypted_token=encrypt_token("test-token", key),
        )
        server = Server(ip_address="192.0.2.77", ssh_alias="my-alias", provider=provider)
        session.add(server)
        await session.commit()
        provider_id, server_id = provider.id, server.id
    user = User(
        username="operator",
        password="unused",
        is_active=True,
        is_admin=False,
        can_view_inventory=True,
    )
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    fetch = AsyncMock(
        return_value=[
            ProviderServer("42", "remote", "started", "192.0.2.77", ("prod",), {"region": "test"})
        ]
    )
    monkeypatch.setattr(tasks, "fetch_servers", fetch)
    monkeypatch.setattr(tasks, "get_app_settings", lambda: test_app.settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as client:
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 403
        assert (await client.get("/providers/sync/status")).status_code == 403
        assert "Sync VDS" not in (await client.get("/servers")).text
        user.can_sync_providers = True
        assert "Sync VDS" in (await client.get("/servers")).text
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 303
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 303
        publish_sync.assert_awaited_once()
        run_id = publish_sync.await_args_list[-1].args[0]
        assert (await client.get("/providers/sync/status")).json() == {
            str(provider_id): {"id": run_id, "status": "queued"}
        }
        assert "Queued" in (await client.get("/servers")).text
        fetch.assert_not_awaited()
        await tasks.run_provider_sync(run_id)
        assert "1 imported or updated" in (await client.get("/servers")).text
        async with inventory_database() as session:
            server = await session.get(Server, server_id)
            assert server is not None and server.external_id == "42"
            assert server.ssh_alias == "my-alias" and server.provider_data["tags"] == ["prod"]
            server.provider_name_override = "custom"
            server.ip_address = "192.0.2.78"
            await session.commit()
        fetch.return_value = [ProviderServer("42", "new-name", "stopped", "192.0.2.79", (), {})]
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 303
        await tasks.run_provider_sync(publish_sync.await_args_list[-1].args[0])
        async with inventory_database() as session:
            server = await session.get(Server, server_id)
            assert server is not None and server.ip_address == "192.0.2.78"
            assert (
                server.provider_name_override == "custom"
                and server.provider_data["name"] == "new-name"
            )
        detail = await client.get(f"/servers/{server_id}")
        assert "custom" in detail.text and "stopped" in detail.text
        fetch.side_effect = httpx.ConnectError("test-token private diagnostic")
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 303
        await tasks.run_provider_sync(publish_sync.await_args_list[-1].args[0])
        assert "Provider synchronization failed" in (await client.get("/servers")).text
        async with inventory_database() as session:
            server = await session.get(Server, server_id)
            assert server is not None and server.provider_data["name"] == "new-name"
        assert "test-token" not in caplog.text and "private diagnostic" not in caplog.text
        user.can_sync_providers = False
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 403
        assert (await client.get("/providers/sync/status")).status_code == 403
        assert "Sync VDS" not in (await client.get("/servers")).text
        user.is_admin = True
        fetch.side_effect = None
        assert (await client.post(f"/providers/{provider_id}/sync")).status_code == 303
        assert (await client.get("/providers/sync/status")).status_code == 200


@pytest.fixture
async def inventory_database(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[async_sessionmaker, None]:
    if os.getenv("TEST_POSTGRES_MIGRATIONS") != "1":
        pytest.skip("Set TEST_POSTGRES_MIGRATIONS=1 for PostgreSQL HTTP tests")
    schema = f"inventory_test_{uuid4().hex}"
    admin_engine = create_async_engine(get_db_settings().database_dsn)
    async with admin_engine.begin() as connection:
        await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_async_engine(
        get_db_settings().database_dsn, connect_args={"server_settings": {"search_path": schema}}
    )
    monkeypatch.setattr(db_session.AsyncDBConnectors(), "engine", engine)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(BaseModel.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db_session, "get_session_factory", lambda: factory)
        yield factory
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        await admin_engine.dispose()


@pytest.mark.postgresql
async def test_manual_server_update_permissions_and_moscow_time(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with inventory_database() as session:
        server = Server(ssh_alias="manual", provider=Provider(name="Manual"))
        session.add(server)
        await session.commit()
        server_id = server.id
    user = User(username="operator", password="unused", is_active=True, is_admin=False)
    user.can_view_inventory = True
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    ) as client:
        path = f"/servers/{server_id}/manual-update"
        assert "data-open-manual-update" not in (await client.get(f"/servers/{server_id}")).text
        assert (await client.post(path, data={"updated_at": "2026-02-21T10:21"})).status_code == 403
        user.can_manage_inventory = True
        assert "data-open-manual-update" in (await client.get(f"/servers/{server_id}")).text
        assert (await client.post(path, data={"updated_at": "bad"})).status_code == 400
        response = await client.post(
            path, data={"updated_at": "2026-02-21T10:21", "return_query": "group=2"}
        )
        assert response.status_code == 303
        assert response.headers["location"].endswith("?return_query=group%3D2")
        async with inventory_database() as session:
            saved = await session.get(Server, server_id)
            assert saved is not None and saved.last_updated_at == datetime(2026, 2, 21, 7, 21)
        assert "21 фев 2026 10:21" in (await client.get(f"/servers/{server_id}")).text
        user.can_manage_inventory = False
        assert (await client.post(path, data={"updated_at": "2026-02-21T10:21"})).status_code == 403
        user.is_admin = True
        assert (await client.post(path, data={"updated_at": "2026-02-21T10:21"})).status_code == 303


@pytest.mark.postgresql
async def test_inventory_permissions_checks_and_favorites(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    publish_check: AsyncMock,
) -> None:
    async with inventory_database() as session:
        provider = Provider(name="Example")
        server = Server(ip_address="192.0.2.1", ssh_alias="example", provider=provider)
        session.add(server)
        await session.flush()
        session.add(
            ServerCheck(
                server_id=server.id,
                kind="ports",
                status="succeeded",
                result={"source": "local", "open_tcp_ports": list(range(1, 100))},
            )
        )
        await session.commit()
        server_id = server.id
    user = User(username="operator", password="unused", is_active=True, is_admin=False)
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    test_app.settings.ssh_config_file = Path("/test/config")
    monkeypatch.setattr(tasks, "get_app_settings", lambda: test_app.settings)
    monkeypatch.setattr(
        tasks,
        "resolve_ssh_connection",
        AsyncMock(
            return_value={
                "alias": "example",
                "hostname": "example.test",
                "user": "monitor",
                "port": "2222",
            }
        ),
    )
    monkeypatch.setattr(
        tasks,
        "scan_udp_ports",
        AsyncMock(
            return_value={"open": [53], "closed": [], "filtered": [], "open_or_filtered": [443]}
        ),
    )
    monkeypatch.setattr(
        tasks,
        "collect_server",
        AsyncMock(
            return_value={
                "available": True,
                "sections": {
                    "os": {"PRETTY_NAME": "Debian"},
                    "packages": [{"name": "curl", "version": "1", "candidate": "2"}],
                    "updates_known": True,
                    "images": [],
                },
                "errors": {},
            }
        ),
    )
    monkeypatch.setattr(
        tasks,
        "scan_tcp_ports",
        AsyncMock(
            return_value={
                "source": "local",
                "scanner": SCANNER,
                "address": "192.0.2.1",
                "open_tcp_ports": [22, 443],
                "timed_out": 0,
                "handshake_only": 99,
                "closed": 65434,
                "checked": 65535,
                "total": 65535,
            }
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    ) as client:
        assert (await client.get("/servers")).status_code == 403
        user.can_view_inventory = True
        dashboard = (await client.get("/")).text
        assert "192.0.2.1" in dashboard and "Warning: 99 open ports" not in dashboard
        assert 'class="card server-card"' in dashboard
        assert f'class="stretched-link" href="/servers/{server_id}">example</a>' in dashboard
        assert "card-status-start bg-warning" not in dashboard
        assert "Warning: 99 open ports" not in (await client.get("/servers")).text
        assert "Run a new scan to confirm" in (await client.get(f"/servers/{server_id}")).text
        assert not (await client.get(f"/servers/{server_id}/ports/status")).json()["open_tcp_ports"]
        assert ">example</a>" in (await client.get("/")).text
        assert (await client.get("/servers?group=&q=192.0.2")).status_code == 200
        assert "192.0.2.1" in (await client.get("/servers?availability=unknown&group=0")).text
        assert (await client.post(f"/servers/{server_id}/check")).status_code == 403
        assert (await client.post(f"/servers/{server_id}/ports")).status_code == 403
        user.can_run_server_checks = True
        assert (await client.post(f"/servers/{server_id}/check")).status_code == 303
        assert (await client.get(f"/servers/{server_id}/check/status")).json() == {
            "status": "queued"
        }
        assert "Queued" in (await client.get(f"/servers/{server_id}")).text
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        assert (await client.get(f"/servers/{server_id}/check/status")).json() == {
            "status": "succeeded"
        }
        assert "192.0.2.1" in (await client.get("/servers?availability=available")).text
        assert (
            await client.post(
                f"/servers/{server_id}/favorites",
                data={"kind": "package", "name": "curl", "favorite": "1"},
            )
        ).status_code == 403
        user.can_manage_inventory = True
        assert (
            await client.post(
                f"/servers/{server_id}/favorites",
                data={"kind": "package", "name": "unknown", "favorite": "1"},
            )
        ).status_code == 400
        assert (
            await client.post(
                f"/servers/{server_id}/favorites",
                data={"kind": "package", "name": "curl", "favorite": "1"},
            )
        ).status_code == 303
        assert (await client.post(f"/servers/{server_id}/ports")).status_code == 303
        assert (await client.post(f"/servers/{server_id}/ports")).status_code == 303
        status = await client.get(f"/servers/{server_id}/ports/status")
        assert status.json() == {
            "status": "queued",
            "checked": 0,
            "total": 65535,
            "open_tcp_ports": [],
            "open_port_ranges": [],
            "timed_out": 0,
        }
        async with inventory_database() as session:
            assert (
                await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(ServerCheck)
                    .where(ServerCheck.kind == "ports", ServerCheck.status == "queued")
                )
                == 1
            )
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        result = (await client.get(f"/servers/{server_id}/ports/status")).json()
        assert result["status"] == "succeeded" and result["open_tcp_ports"] == [22, 443]
        detail = await client.get(f"/servers/{server_id}")
        assert detail.status_code == 200
        assert 'aria-current="page" title="example">example</h1>' in detail.text
        assert "Debian" in detail.text and "curl" in detail.text and "443" in detail.text
        assert "<dt>TCP handshake only</dt><dd>99</dd>" in detail.text
        assert "53/udp" in detail.text and "<dt>Open or filtered</dt><dd>1</dd>" in detail.text
        listing = (await client.get("/servers")).text
        assert 'class="inventory-row inventory-row-ok"' in listing
        assert listing.count('class="server-check-badge server-check-badge-ok"') == 3
        test_app.settings.open_ports_warning_threshold = 1
        listing = (await client.get("/servers")).text
        assert 'class="inventory-row inventory-row-warning"' in listing
        assert "Warning: 2 open ports" in listing
        dashboard = (await client.get("/")).text
        assert "Warning: 2 open ports" in dashboard and "card-status-start bg-warning" in dashboard
        assert "Warning: exceeds limit of 1" in (await client.get(f"/servers/{server_id}")).text
        test_app.settings.open_ports_warning_threshold = 2
        assert "Warning: 2 open ports" not in (await client.get("/servers")).text
        monkeypatch.setattr(
            tasks,
            "collect_server",
            AsyncMock(
                side_effect=SSHError(
                    "SSH connection was refused", safe_reason="SSH connection was refused"
                )
            ),
        )
        failed = await client.post(
            f"/servers/{server_id}/check", data={"return_query": "q=curl&group=0"}
        )
        assert "return_query=q%3Dcurl%26group%3D0" in failed.headers["location"]
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        detail = await client.get(f"/servers/{server_id}")
        assert "SSH connection was refused" in detail.text and "curl" in detail.text
        assert "example.test" in detail.text and "monitor" in detail.text and "2222" in detail.text
        monkeypatch.setattr(
            tasks,
            "scan_tcp_ports",
            AsyncMock(
                return_value={
                    "source": "local",
                    "scanner": SCANNER,
                    "address": "192.0.2.1",
                    "open_tcp_ports": [],
                    "timed_out": 5,
                    "handshake_only": 0,
                    "closed": 65530,
                    "checked": 65535,
                    "total": 65535,
                }
            ),
        )
        assert (await client.post(f"/servers/{server_id}/ports")).status_code == 303
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        assert "No TCP services responded" in (await client.get(f"/servers/{server_id}")).text
        monkeypatch.setattr(
            tasks, "scan_tcp_ports", AsyncMock(side_effect=OSError("private diagnostic"))
        )
        assert (await client.post(f"/servers/{server_id}/ports")).status_code == 303
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        detail = await client.get(f"/servers/{server_id}")
        assert "TCP scan failed" in detail.text and "No TCP services responded" in detail.text
        listing = (await client.get("/servers")).text
        assert 'class="inventory-row inventory-row-warning"' in listing
        assert listing.count('class="server-check-badge server-check-badge-issue"') == 3
        assert "Unverified" in listing
        assert "private diagnostic" not in caplog.text and "private diagnostic" not in detail.text
        user.can_view_inventory = False
        assert (await client.get(f"/servers/{server_id}")).status_code == 403
        assert (await client.get(f"/servers/{server_id}/ports/status")).status_code == 403
        assert (await client.get(f"/servers/{server_id}/check/status")).status_code == 403
        user.is_admin = True
        assert (await client.get(f"/servers/{server_id}")).status_code == 200
        assert (await client.get(f"/servers/{server_id}/check/status")).status_code == 200
    async with inventory_database() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(FavoriteComponent)) == 1
        checks = (await session.scalars(sa.select(ServerCheck).order_by(ServerCheck.id))).all()
        assert [check.status for check in checks] == [
            "succeeded",
            "succeeded",
            "succeeded",
            "failed",
            "succeeded",
            "failed",
        ]


@pytest.mark.postgresql
async def test_digitalocean_telemetry_survives_ssh_failure(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
    publish_check: AsyncMock,
) -> None:
    key = Fernet.generate_key().decode()
    test_app.settings.provider_encryption_key = SecretStr(key)
    async with inventory_database() as session:
        provider = Provider(
            name="DO",
            provider_type="digitalocean",
            encrypted_token=encrypt_token("secret-token", key),
        )
        server = Server(ssh_alias="example", external_id="42", provider=provider)
        session.add(server)
        await session.flush()
        check = ServerCheck(server_id=server.id, kind="ssh", status="queued")
        session.add(check)
        await session.commit()
        server_id, check_id = server.id, check.id
    sampled_at = (utcnow() - timedelta(minutes=2)).isoformat()
    telemetry = {
        "status": "active",
        "checked_at": sampled_at,
        "measurements": {"cpu": {"value": 25.0, "sampled_at": sampled_at}},
        "errors": {},
    }
    fetch = AsyncMock(return_value=telemetry)
    monkeypatch.setattr(tasks, "fetch_droplet_telemetry", fetch)
    monkeypatch.setattr(tasks, "get_app_settings", lambda: test_app.settings)
    monkeypatch.setattr(tasks, "collect_server", AsyncMock(side_effect=SSHError("ssh unavailable")))
    user = User(username="monitor", password="unused", is_active=True, can_view_inventory=True)
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    await tasks.run_server_check(check_id)
    fetch.assert_awaited_once_with("42", "secret-token")
    async with inventory_database() as session:
        check = await session.get(ServerCheck, check_id)
        assert check is not None and check.status == "failed"
        assert check.result is not None and check.result["provider_telemetry"]["status"] == "active"
        assert "secret-token" not in repr(check.result)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as client:
        response = await client.get(f"/servers/{server_id}")
        assert response.status_code == 200
        assert ">Check failed</span>" in response.text and ">Active</span>" in response.text
        assert (
            "25.0%" in response.text
            and 'value="25.0" aria-labelledby="monitoring-cpu"' in response.text
        )
        assert "Check runtime</button>" not in response.text
        assert "secret-token" not in response.text
        assert (await client.post(f"/servers/{server_id}/check")).status_code == 403
        user.can_run_server_checks = True
        fetch.return_value = {"errors": {"status": "DigitalOcean API access denied (HTTP 403)."}}
        monkeypatch.setattr(
            tasks,
            "collect_server",
            AsyncMock(
                return_value={
                    "available": True,
                    "sections": {"cpu": 38.0},
                    "errors": {},
                }
            ),
        )
        assert (await client.post(f"/servers/{server_id}/check")).status_code == 303
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        updated = (await client.get(f"/servers/{server_id}")).text
        assert ">Reachable</span>" in updated and ">Active</span>" in updated
        assert "38.0%" in updated and "HTTP 403" in updated
        assert "25.0%" not in updated


@pytest.mark.postgresql
async def test_ssh_failure_reports_safe_reason_in_ui_and_logs(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    publish_check: AsyncMock,
) -> None:
    async with inventory_database() as session:
        server = Server(ssh_alias="safe-test", provider=Provider(name="safe-test"))
        session.add(server)
        await session.commit()
        server_id = server.id
    user = User(username="admin", password="unused", is_active=True, is_admin=True)
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    reason = "SSH authentication failed: the configured SSH_AUTH_SOCK does not exist in the worker environment."
    monkeypatch.setattr(
        tasks,
        "collect_server",
        AsyncMock(side_effect=SSHError("private SSH diagnostic", safe_reason=reason)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as client:
        assert (await client.post(f"/servers/{server_id}/check")).status_code == 303
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        detail = await client.get(f"/servers/{server_id}")
        assert reason in detail.text and reason in caplog.text
        assert "private SSH diagnostic" not in detail.text
        assert "private SSH diagnostic" not in caplog.text


@pytest.mark.postgresql
async def test_simultaneous_checks_for_one_server_are_serialized(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
    publish_check: AsyncMock,
) -> None:
    async with inventory_database() as session:
        server = Server(ip_address="192.0.2.2", ssh_alias="example", provider=Provider(name="Test"))
        session.add(server)
        await session.commit()
        server_id = server.id
    user = User(username="admin", password="unused", is_active=True, is_admin=True)
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    active = 0
    maximum = 0

    async def collect(
        alias: str, settings: object, *, runtime: bool = False, use_agent: bool = False
    ) -> dict:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.1)
        active -= 1
        return {"available": True, "sections": {}, "errors": {}}

    monkeypatch.setattr(tasks, "collect_server", collect)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as client:
        responses = await asyncio.gather(
            client.post(f"/servers/{server_id}/check"), client.post(f"/servers/{server_id}/check")
        )
    assert [response.status_code for response in responses] == [303, 303]
    publish_check.assert_awaited_once()
    check_id = publish_check.await_args_list[-1].args[0]
    await asyncio.gather(tasks.run_server_check(check_id), tasks.run_server_check(check_id))
    assert maximum == 1


@pytest.mark.postgresql
async def test_check_expiry_and_redis_failure_allow_retry(
    inventory_database: async_sessionmaker,
    publish_check: AsyncMock,
) -> None:
    settings = get_task_settings()
    async with inventory_database() as session:
        server = Server(ip_address="192.0.2.3", ssh_alias="example", provider=Provider(name="Test"))
        session.add(server)
        await session.flush()
        session.add(
            ServerCheck(
                server_id=server.id,
                kind="ports",
                status="running",
                started_at=utcnow()
                - timedelta(
                    seconds=settings.execution_timeout_seconds + settings.completion_grace_seconds
                ),
            )
        )
        await session.commit()
    publish_check.side_effect = OSError("private Redis diagnostic")
    await tasks.enqueue_server_check(server.id, "ports")
    publish_check.side_effect = None
    await tasks.enqueue_server_check(server.id, "ports")
    async with inventory_database() as session:
        checks = (await session.scalars(sa.select(ServerCheck).order_by(ServerCheck.id))).all()
        assert [check.status for check in checks] == ["failed", "failed", "queued"]
        assert checks[0].error == "The worker did not finish this task in time. Try again."
        assert checks[1].error == tasks.QUEUE_ERROR
    assert publish_check.await_count == 2


@pytest.mark.postgresql
async def test_schedule_enqueues_configured_providers_once(
    inventory_database: async_sessionmaker,
    publish_sync: AsyncMock,
) -> None:
    async with inventory_database() as session:
        providers = [
            Provider(name="VDS", provider_type="selectel_vds", encrypted_token="encrypted"),
            Provider(name="DO", provider_type="digitalocean", encrypted_token="encrypted"),
            Provider(name="Cloud", provider_type="selectel_cloud", encrypted_token="encrypted"),
            Provider(name="No credentials", provider_type="digitalocean"),
        ]
        session.add_all(providers)
        await session.commit()
    await tasks.schedule_provider_sync()
    await tasks.schedule_provider_sync()
    assert publish_sync.await_count == 2
    async with inventory_database() as session:
        runs = (await session.scalars(sa.select(ProviderSyncRun))).all()
        assert {run.provider_id for run in runs} == {provider.id for provider in providers[:2]}
        assert {run.status for run in runs} == {"queued"}


@pytest.mark.postgresql
async def test_agent_jobs_and_heartbeat(
    inventory_database: async_sessionmaker,
    test_app: StellarAPP,
    monkeypatch: pytest.MonkeyPatch,
    publish_check: AsyncMock,
) -> None:
    async with inventory_database() as session:
        server = Server(ssh_alias="restricted", use_agent=True, provider=Provider(name="agent"))
        session.add(server)
        await session.commit()
        server_id = server.id
    user = User(
        username="operator",
        password="unused",
        is_active=True,
        is_admin=False,
        can_view_inventory=True,
    )
    monkeypatch.setattr(auth, "get_current_web_user", AsyncMock(return_value=user))
    monkeypatch.setenv("SSH_CONFIG_FILE", "/config")
    monkeypatch.setenv("SSH_KNOWN_HOSTS_FILE", "/known")
    monkeypatch.setattr(
        tasks, "resolve_ssh_connection", AsyncMock(return_value={"alias": "restricted"})
    )
    report = (Path(__file__).parents[1] / "agent-v1.json").read_text()
    remote = AsyncMock(side_effect=[report, report, SSHError("disconnected")])
    monkeypatch.setattr("src.modules.server_checks.run_ssh_command", remote)
    url = f"/servers/{server_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as client:
        assert "Last heartbeat" in (await client.get(url)).text
        assert (await client.post(url + "/check")).status_code == 403
        user.can_run_server_checks = True
        for path in ("/check", "/inventory"):
            assert (await client.post(url + path)).status_code == 303
            await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        page = (await client.get(url)).text
        assert "Stellar Agent 2026.12.3" in page and "25.5%" in page and "libssl3:amd64" in page
        assert "6.1.0-26-amd64" in page and "Update status unknown" in page
        assert "15 ноя 2023 00:56 МСК" in page and "15 ноя 2023 01:13 МСК" in page
        assert "Stale" in page and "Reachable" in page
        user.can_run_server_checks = False
        assert (await client.post(url + "/inventory")).status_code == 403
        user.is_admin = True
        assert (await client.post(url + "/check")).status_code == 303
        await tasks.run_server_check(publish_check.await_args_list[-1].args[0])
        page = (await client.get(url)).text
        assert "Check failed" in page and "Stellar Agent 2026.12.3" in page
        assert [call.args for call in remote.await_args_list] == [
            ("restricted", "stellar-refresh")
        ] * 3
        user.is_admin = False
        user.can_view_inventory = False
        assert (await client.get(url)).status_code == 403
