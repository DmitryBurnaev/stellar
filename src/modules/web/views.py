"""HTML views for the browser-facing Stellar application."""

import logging
from datetime import UTC, datetime
from typing import Annotated, Any, NamedTuple, TYPE_CHECKING, TypeAlias
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi import HTTPException
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, selectinload
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.templating import Jinja2Templates

from src.constants import APP_DIR
from src.db.models import (
    User,
    Server,
    ServerDomain,
    ServerGroup,
    ServerCheck,
    FavoriteComponent,
    Provider,
    ProviderSyncRun,
)
from src.db import session as db_session
from src.modules import tasks
from src.modules.monitoring import server_monitoring
from src.modules.port_scanner import SCANNER
from src.modules.providers import ProviderType
from src.modules.update_status import update_status
from src.utils import MOSCOW, format_moscow_datetime
from src.modules.web.auth import (
    authenticate_web_user,
    login_web_user,
    logout_web_user,
)
from src.settings import AppSettings, get_app_settings
from src.modules.auth.permissions import Permission, has_permission
from src.modules.auth.dependencies import WebAccess
from src.modules.web import auth as web_auth
from src.modules.web.events import notify_inventory
from src.modules.web.realtime import server_event_stream

if TYPE_CHECKING:
    from sqlalchemy.sql.expression import ScalarSelect

router = APIRouter(include_in_schema=False)
public_router = APIRouter(include_in_schema=False)
dashboard_access = WebAccess()
dashboard_router = APIRouter(dependencies=[Depends(dashboard_access)], include_in_schema=False)
inventory_access = WebAccess(Permission.INVENTORY)
inventory_router = APIRouter(dependencies=[Depends(inventory_access)], include_in_schema=False)
checks_router = APIRouter(
    dependencies=[Depends(inventory_access), Depends(WebAccess(Permission.SERVER_CHECKS))],
    include_in_schema=False,
)
favorites_router = APIRouter(
    dependencies=[Depends(inventory_access), Depends(WebAccess(Permission.INVENTORY_ADMIN))],
    include_in_schema=False,
)
provider_sync_router = APIRouter(
    dependencies=[Depends(inventory_access), Depends(WebAccess(Permission.PROVIDER_SYNC))],
    include_in_schema=False,
)
DashboardUser: TypeAlias = Annotated[User, Depends(dashboard_access)]
InventoryUser: TypeAlias = Annotated[User, Depends(inventory_access)]
templates = Jinja2Templates(directory=APP_DIR / "modules" / "web" / "templates")
templates.env.filters["moscow_datetime"] = format_moscow_datetime


def group_filter_url(request: Request, group_id: int) -> str:
    values = [(key, value) for key, value in request.query_params.multi_items() if key != "group"]
    return "/servers?" + urlencode([*values, ("group", str(group_id))])


templates.env.globals["group_filter_url"] = group_filter_url


def human_bytes(value: int | None) -> str:
    if value is None:
        return "Unknown"
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return "Unknown"


templates.env.filters["human_bytes"] = human_bytes


def image_datetime(value: str | None) -> str:
    if not value:
        return "Unknown"
    try:
        return format_moscow_datetime(datetime.fromisoformat(value.replace("Z", "+00:00"))) + " МСК"
    except ValueError:
        return "Unknown"


templates.env.filters["image_datetime"] = image_datetime


def port_ranges(ports: list[int]) -> list[str]:
    """Compress consecutive TCP ports into readable ranges."""
    numbers = sorted(set(ports))
    if not numbers:
        return []
    ranges = []
    start = end = numbers[0]
    for port in numbers[1:]:
        if port == end + 1:
            end = port
        else:
            ranges.append(str(start) if start == end else f"{start}–{end}")
            start = end = port
    ranges.append(str(start) if start == end else f"{start}–{end}")
    return ranges


