from typing import Any, Generator
from datetime import datetime
from types import SimpleNamespace
import re
from unittest.mock import AsyncMock

import pytest
from fastapi.routing import iter_route_contexts
from starlette.testclient import TestClient

from src.application import StellarAPP
from src.constants import APP_DIR
from src.db.models import Provider, Server, ServerCheck
from src.modules import tasks
from src.modules.monitoring import server_monitoring
from src.modules.port_scanner import SCANNER
from src.modules.web import views
from src.tests.mocks import MockUser


@pytest.fixture
def web_client(test_app: StellarAPP) -> Generator[TestClient, Any, None]:
    client = TestClient(
        test_app, base_url="https://testserver", headers={"Origin": "https://testserver"}
    )
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def active_user() -> MockUser:
    return MockUser(id=3, is_active=True, username="agent", can_access_system_api=True)


def test_app_registers_web_routes_static_files_and_isolated_session(
    test_app: StellarAPP,
) -> None:
    web_route_paths = {route.path for route in iter_route_contexts(views.router.routes)}
    assert {"/", "/login", "/logout"} <= web_route_paths
    assert any(getattr(route, "path", None) == "/static" for route in test_app.routes)

    middleware = next(
        middleware
        for middleware in test_app.user_middleware
        if middleware.cls.__name__ == "WebSessionMiddleware"  # type: ignore
    )
    assert middleware.kwargs["session_cookie"] == "stellar_web_session"
    assert middleware.kwargs["max_age"] == 2 * 24 * 3600
    assert middleware.kwargs["https_only"] is True


def test_login_page_and_static_assets_render(web_client: TestClient) -> None:
    response = web_client.get("/login")

    assert response.status_code == 200
    assert "Sign in" in response.text
    assert "Stellar" in response.text
    assert web_client.get("/static/css/stellar.css").status_code == 200
    tabler = web_client.get("/static/vendor/css/tabler.min.css")
    assert tabler.status_code == 200
    assert "Tabler v" in tabler.text
    assert "/static/vendor/css/tabler.min.css" in response.text
    assert "/static/js/theme.js" in response.text
    assert web_client.get("/static/js/theme.js").status_code == 200
    assert web_client.get("/static/css/admin-theme.css").status_code == 200
    assert web_client.get("/static/js/web-ui.js").status_code == 200


def test_admin_vendor_assets_and_fonts_are_served_locally(web_client: TestClient) -> None:
    template = (APP_DIR / "modules/admin/templates/sqladmin/base.html").read_text()
    assert "/static/js/theme.js" in template
    paths = re.findall(r'"(/static/vendor/[^"?]+)"', template)
    assert paths
    for path in paths:
        assert web_client.get(path).status_code == 200, path
    for font in (
        "tabler-icons.woff2",
        "fa-brands-400.woff2",
        "fa-regular-400.woff2",
        "fa-solid-900.woff2",
        "fa-v4compatibility.woff2",
    ):
        assert web_client.get(f"/static/vendor/webfonts/{font}").status_code == 200


