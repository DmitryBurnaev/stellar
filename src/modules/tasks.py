"""Taskiq jobs for server checks and provider inventory sync."""

import asyncio
from datetime import timedelta
import logging
import logging.config
from typing import Any

import httpx
import sqlalchemy as sa
from taskiq import TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from src.db import session as db_session
from src.db.diagnostics import failure_details
from src.db.models import ApplicationServer, Provider, ProviderSyncRun, Server, ServerCheck
from src.modules.port_scanner import PORTS, SCANNER, scan_tcp_ports, scan_udp_ports
from src.modules.providers import ProviderType, apply_snapshot, decrypt_token, fetch_servers
from src.modules.server_checks import collect_server
from src.modules.digitalocean_monitoring import fetch_droplet_telemetry
from src.modules.ssh import SSHError, resolve_ssh_connection
from src.modules.web.events import notify_inventory
from src.settings import get_app_settings, get_task_settings
from src.utils import utcnow

settings = get_task_settings()
broker = RedisStreamBroker(
    settings.redis_url.get_secret_value(),
    queue_name=settings.queue_name,
    consumer_group_name=settings.consumer_group_name,
    consumer_id=settings.consumer_id,
    xread_count=settings.xread_count,
    maxlen=settings.maxlen,
    idle_timeout=settings.idle_timeout_ms,
    unacknowledged_lock_timeout=settings.unacknowledged_lock_timeout_seconds,
    socket_connect_timeout=settings.socket_connect_timeout_seconds,
    socket_timeout=settings.socket_timeout_seconds,
)
scheduler = TaskiqScheduler(broker, [LabelScheduleSource(broker)])
logger = logging.getLogger(__name__)
PENDING = {"queued", "running"}
SUPPORTED_PROVIDERS = (ProviderType.SELECTEL_VDS, ProviderType.DIGITALOCEAN)
QUEUE_ERROR = "The task could not be sent to the worker. Check Redis and try again."


def refresh_status(job: ServerCheck | ProviderSyncRun) -> None:
    """Present expired attempts as failed, even if a worker disappeared."""
    limit = (
        settings.execution_timeout_seconds + settings.completion_grace_seconds
        if job.status == "running"
        else settings.queue_timeout_seconds
    )
    deadline = job.started_at + timedelta(seconds=limit)
    if job.status in PENDING and utcnow() >= deadline:
        job.status = "failed"
        job.error = "The worker did not finish this task in time. Try again."
        job.finished_at = deadline


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def start_worker(_: TaskiqState) -> None:
    logging.config.dictConfig(get_app_settings().log.dict_config_any)
    await db_session.initialize_database()


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def stop_worker(_: TaskiqState) -> None:
    await db_session.close_database()