templates.env.filters["port_ranges"] = port_ranges
templates.env.globals["port_service"] = lambda port, protocol: {
    ("tcp", 22): "SSH",
    ("tcp", 80): "HTTP",
    ("tcp", 443): "HTTPS",
    ("tcp", 1022): "SSH",
    ("tcp", 5432): "PostgreSQL",
    ("tcp", 6379): "Redis",
    ("tcp", 8080): "HTTP",
    ("tcp", 8443): "HTTPS",
    ("tcp", 9100): "Node exporter",
    ("udp", 53): "DNS",
    ("udp", 123): "NTP",
    ("udp", 137): "NetBIOS",
    ("udp", 161): "SNMP",
    ("udp", 443): "QUIC",
    ("udp", 500): "IKE",
    ("udp", 1194): "OpenVPN",
    ("udp", 1900): "SSDP",
    ("udp", 4500): "IPsec",
    ("udp", 51820): "WireGuard",
}.get((protocol, port), "Unknown")
templates.env.filters["combine_provider_overrides"] = lambda data, overrides: data | (
    overrides or {}
)


def latest_port_result() -> Any:
    """Latest successful scan that confirmed TCP services."""
    return (
        sa.select(ServerCheck.result)
        .where(
            ServerCheck.server_id == Server.id,
            ServerCheck.kind == "ports",
            ServerCheck.status == "succeeded",
            ServerCheck.result["scanner"].as_string() == SCANNER,
        )
        .order_by(ServerCheck.id.desc())
        .limit(1)
        .scalar_subquery()
    )


def latest_package_update() -> Any:
    value = ServerCheck.result["sections"]["packages_updated_at"].as_string()
    return (
        sa.select(value)
        .where(
            ServerCheck.server_id == Server.id,
            ServerCheck.kind.in_(("ssh", "inventory")),
            value.is_not(None),
        )
        .order_by(value.desc())
        .limit(1)
        .scalar_subquery()
    )


def open_port_count(result: dict[str, Any] | None) -> int | None:
    if not result or not isinstance(result.get("open_tcp_ports"), list):
        return None
    return len(set(result["open_tcp_ports"]))


class ServerListRow(NamedTuple):
    server: Server
    ssh_status: str
    tcp_status: str
    udp_status: str
    checked_at: "datetime | None"
    port_count: int | None


def latest_check_id(kind: str) -> "ScalarSelect[int]":
    return (
        sa.select(ServerCheck.id)
        .where(ServerCheck.server_id == Server.id, ServerCheck.kind == kind)
        .order_by(ServerCheck.id.desc())
        .limit(1)
        .correlate(Server)
        .scalar_subquery()
    )


def port_check_states(server: Server, check: ServerCheck | None) -> tuple[str, str]:
    if check and check.status in tasks.PENDING:
        return check.status, check.status
    if not (server.scan_address or server.ip_address):
        return "no_address", "no_address"
    if check is None:
        return "missing", "missing"
    if check.status != "succeeded":
        return "failed", "unverified"
    result = check.result or {}
    tcp = (
        "succeeded"
        if result.get("scanner") == SCANNER and open_port_count(result) is not None
        else "legacy"
    )
    if result.get("udp_error"):
        return tcp, "failed"
    return tcp, "succeeded" if result.get("udp") else "missing"


STATIC_ASSETS_DIR = APP_DIR / "static"


class NavigationItem(NamedTuple):
    """A link shown in the application sidebar."""

    title: str
    path: str
    slug: str
    permission: Permission | None = None


NAVIGATION = (
    NavigationItem("Overview", "/", "dashboard"),
    NavigationItem("Servers", "/servers", "servers", Permission.INVENTORY),
    NavigationItem("Administration", "", "admin", Permission.ADMIN_PANEL),
)


def get_app_version(request: Request) -> str:
    """Return the version configured for the currently running application."""
    app = getattr(request, "app", None)
    settings = getattr(app, "settings", None)
    if isinstance(settings, AppSettings):
        return settings.app_version

    return get_app_settings().app_version


