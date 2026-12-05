"""Authenticated inventory updates for browser sessions."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from itsdangerous import BadSignature, TimestampSigner
from redis.asyncio import Redis
from starlette.responses import StreamingResponse

from src.modules.auth.dependencies import WebSocketAccess
from src.modules.auth.permissions import Permission, has_permission
from src.modules.web.auth import get_current_web_user
from src.modules.web.csrf import _origin
from src.modules.web.events import CHANNEL
from src.settings import get_task_settings

router = APIRouter()
access = WebSocketAccess(Permission.INVENTORY)


def server_event_stream(request: Request) -> StreamingResponse:
    """Deliver inventory changes and revalidate the session while streaming."""
    settings = request.app.settings
    cookie = request.cookies.get(settings.web.session_cookie_name, "")
    signer = TimestampSigner(settings.app_secret_key.get_secret_value())

    async def events() -> AsyncIterator[str]:
        async with Redis.from_url(get_task_settings().redis_url.get_secret_value()) as redis:
            async with redis.pubsub() as pubsub:
                await pubsub.subscribe(CHANNEL)
                yield "data: changed\n\n"
                while not await request.is_disconnected():
                    try:
                        signer.unsign(cookie, max_age=settings.web.session_expiration_time)
                    except BadSignature:
                        yield "event: unauthorized\ndata: expired\n\n"
                        return
                    user = await get_current_web_user(request)
                    if user is None or not has_permission(user, Permission.INVENTORY):
                        yield "event: unauthorized\ndata: denied\n\n"
                        return
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=2)
                    if message and message["type"] == "message":
                        yield "data: changed\n\n"
                    else:
                        yield ": keepalive\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.websocket("/ws/inventory", dependencies=[Depends(access)])
async def inventory_events(websocket: WebSocket) -> None:
    parsed = urlsplit(str(websocket.url))
    expected = f"{'https' if parsed.scheme == 'wss' else 'http'}://{parsed.netloc}"
    if _origin(websocket.headers.get("origin", "")) != _origin(expected):
        await websocket.close(code=1008)
        return
    settings = websocket.app.settings
    cookie = websocket.cookies.get(settings.web.session_cookie_name, "")
    signer = TimestampSigner(settings.app_secret_key.get_secret_value())
    await websocket.accept()
    receiver = asyncio.create_task(websocket.receive())
    try:
        async with Redis.from_url(get_task_settings().redis_url.get_secret_value()) as redis:
            async with redis.pubsub() as pubsub:
                await pubsub.subscribe(CHANNEL)
                await websocket.send_text("changed")
                while True:
                    try:
                        signer.unsign(cookie, max_age=settings.web.session_expiration_time)
                    except BadSignature:
                        await websocket.close(code=1008)
                        return
                    user = await get_current_web_user(websocket)
                    if user is None or not has_permission(user, Permission.INVENTORY):
                        await websocket.close(code=1008)
                        return
                    if receiver.done():
                        return
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=2)
                    if message and message["type"] == "message":
                        await websocket.send_text("changed")
    except WebSocketDisconnect:
        pass
    finally:
        receiver.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await receiver