@broker.task
async def run_server_check(check_id: int) -> None:
    async with db_session.get_session_factory()() as session, session.begin():
        check = await session.get(ServerCheck, check_id, with_for_update=True)
        if check is None or check.status != "queued":
            return
        refresh_status(check)
        if check.status != "queued":
            return
        server = await session.get(Server, check.server_id)
        if server is None:
            return
        kind, alias, use_agent = check.kind, server.ssh_alias, server.use_agent
        provider_id, external_id = server.provider_id, server.external_id
        provider_type = server.provider.provider_type
        encrypted_provider_token = server.provider.encrypted_token
        address = (check.result or {}).get("address")
        check.status, check.started_at = "running", utcnow()

    # nosemgrep: useless-inner-function -- callback captures the current check ID.
    async def progress(checked: int, total: int, open_ports: list[int], timed_out: int) -> None:
        async with db_session.get_session_factory()() as session, session.begin():
            check = await session.get(ServerCheck, check_id)
            if check is not None and check.status == "running":
                check.result = {
                    **(check.result or {}),
                    "scanner": SCANNER,
                    "checked": checked,
                    "total": total,
                    "open_tcp_ports": open_ports,
                    "timed_out": timed_out,
                }
        await notify_inventory()

    await notify_inventory()
    if kind == "ssh":
        await check_applications(check_id, server.id)
    status, error, result = "succeeded", None, None
    try:
        async with asyncio.timeout(settings.execution_timeout_seconds):
            if kind == "ports" and isinstance(address, str):
                tcp: dict[str, Any] | BaseException
                udp: dict[str, Any] | BaseException
                tcp, udp = await asyncio.gather(
                    scan_tcp_ports(address, progress=progress),
                    scan_udp_ports(address),
                    return_exceptions=True,
                )
                if isinstance(tcp, BaseException):
                    raise tcp
                result = tcp
                if isinstance(udp, BaseException):
                    logger.warning(
                        "UDP scan failed: check_id=%s details=%s", check_id, failure_details(udp)
                    )
                    result["udp_error"] = (
                        "UDP scan failed. Check network connectivity and worker logs."
                    )
                else:
                    result["udp"] = udp
            elif kind in ("ssh", "inventory"):
                app_settings = get_app_settings()
                if kind == "ssh" and provider_type == ProviderType.DIGITALOCEAN and external_id:
                    telemetry: dict[str, Any]
                    if not encrypted_provider_token or not app_settings.provider_encryption_key:
                        telemetry = {
                            "errors": {
                                "credentials": "Configure the DigitalOcean provider token and encryption key."
                            }
                        }
                    else:
                        try:
                            token = decrypt_token(
                                encrypted_provider_token,
                                app_settings.provider_encryption_key.get_secret_value(),
                            )
                            telemetry = await fetch_droplet_telemetry(external_id, token)
                            if telemetry.get("errors"):
                                logger.warning(
                                    "DigitalOcean telemetry incomplete: check_id=%s errors=%s",
                                    check_id,
                                    telemetry["errors"],
                                )
                        except (ValueError, OSError) as exc:
                            logger.warning(
                                "DigitalOcean telemetry failed: check_id=%s details=%s",
                                check_id,
                                failure_details(exc),
                            )
                            telemetry = {
                                "errors": {
                                    "provider": "DigitalOcean telemetry could not be collected. Check provider settings."
                                }
                            }
                    result = {
                        "provider_telemetry": {
                            **telemetry,
                            "provider_id": provider_id,
                            "external_id": external_id,
                        }
                    }
                if app_settings.ssh_config_file is not None:
                    try:
                        connection = await resolve_ssh_connection(
                            alias, app_settings.ssh_config_file, app_settings.ssh_connect_timeout
                        )
                        result = {**(result or {}), "ssh_connection": connection}
                    except (OSError, TimeoutError, SSHError) as exc:
                        logger.warning(
                            "SSH configuration lookup failed: check_id=%s details=%s",
                            check_id,
                            failure_details(exc),
                        )
                if use_agent:
                    result = {**(result or {}), "agent_alias": alias}
                collected = await collect_server(
                    alias, app_settings, runtime=kind == "ssh", use_agent=use_agent
                )
                result = {**(result or {}), **collected}
                if result["errors"]:
                    status = "partial"
            else:
                raise ValueError("Invalid server check")
    except Exception as exc:
        status = "failed"
        if kind == "ports":
            error = "TCP scan failed; check network connectivity and application logs"
        elif isinstance(exc, SSHError):
            error = exc.safe_reason or "SSH check failed; check the worker logs."
        elif (
            isinstance(exc, ValueError)
            and str(exc) == "SSH configuration and known hosts files are required"
        ):
            error = str(exc)
        elif isinstance(exc, TimeoutError):
            error = "SSH check timed out"
        else:
            error = "SSH program or configuration could not be accessed"
        logger.warning(
            "Server check failed: check_id=%s reason=%s details=%s",
            check_id,
            error,
            failure_details(exc),
        )
    async with db_session.get_session_factory()() as session, session.begin():
        check = await session.get(ServerCheck, check_id, with_for_update=True)
        if check is not None and check.status == "running":
            check.status, check.error, check.finished_at = status, error, utcnow()
            if result is not None:
                if "provider_telemetry" in result:
                    current_server = await session.get(Server, check.server_id)
                    if (
                        current_server is None
                        or current_server.provider_id != provider_id
                        or current_server.external_id != external_id
                        or current_server.provider.provider_type != provider_type
                        or current_server.provider.encrypted_token != encrypted_provider_token
                    ):
                        result.pop("provider_telemetry", None)
                check.result = result
    await notify_inventory()