def static_assets_version() -> str:
    """Return a cache-busting version that changes with the web assets."""
    assets = (
        STATIC_ASSETS_DIR / "css" / "stellar.css",
        STATIC_ASSETS_DIR / "js" / "web-ui.js",
        STATIC_ASSETS_DIR / "js" / "inventory.js",
    )
    return str(max(asset.stat().st_mtime_ns for asset in assets))


def render_template(
    request: Request,
    template_name: str,
    *,
    title: str,
    current: str,
    current_user: User | None,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render a page with values shared by the application shell."""
    return templates.TemplateResponse(
        request,
        template_name,
        {
            "title": title,
            "current": current,
            "current_user": current_user,
            "navigation": tuple(
                (
                    link._replace(path=request.app.settings.admin.base_url + "/")
                    if link.slug == "admin"
                    else link
                )
                for link in NAVIGATION
                if link.permission is None or has_permission(current_user, link.permission)
            ),
            "feature_access": {
                permission.value: has_permission(current_user, permission)
                for permission in Permission
            },
            "app_version": get_app_version(request),
            "static_assets_version": static_assets_version(),
        }
        | (context or {}),
        status_code=status_code,
    )


@public_router.get("/login", response_class=HTMLResponse, response_model=None)
async def login_page(request: Request) -> HTMLResponse | RedirectResponse:
    """Render the login form for anonymous users."""
    user = await web_auth.get_current_web_user(request)
    if user is not None:
        return RedirectResponse(url="/", status_code=303)

    return render_template(
        request,
        "login.html",
        title="Sign in",
        current="",
        current_user=None,
        context={"login_error": request.query_params.get("error")},
    )


@public_router.post("/login", response_model=None)
async def login_submit(request: Request) -> RedirectResponse:
    """Authenticate username and password submitted by the login form."""
    form = await request.form()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    if not username or not password:
        logging.getLogger(__name__).warning("[web-auth] Login rejected: reason=missing_credentials")
        return RedirectResponse(url="/login?error=missing", status_code=303)

    user = await authenticate_web_user(username=username, password=password)
    if user is None:
        return RedirectResponse(url="/login?error=invalid", status_code=303)

    login_web_user(request, user)
    return RedirectResponse(url="/", status_code=303)


@public_router.post("/logout", response_model=None)
async def logout(request: Request) -> RedirectResponse:
    """Clear the browser session and return to login page."""
    logout_web_user(request)
    return RedirectResponse(url="/login", status_code=303)


@dashboard_router.get("/", response_class=HTMLResponse, response_model=None)
async def dashboard(request: Request, user: DashboardUser) -> HTMLResponse:
    """Render the dashboard after authentication and successful application startup."""
    servers: list[tuple[Server, int | None]] = []
    if has_permission(user, Permission.INVENTORY):
        async with db_session.get_session_factory()() as session:
            statement = (
                sa.select(Server, latest_port_result())
                .options(selectinload(Server.groups), selectinload(Server.domains))
                .order_by(Server.ip_address)
            )
            servers = [
                (row[0], open_port_count(row[1]))
                for row in (await session.execute(statement)).all()
            ]
    return render_template(
        request,
        "dashboard.html",
        title="Dashboard",
        current="dashboard",
        current_user=user,
        context={
            "servers": servers,
            "port_warning_threshold": request.app.settings.open_ports_warning_threshold,
        },
    )


@inventory_router.get("/servers", response_class=HTMLResponse)
async def server_list(
    request: Request,
    user: InventoryUser,
    q: str = "",
    group: str = "",
    availability: str = "",
    provider: str = "",
) -> HTMLResponse:
    ssh_check = aliased(ServerCheck)
    port_check = aliased(ServerCheck)
    statement = (
        sa.select(Server, ssh_check, port_check, latest_port_result(), latest_package_update())
        .outerjoin_from(Server, ssh_check, ssh_check.id == latest_check_id("ssh"))
        .outerjoin_from(Server, port_check, port_check.id == latest_check_id("ports"))
        .options(
            selectinload(Server.groups),
            selectinload(Server.domains),
            selectinload(Server.tags),
            selectinload(Server.application_servers),
            load_only(ssh_check.status, ssh_check.started_at, ssh_check.finished_at),
        )
        .order_by(Server.ip_address)
    )
    if q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            sa.or_(
                Server.ip_address.ilike(pattern),
                Server.domains.any(ServerDomain.name.ilike(pattern)),
            )
        )
    if group:
        if not group.isdecimal():
            raise HTTPException(status_code=400, detail="Invalid group")
        group_id = int(group)
        statement = statement.where(
            ~Server.groups.any() if group_id == 0 else Server.groups.any(ServerGroup.id == group_id)
        )
    if provider:
        if not provider.isdecimal():
            raise HTTPException(status_code=400, detail="Invalid provider")
        statement = statement.where(Server.provider_id == int(provider))
    latest_status = (
        sa.select(ServerCheck.status)
        .where(
            ServerCheck.server_id == Server.id,
            ServerCheck.kind == "ssh",
            ServerCheck.status.not_in(tasks.PENDING),
        )
        .order_by(ServerCheck.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    if availability == "available":
        statement = statement.where(latest_status.in_(["succeeded", "partial"]))
    elif availability == "failed":
        statement = statement.where(latest_status == "failed")
    elif availability == "unknown":
        statement = statement.where(latest_status.is_(None))
    async with db_session.get_session_factory()() as session:
        rows = (await session.execute(statement)).all()
        groups = (await session.scalars(sa.select(ServerGroup).order_by(ServerGroup.name))).all()
        inventory_providers = (
            await session.scalars(sa.select(Provider).order_by(Provider.name))
        ).all()
        providers = (
            await provider_sync_rows(session)
            if has_permission(user, Permission.PROVIDER_SYNC)
            else []
        )
    servers: list[ServerListRow] = []
    scan_progress: dict[int, dict[str, Any]] = {}
    port_dates: dict[int, Any] = {}
    server_updates: dict[int, Any] = {}
    selected_tags = [value for value in request.query_params.getlist("tag") if value]
    available_tags: set[str] = set(selected_tags)
    for server, ssh, ports, last_port_result, automatic_update in rows:
        effective_provider_tags = (
            [tag.strip() for tag in server.provider_tags_override.split(",") if tag.strip()]
            if server.provider_tags_override is not None
            else (server.provider_data or {}).get("tags", [])
        )
        effective_tags = {tag.name for tag in server.tags} | set(effective_provider_tags)
        available_tags.update(effective_tags)
        if not set(selected_tags).issubset(effective_tags):
            continue
        server_updates[server.id] = update_status(
            server.last_updated_at, automatic_update, request.app.settings.update_warning_days
        )
        if ssh is not None:
            tasks.refresh_status(ssh)
        if ports is not None:
            tasks.refresh_status(ports)
            port_dates[server.id] = ports.finished_at or ports.started_at
            if ports.status in tasks.PENDING:
                scan_progress[server.id] = ports.result or {}
        tcp_status, udp_status = port_check_states(server, ports)
        servers.append(
            ServerListRow(
                server,
                ssh.status if ssh else "missing",
                tcp_status,
                udp_status,
                (ssh.finished_at or ssh.started_at) if ssh else None,
                open_port_count(last_port_result),
            )
        )
    servers.sort(
        key=lambda row: (
            min((group.name.casefold() for group in row.server.groups), default=""),
            (row.server.name or row.server.ssh_alias).casefold(),
            row.server.id,
        )
    )
    return render_template(
        request,
        "servers.html",
        title="Servers",
        current="servers",
        current_user=user,
        context={
            "servers": servers,
            "groups": groups,
            "inventory_providers": inventory_providers,
            "provider": provider,
            "selected_tags": selected_tags,
            "available_tags": sorted(available_tags),
            "port_dates": port_dates,
            "server_updates": server_updates,
            "scan_progress": scan_progress,
            "q": q,
            "group": group,
            "availability": availability,
            "port_warning_threshold": request.app.settings.open_ports_warning_threshold,
            "sync_providers": providers,
            "pending_statuses": tasks.PENDING,
        },
    )


@provider_sync_router.post("/providers/{provider_id}/sync")
async def sync_provider(request: Request, provider_id: int) -> RedirectResponse:
    form = await request.form()
    try:
        await tasks.enqueue_provider_sync(provider_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    query = urlencode(parse_qsl(str(form.get("return_query", "")), keep_blank_values=True))
    return RedirectResponse(f"/servers?{query}" if query else "/servers", status_code=303)


async def provider_sync_rows(
    session: AsyncSession,
) -> list[tuple[int, str, ProviderSyncRun | None]]:
    latest = (
        sa.select(ProviderSyncRun.id)
        .where(ProviderSyncRun.provider_id == Provider.id)
        .order_by(ProviderSyncRun.id.desc())
        .limit(1)
        .correlate(Provider)
        .scalar_subquery()
    )
    rows = (
        await session.execute(
            sa.select(Provider.id, Provider.name, ProviderSyncRun)
            .outerjoin(ProviderSyncRun, ProviderSyncRun.id == latest)
            .where(Provider.provider_type.in_(tasks.SUPPORTED_PROVIDERS))
            .order_by(Provider.name)
        )
    ).all()
    for _, _, run in rows:
        if run is not None:
            tasks.refresh_status(run)
    return [(provider_id, name, run) for provider_id, name, run in rows]


@provider_sync_router.get("/providers/sync/status")
async def provider_sync_status() -> dict[int, dict[str, Any]]:
    async with db_session.get_session_factory()() as session:
        return {
            provider_id: {"id": run.id, "status": run.status}
            for provider_id, _, run in await provider_sync_rows(session)
            if run is not None
        }


@inventory_router.get("/servers/{server_id}", response_class=HTMLResponse)
async def server_detail(request: Request, server_id: int, user: InventoryUser) -> HTMLResponse:
    async with db_session.get_session_factory()() as session:
        statement = (
            sa.select(Server)
            .where(Server.id == server_id)
            .options(
                selectinload(Server.groups),
                selectinload(Server.domains),
                selectinload(Server.application_servers),
                selectinload(Server.tags),
            )
        )
        server = (await session.scalars(statement)).first()
        checks = (
            await session.scalars(
                sa.select(ServerCheck)
                .where(ServerCheck.server_id == server_id)
                .order_by(ServerCheck.id.desc())
            )
        ).all()
        favorites = (
            await session.scalars(
                sa.select(FavoriteComponent).where(FavoriteComponent.server_id == server_id)
            )
        ).all()
    if server is None:
        raise HTTPException(status_code=404, detail="Server not found")
    for check in checks:
        tasks.refresh_status(check)
    sections: dict[str, Any] = {}
    section_dates: dict[str, Any] = {}
    kernel_updated_at = None
    for check in checks:
        if check.kind in ("ssh", "inventory") and check.result:
            for name, value in check.result.get("sections", {}).items():
                if name in {"kernel", "kernel_updated_at"}:
                    if not server.use_agent or check.result.get("agent_alias") != server.ssh_alias:
                        continue
                    if name == "kernel_updated_at" and value:
                        kernel_updated_at = max(kernel_updated_at or value, value)
                if name not in sections:
                    sections[name] = value
                    section_dates[name] = check.result.get("agent", {}).get(
                        "generated_at", check.finished_at
                    )
    favorite_keys = {(item.kind, item.name) for item in favorites}
    present_keys = {
        (kind, item["name"])
        for kind, section in (("package", "packages"), ("image", "images"))
        for item in sections.get(section, [])
    }
    missing_favorites = sorted(favorite_keys - present_keys)
    latest_ssh = next((item for item in checks if item.kind == "ssh"), None)
    droplet = (
        (server.provider_id, server.external_id)
        if server.provider.provider_type == ProviderType.DIGITALOCEAN and server.external_id
        else None
    )
    latest_inventory = next((item for item in checks if item.kind == "inventory"), None)
    ssh_connection = (
        (latest_ssh.result or {}).get("ssh_connection", {}) if latest_ssh is not None else {}
    )
    if ssh_connection.get("alias") != server.ssh_alias:
        ssh_connection = {}
    latest_scan = next((item for item in checks if item.kind == "ports"), None)
    automatic_update = max(
        (
            item.result["sections"]["packages_updated_at"]
            for item in checks
            if item.kind in ("ssh", "inventory")
            and item.result
            and (item.result.get("sections") or {}).get("packages_updated_at")
        ),
        default=None,
    )
    provider_tags = (
        [tag.strip() for tag in server.provider_tags_override.split(",") if tag.strip()]
        if server.provider_tags_override is not None
        else (server.provider_data or {}).get("tags", []) or []
    )
    completed_scans = [
        item for item in checks if item.kind == "ports" and item.status == "succeeded"
    ]
    successful_scan = next(
        (item for item in completed_scans if (item.result or {}).get("scanner") == SCANNER), None
    )
    return render_template(
        request,
        "server_detail.html",
        title=server.name or server.ssh_alias,
        current="servers",
        current_user=user,
        context={
            "server": server,
            "manual_update_now": datetime.now(MOSCOW).strftime("%Y-%m-%dT%H:%M"),
            "return_query": request.query_params.get("return_query", ""),
            "checks": checks[:20],
            "latest_ssh": latest_ssh,
            "monitoring": server_monitoring(
                checks, droplet=droplet, agent_alias=server.ssh_alias if server.use_agent else None
            ),
            "latest_inventory": latest_inventory,
            "kernel_updated_at": kernel_updated_at,
            "packages_updated_at": automatic_update,
            "ssh_connection": ssh_connection,
            "latest_scan": latest_scan,
            "server_tags": sorted({tag.name for tag in server.tags} | set(provider_tags)),
            "server_update": update_status(
                server.last_updated_at, automatic_update, request.app.settings.update_warning_days
            ),
            "successful_scan": successful_scan,
            "previous_scan_needs_confirmation": bool(completed_scans and not successful_scan),
            "port_scanner": SCANNER,
            "port_warning_threshold": request.app.settings.open_ports_warning_threshold,
            "sections": sections,
            "section_dates": section_dates,
            "favorites": favorite_keys,
            "missing_favorites": missing_favorites,
        },
    )


@inventory_router.get("/servers/{server_id}/ports/status")
async def port_scan_status(server_id: int) -> dict[str, Any]:
    check = await latest_server_check(server_id, "ports")
    result = check.result or {}
    open_ports = result.get("open_tcp_ports", []) if result.get("scanner") == SCANNER else []
    return {
        "status": check.status,
        "checked": result.get("checked", 0),
        "total": result.get("total", 65535),
        "open_tcp_ports": open_ports,
        "open_port_ranges": port_ranges(open_ports),
        "timed_out": result.get("timed_out", 0),
    }


@inventory_router.get("/servers/{server_id}/check/status")
async def ssh_check_status(server_id: int) -> dict[str, str]:
    check = await latest_server_check(server_id, "ssh")
    return {"status": check.status}


@inventory_router.get("/servers/{server_id}/events")
async def server_events(request: Request, server_id: int) -> Any:
    async with db_session.get_session_factory()() as session:
        if await session.get(Server, server_id) is None:
            raise HTTPException(status_code=404, detail="Server not found")
    return server_event_stream(request)


async def latest_server_check(server_id: int, kind: str) -> ServerCheck:
    async with db_session.get_session_factory()() as session:
        check = await session.scalar(
            sa.select(ServerCheck)
            .where(ServerCheck.server_id == server_id, ServerCheck.kind == kind)
            .order_by(ServerCheck.id.desc())
            .limit(1)
        )
        if check is None:
            raise HTTPException(status_code=404, detail="Check not found")
        tasks.refresh_status(check)
        return check


@checks_router.post("/servers/{server_id}/check")
async def check_server(request: Request, server_id: int) -> RedirectResponse:
    return await queue_check(request, server_id, "ssh")


@checks_router.post("/servers/{server_id}/inventory")
async def check_inventory(request: Request, server_id: int) -> RedirectResponse:
    return await queue_check(request, server_id, "inventory")


@favorites_router.post("/servers/{server_id}/favorites")
async def set_favorite(request: Request, server_id: int) -> RedirectResponse:
    form = await request.form()
    kind = str(form.get("kind", ""))
    name = str(form.get("name", ""))
    if kind not in {"package", "image"} or not name or len(name) > 512:
        raise HTTPException(status_code=400, detail="Invalid component")
    async with db_session.get_session_factory()() as session:
        async with session.begin():
            server = await session.scalar(
                sa.select(Server).where(Server.id == server_id).with_for_update(of=Server)
            )
            if server is None:
                raise HTTPException(status_code=404, detail="Server not found")
            existing = await session.scalar(
                sa.select(FavoriteComponent).where(
                    FavoriteComponent.server_id == server_id,
                    FavoriteComponent.kind == kind,
                    FavoriteComponent.name == name,
                )
            )
            if str(form.get("favorite")) == "1" and existing is None:
                section = "packages" if kind == "package" else "images"
                checks = (
                    await session.scalars(
                        sa.select(ServerCheck)
                        .where(
                            ServerCheck.server_id == server_id,
                            ServerCheck.kind.in_(("ssh", "inventory")),
                        )
                        .order_by(ServerCheck.id.desc())
                    )
                ).all()
                items: list[dict[str, Any]] = next(
                    (
                        check.result["sections"][section]
                        for check in checks
                        if check.result and section in check.result.get("sections", {})
                    ),
                    [],
                )
                if not any(item.get("name") == name for item in items):
                    raise HTTPException(
                        status_code=400, detail="Component is not in the server inventory"
                    )
                session.add(FavoriteComponent(server_id=server_id, kind=kind, name=name))
            elif str(form.get("favorite")) == "0" and existing is not None:
                await session.delete(existing)
    await notify_inventory()
    return detail_redirect(server_id, str(form.get("return_query", "")))


@favorites_router.post("/servers/{server_id}/manual-update")
async def set_manual_update(request: Request, server_id: int) -> RedirectResponse:
    form = await request.form()
    try:
        local = datetime.strptime(str(form.get("updated_at", "")), "%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Moscow date and time") from exc
    updated_at = local.replace(tzinfo=MOSCOW).astimezone(UTC).replace(tzinfo=None)
    async with db_session.get_session_factory()() as session, session.begin():
        server = await session.get(Server, server_id)
        if server is None:
            raise HTTPException(status_code=404, detail="Server not found")
        server.last_updated_at = updated_at
    await notify_inventory()
    return detail_redirect(server_id, str(form.get("return_query", "")))


@checks_router.post("/servers/{server_id}/ports")
async def check_ports(request: Request, server_id: int) -> RedirectResponse:
    return await queue_check(request, server_id, "ports")


async def queue_check(request: Request, server_id: int, kind: str) -> RedirectResponse:
    form = await request.form()
    try:
        await tasks.enqueue_server_check(server_id, kind)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return detail_redirect(server_id, str(form.get("return_query", "")))


def detail_redirect(server_id: int, return_query: str) -> RedirectResponse:
    query = f"?{urlencode({'return_query': return_query})}" if return_query else ""
    return RedirectResponse(f"/servers/{server_id}{query}", status_code=303)


router.include_router(public_router)
router.include_router(dashboard_router)
router.include_router(inventory_router)
router.include_router(checks_router)
router.include_router(favorites_router)
router.include_router(provider_sync_router)