def test_dashboard_redirects_anonymous_users(web_client: TestClient) -> None:
    response = web_client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_requires_both_credentials(web_client: TestClient) -> None:
    response = web_client.post("/login", data={"username": "agent"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=missing"


def test_login_rejects_invalid_or_inactive_users(
    web_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(views, "authenticate_web_user", AsyncMock(return_value=None))

    response = web_client.post(
        "/login",
        data={"username": "inactive", "password": "not-used"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=invalid"
    assert "token" not in response.headers.get("set-cookie", "").lower()


@pytest.mark.parametrize("system,admin", [(False, False), (True, False), (False, True)])
def test_dashboard_visibility_follows_grants(
    test_app: StellarAPP,
    web_client: TestClient,
    active_user: MockUser,
    monkeypatch: pytest.MonkeyPatch,
    system: bool,
    admin: bool,
) -> None:
    active_user.can_access_system_api = system
    active_user.can_access_admin = admin
    monkeypatch.setattr(
        "src.modules.web.auth.get_current_web_user", AsyncMock(return_value=active_user)
    )
    response = web_client.get("/")
    assert response.status_code == 200
    assert "System overview" in response.text
    assert "System health API" not in response.text
    assert 'aria-label="Control panel status" hidden' in response.text
    assert (f'href="{test_app.settings.admin.base_url}/"' in response.text) is admin
    assert test_app.settings.app_version in response.text


def test_scan_template_formats_progress_and_completed_results() -> None:
    server = Server(
        id=1, ip_address="192.0.2.1", ssh_alias="example", provider=Provider(name="test")
    )
    now = datetime(2026, 2, 21, 7, 21)
    running = ServerCheck(
        status="running",
        started_at=now,
        kind="ports",
        result={
            "scanner": SCANNER,
            "checked": 10,
            "total": 100,
            "open_tcp_ports": [22, 443, 444, 445],
            "timed_out": 3,
        },
    )
    completed = ServerCheck(
        status="succeeded",
        started_at=now,
        finished_at=now,
        kind="ports",
        result={
            "address": "192.0.2.1",
            "checked": 10,
            "open_tcp_ports": [22],
            "closed": 6,
            "timed_out": 2,
            "handshake_only": 1,
            "udp": {"open": [137, 53], "closed": [], "filtered": [], "open_or_filtered": [123]},
        },
    )
    rendered = views.templates.env.get_template("server_detail.html").render(
        server=server,
        monitoring=server_monitoring([]),
        latest_scan=running,
        successful_scan=completed,
        port_scanner=SCANNER,
        port_warning_threshold=0,
        latest_ssh=None,
        sections={},
        section_dates={},
        checks=[],
        favorites=set(),
        missing_favorites=[],
        feature_access={"can_run_server_checks": True},
        return_query="q=example&group=2",
        navigation=[],
    )
    assert "21 фев 2026 10:21 МСК" in rendered
    assert 'aria-current="page" title="example">example</h1>' in rendered
    assert 'aria-label="Breadcrumb"' in rendered
    assert 'class="server-tags"' not in rendered
    assert "No tags" not in rendered
    assert 'class="overview-status-issue"' in rendered
    assert 'data-open-drawer="server-actions"' in rendered
    assert 'id="server-actions" class="server-drawer"' in rendered
    assert 'href="/servers?q=example&amp;group=2"' in rendered
    assert "<dt>IP address</dt><dd>192.0.2.1</dd>" in rendered
    assert "<dt>Closed</dt><dd>6</dd>" in rendered
    assert "<dt>Filtered or timed out</dt><dd>2</dd>" in rendered
    assert "<dt>TCP handshake only</dt><dd>1</dd>" in rendered
    tcp_section, udp_section = rendered.split(
        '<section class="port-protocol" aria-labelledby="udp-ports-title">'
    )
    assert '<h3 id="tcp-ports-title">TCP ports</h3>' in tcp_section
    assert "<dt>Open</dt><dd>1</dd>" in tcp_section
    assert "22/tcp" in tcp_section and "53/udp" not in tcp_section
    assert '<h3 id="udp-ports-title">Common UDP ports</h3>' in udp_section
    assert "<dt>Open</dt><dd>2</dd>" in udp_section
    assert "22/tcp" not in udp_section and "53/udp" in udp_section
    assert udp_section.index("53/udp") < udp_section.index("137/udp")
    assert "Warning: exceeds limit of 0" in rendered
    assert 'class="open-port">22</span>' in rendered
    assert 'class="open-port">443–445</span>' in rendered


def test_server_check_shows_ssh_setup_guidance() -> None:
    server = Server(
        id=1, ip_address="192.0.2.1", ssh_alias="example", provider=Provider(name="test")
    )
    latest = ServerCheck(
        status="failed",
        started_at=datetime(2026, 2, 21, 7, 21),
        kind="ssh",
        error="SSH configuration and known hosts files are required",
    )
    rendered = views.templates.env.get_template("server_detail.html").render(
        server=server,
        monitoring=server_monitoring([]),
        latest_ssh=latest,
        latest_scan=None,
        successful_scan=None,
        sections={},
        section_dates={},
        checks=[],
        favorites=set(),
        missing_favorites=[],
        feature_access={"can_run_server_checks": True},
        return_query="",
        navigation=[],
    )
    assert 'class="server-check-content"' in rendered
    assert "SSH_CONFIG_FILE" in rendered and "SSH_KNOWN_HOSTS_FILE" in rendered
    assert "restart the worker" in rendered


@pytest.mark.parametrize(
    ("ports", "expected"),
    [([], []), ([22], ["22"]), ([4, 2, 3, 10, 10, 12, 13], ["2–4", "10", "12–13"])],
)
def test_port_ranges(ports: list[int], expected: list[str]) -> None:
    assert views.port_ranges(ports) == expected


@pytest.mark.parametrize(
    ("ssh", "port_check", "result", "count", "address", "badges", "row_state"),
    [
        (
            None,
            None,
            None,
            None,
            "192.0.2.1",
            [("issue", "Not checked")] * 3,
            "warning",
        ),
        (
            "succeeded",
            None,
            None,
            None,
            None,
            [("ok", "Reachable"), ("issue", "No address"), ("issue", "No address")],
            "warning",
        ),
        (
            "succeeded",
            "succeeded",
            {},
            None,
            "192.0.2.1",
            [("ok", "Reachable"), ("issue", "Needs rescan"), ("issue", "Not checked")],
            "warning",
        ),
        (
            "partial",
            "succeeded",
            {"scanner": SCANNER, "open_tcp_ports": [], "udp_error": "timeout"},
            0,
            "192.0.2.1",
            [("issue", "Partial"), ("ok", "Complete"), ("issue", "Failed")],
            "warning",
        ),
        (
            "failed",
            "failed",
            None,
            2,
            "192.0.2.1",
            [("issue", "Failed"), ("issue", "Failed"), ("issue", "Unverified")],
            "warning",
        ),
        (
            "running",
            "queued",
            None,
            None,
            "192.0.2.1",
            [("pending", "Running"), ("pending", "Queued"), ("pending", "Queued")],
            "warning",
        ),
        (
            "succeeded",
            "succeeded",
            {"scanner": SCANNER, "open_tcp_ports": [], "udp": {"open": []}},
            20,
            "192.0.2.1",
            [("ok", "Reachable"), ("ok", "Complete"), ("ok", "Complete")],
            "ok",
        ),
        (
            "succeeded",
            "succeeded",
            {"scanner": SCANNER, "open_tcp_ports": [], "udp": {"open": []}},
            21,
            "192.0.2.1",
            [("ok", "Reachable"), ("ok", "Complete"), ("ok", "Complete")],
            "warning",
        ),
    ],
)
def test_server_list_shows_latest_check_states(
    ssh: str | None,
    port_check: str | None,
    result: dict[str, Any] | None,
    count: int | None,
    address: str | None,
    badges: list[tuple[str, str]],
    row_state: str,
) -> None:
    server = Server(id=1, ip_address=address, ssh_alias="example", provider=Provider(name="test"))
    check = ServerCheck(status=port_check, result=result) if port_check is not None else None
    tcp, udp = views.port_check_states(server, check)
    rendered = views.templates.env.get_template("servers.html").render(
        servers=[views.ServerListRow(server, ssh or "missing", tcp, udp, None, count)],
        request=SimpleNamespace(url=SimpleNamespace(query="")),
        groups=[],
        group="",
        availability="",
        q="",
        feature_access={},
        port_warning_threshold=20,
        pending_statuses=tasks.PENDING,
        navigation=[],
    )
    assert f'class="inventory-row inventory-row-{row_state}"' in rendered
    for protocol, (tone, label) in zip(("SSH", "TCP", "UDP"), badges, strict=True):
        assert re.search(
            rf'server-check-badge-{tone}" aria-label="{protocol} {label}" title="{protocol} {label}"[^>]*>{protocol}</span>',
            rendered,
        )
    assert ">example</a>" in rendered
    assert (f"Warning: {count} open ports" in rendered) is (count is not None and count > 20)


@pytest.mark.parametrize("port_count", [None, 21])
def test_server_list_renders_rows_from_a_previous_handler(port_count: int | None) -> None:
    server = Server(
        id=1, ip_address="192.0.2.1", ssh_alias="example", provider=Provider(name="test")
    )
    rendered = views.templates.env.get_template("servers.html").render(
        servers=[(server, "succeeded", None, port_count)],
        request=SimpleNamespace(url=SimpleNamespace(query="")),
        feature_access={},
        port_warning_threshold=20,
        pending_statuses=tasks.PENDING,
    )
    assert ">example</a>" in rendered
    assert 'class="inventory-row inventory-row-warning"' in rendered
    assert "data-server-scan-state-unknown" in rendered
    assert rendered.count(' Unverified" title=') == (1 if port_count is None else 2)
    assert ">Complete</span>" not in rendered
    assert ("Warning: 21 open ports" in rendered) is (port_count is not None)


@pytest.mark.parametrize("with_provider_data", [True, False])
def test_server_summary_keeps_raw_provider_data_separate_from_overrides(
    with_provider_data: bool,
) -> None:
    server = Server(
        id=1,
        ssh_alias="example",
        provider=Provider(name="test"),
        provider_data=(
            {
                "name": "source name",
                "status": "active",
                "tags": [],
                "metadata": {"size": "small"},
            }
            if with_provider_data
            else None
        ),
        provider_name_override="effective name",
        provider_metadata_override={"size": "large"},
    )
    rendered = views.templates.env.get_template("server_detail.html").render(
        server=server,
        monitoring=server_monitoring([]),
        latest_scan=None,
        successful_scan=None,
        latest_ssh=None,
        sections={},
        section_dates={},
        feature_access={},
    )
    assert ">Summary</h2>" not in rendered
    assert ">Server information</h2>" in rendered
    assert 'id="server-monitoring-title">Not assigned</h3>' in rendered
    assert 'id="panel-information" role="tabpanel"' in rendered
    assert 'data-tab="information">Information</button>' in rendered
    assert ("No provider data available." in rendered) is (not with_provider_data)
    if with_provider_data:
        assert "<dd>effective name</dd>" in rendered
        raw, overrides = rendered.split("<summary>Metadata with overrides</summary>")
        assert '"name": "source name"' in raw and '"size": "small"' in raw
        assert '"size": "large"' in overrides