async def check_applications(check_id: int, server_id: int) -> None:
    async with db_session.get_session_factory()() as session:
        deployments = (
            await session.execute(
                sa.select(ApplicationServer.id, ApplicationServer.url).where(
                    ApplicationServer.server_id == server_id, ApplicationServer.url.is_not(None)
                )
            )
        ).all()

    # nosemgrep: useless-inner-function -- callback captures the current server ID.
    async def probe(client: httpx.AsyncClient, deployment_id: int, url: str) -> None:
        available = await application_available(client, url)
        async with db_session.get_session_factory()() as session, session.begin():
            await session.execute(
                sa.update(ApplicationServer)
                .where(
                    ApplicationServer.id == deployment_id,
                    ApplicationServer.server_id == server_id,
                    ApplicationServer.url == url,
                )
                .values(available=available, checked_at=utcnow())
            )

    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True, trust_env=False) as client:
            await asyncio.gather(
                *(probe(client, item.id, item.url) for item in deployments if item.url)
            )
    except Exception as exc:
        logger.warning(
            "Application checks failed: check_id=%s details=%s", check_id, failure_details(exc)
        )
    await notify_inventory()


async def application_available(client: httpx.AsyncClient, url: str) -> bool:
    try:
        async with client.stream("GET", url) as response:
            return response.status_code < 400
    except (httpx.HTTPError, ValueError):
        return False


@broker.task
async def run_provider_sync(run_id: int) -> None:
    async with db_session.get_session_factory()() as session, session.begin():
        run = await session.get(ProviderSyncRun, run_id, with_for_update=True)
        if run is None or run.status != "queued":
            return
        refresh_status(run)
        if run.status != "queued":
            return
        provider_id = run.provider_id
        provider = await session.get(Provider, provider_id)
        if provider is None:
            return
        encrypted, kind = provider.encrypted_token, provider.provider_type
        run.status, run.started_at = "running", utcnow()

    await notify_inventory()
    error = "Provider synchronization failed. Check the provider settings and application logs."
    try:
        key = get_app_settings().provider_encryption_key
        if not encrypted or not key:
            error = "Configure the provider token and encryption key before synchronizing."
            raise ValueError("Missing provider configuration")
        async with asyncio.timeout(settings.execution_timeout_seconds):
            snapshots = await fetch_servers(
                ProviderType(kind), decrypt_token(encrypted, key.get_secret_value())
            )
            async with db_session.get_session_factory()() as session, session.begin():
                # Different provider imports can try to claim the same inventory IP.
                await session.execute(
                    sa.select(
                        sa.func.pg_advisory_xact_lock(sa.func.hashtext("stellar:provider-snapshot"))
                    )
                )
                provider = await session.get(Provider, provider_id, with_for_update=True)
                run = await session.get(ProviderSyncRun, run_id, with_for_update=True)
                if provider is None or run is None or run.status != "running":
                    return
                if provider.encrypted_token != encrypted or provider.provider_type != kind:
                    error = "Provider settings changed during synchronization. Try again."
                    raise ValueError("Provider configuration changed")
                run.imported, run.conflicts = await apply_snapshot(session, provider, snapshots)
                run.status, run.finished_at = "succeeded", utcnow()
    except Exception as exc:
        logger.warning("Provider sync failed: run_id=%s details=%s", run_id, failure_details(exc))
        async with db_session.get_session_factory()() as session, session.begin():
            run = await session.get(ProviderSyncRun, run_id, with_for_update=True)
            if run is not None and run.status == "running":
                run.status, run.error, run.finished_at = "failed", error, utcnow()
    await notify_inventory()


async def enqueue_server_check(server_id: int, kind: str) -> None:
    async with db_session.get_session_factory()() as session, session.begin():
        server = await session.get(Server, server_id, with_for_update={"of": Server})
        if server is None:
            raise LookupError("Server not found")
        address = server.scan_address or server.ip_address
        if kind == "ports" and not address:
            raise ValueError("Server has no scan address")
        previous = await session.scalar(
            sa.select(ServerCheck)
            .where(ServerCheck.server_id == server_id, ServerCheck.kind == kind)
            .order_by(ServerCheck.id.desc())
            .limit(1)
            .with_for_update()
        )
        if previous is not None:
            refresh_status(previous)
            if previous.status in PENDING:
                return
        result: dict[str, Any] | None = None
        if kind == "ports":
            result = {"source": "local", "address": address, "checked": 0, "total": len(PORTS)}
        job = ServerCheck(server_id=server_id, kind=kind, status="queued", result=result)
        session.add(job)
        await session.flush()
    try:
        await asyncio.wait_for(
            run_server_check.kiq(job.id), timeout=settings.dispatch_timeout_seconds
        )
    except Exception as exc:
        await mark_publish_failure(ServerCheck, job.id, exc)
    await notify_inventory()


async def enqueue_provider_sync(provider_id: int) -> None:
    async with db_session.get_session_factory()() as session, session.begin():
        provider = await session.get(Provider, provider_id, with_for_update=True)
        if provider is None:
            raise LookupError("Provider not found")
        if provider.provider_type not in SUPPORTED_PROVIDERS:
            raise ValueError("This provider does not support synchronization")
        previous = await session.scalar(
            sa.select(ProviderSyncRun)
            .where(ProviderSyncRun.provider_id == provider_id)
            .order_by(ProviderSyncRun.id.desc())
            .limit(1)
            .with_for_update()
        )
        if previous is not None:
            refresh_status(previous)
            if previous.status in PENDING:
                return
        job = ProviderSyncRun(provider_id=provider_id, status="queued")
        session.add(job)
        await session.flush()
    try:
        await asyncio.wait_for(
            run_provider_sync.kiq(job.id), timeout=settings.dispatch_timeout_seconds
        )
    except Exception as exc:
        await mark_publish_failure(ProviderSyncRun, job.id, exc)
    await notify_inventory()


async def mark_publish_failure(
    model: type[ServerCheck] | type[ProviderSyncRun], job_id: int, exc: Exception
) -> None:
    logger.warning(
        "Task dispatch failed: job=%s id=%s details=%s",
        model.__name__,
        job_id,
        failure_details(exc),
    )
    async with db_session.get_session_factory()() as session, session.begin():
        await session.execute(
            sa.update(model)
            .where(model.id == job_id, model.status == "queued")
            .values(status="failed", error=QUEUE_ERROR, finished_at=utcnow())
        )


@broker.task(
    schedule=(
        [{"cron": settings.provider_sync_cron, "cron_offset": settings.provider_sync_timezone}]
        if settings.provider_sync_cron
        else []
    )
)
async def schedule_provider_sync() -> None:
    """Enqueue one tracked sync for each configured provider."""
    async with db_session.get_session_factory()() as session:
        provider_ids = (
            await session.scalars(
                sa.select(Provider.id).where(
                    Provider.provider_type.in_(SUPPORTED_PROVIDERS),
                    Provider.encrypted_token.is_not(None),
                )
            )
        ).all()
    for provider_id in provider_ids:
        try:
            await enqueue_provider_sync(provider_id)
        except (LookupError, ValueError):
            # The provider was removed or changed while the schedule was dispatched.
            continue


@broker.task(
    schedule=(
        [{"cron": settings.runtime_check_cron, "cron_offset": settings.server_check_timezone}]
        if settings.runtime_check_cron
        else []
    )
)
async def schedule_runtime_checks() -> None:
    await schedule_server_checks("ssh")


@broker.task(
    schedule=(
        [{"cron": settings.inventory_check_cron, "cron_offset": settings.server_check_timezone}]
        if settings.inventory_check_cron
        else []
    )
)
async def schedule_inventory_checks() -> None:
    await schedule_server_checks("inventory")


async def schedule_server_checks(kind: str) -> None:
    async with db_session.get_session_factory()() as session:
        server_ids = (await session.scalars(sa.select(Server.id))).all()
    for server_id in server_ids:
        try:
            await enqueue_server_check(server_id, kind)
        except LookupError:
            continue
