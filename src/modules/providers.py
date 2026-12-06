"""Read-only provider adapters and normalized server snapshots."""

from dataclasses import dataclass
from enum import StrEnum
from ipaddress import ip_address
from typing import Any
import re

import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

import httpx

from src.db.models import Provider, Server


class ProviderType(StrEnum):
    MANUAL = "manual"
    SELECTEL_VDS = "selectel_vds"
    SELECTEL_CLOUD = "selectel_cloud"
    DIGITALOCEAN = "digitalocean"


@dataclass(frozen=True)
class ProviderServer:
    external_id: str
    name: str
    status: str
    ip_address: str | None
    tags: tuple[str, ...]
    metadata: dict[str, Any]

    def __post_init__(self) -> None:
        if not self.external_id or not self.name or not self.status:
            raise ValueError("Provider returned incomplete server data")
        if self.ip_address:
            object.__setattr__(self, "ip_address", str(ip_address(self.ip_address)))


def encrypt_token(token: str, key: str) -> str:
    return Fernet(key.encode()).encrypt(token.encode()).decode()


def decrypt_token(token: str, key: str) -> str:
    try:
        return Fernet(key.encode()).decrypt(token.encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise ValueError("Provider token could not be decrypted") from exc


async def apply_snapshot(
    session: AsyncSession, provider: Provider, snapshots: list[ProviderServer]
) -> tuple[int, int]:
    """Upsert by provider ID, linking unbound inventory entries by IP."""
    imported = conflicts = 0
    ids = [item.external_id for item in snapshots]
    if len(set(ids)) != len(ids):
        raise ValueError("Provider returned duplicate server IDs")
    for item in snapshots:
        server = await session.scalar(
            sa.select(Server)
            .where(Server.provider_id == provider.id, Server.external_id == item.external_id)
            .with_for_update(of=Server)
        )
        if server is None and item.ip_address:
            server = await session.scalar(
                sa.select(Server)
                .where(Server.ip_address == item.ip_address)
                .with_for_update(of=Server)
            )
            if server is not None and (
                server.external_id is not None
                or (
                    server.provider_id != provider.id
                    and server.provider.provider_type != ProviderType.MANUAL.value
                )
            ):
                conflicts += 1
                continue
            if server is not None:
                server.provider_id = provider.id
        if server is None:
            alias = (
                re.sub(r"[^A-Za-z0-9._-]+", "-", item.name).strip("-._")
                or f"server-{item.external_id}"
            )
            server = Server(
                provider_id=provider.id,
                ip_address=item.ip_address,
                ssh_alias=alias[:255],
                name=alias[:255],
                external_id=item.external_id,
            )
            session.add(server)
        else:
            previous = server.provider_data or {}
            if (
                server.external_id is not None
                and server.ip_address == previous.get("ip_address")
                and item.ip_address != server.ip_address
            ):
                existing = (
                    await session.scalar(
                        sa.select(Server.id).where(
                            Server.ip_address == item.ip_address, Server.id != server.id
                        )
                    )
                    if item.ip_address
                    else None
                )
                if existing is None:
                    server.ip_address = item.ip_address
                else:
                    conflicts += 1
                    continue
            server.external_id = item.external_id
        server.provider_data = {
            "name": item.name,
            "status": item.status,
            "ip_address": item.ip_address,
            "tags": list(item.tags),
            "metadata": item.metadata,
        }
        imported += 1
    return imported, conflicts


async def fetch_servers(provider_type: ProviderType, token: str) -> list[ProviderServer]:
    """Fetch complete snapshots before committing any changes to the inventory."""
    async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
        if provider_type == ProviderType.SELECTEL_VDS:
            headers = {"X-Token": token}
            response = await client.get("https://api.vscale.io/v1/scalets", headers=headers)
            response.raise_for_status()
            tag_response = await client.get(
                "https://api.vscale.io/v1/scalets/tags", headers=headers
            )
            tag_response.raise_for_status()
            tags: dict[int, list[str]] = {}
            for item in tag_response.json():
                for server_id in item["scalets"]:
                    tags.setdefault(server_id, []).append(item["name"])
            return [
                ProviderServer(
                    external_id=str(item["ctid"]),
                    name=item["name"],
                    status=item["status"],
                    ip_address=(item.get("public_address") or {}).get("address"),
                    tags=tuple(sorted(tags.get(item["ctid"], []))),
                    metadata={
                        key: item.get(key)
                        for key in (
                            "location",
                            "rplan",
                            "active",
                            "locked",
                            "hostname",
                            "made_from",
                            "private_address",
                        )
                    },
                )
                for item in response.json()
            ]
        if provider_type == ProviderType.DIGITALOCEAN:
            servers: list[ProviderServer] = []
            for kind in ("droplets", "gpus"):
                page = 1
                while True:
                    if page > 1000:
                        raise ValueError("Provider pagination limit exceeded")
                    response = await client.get(
                        "https://api.digitalocean.com/v2/droplets",
                        headers={"Authorization": f"Bearer {token}"},
                        params={"page": page, "per_page": 200, "type": kind},
                    )
                    response.raise_for_status()
                    data = response.json()
                    for item in data["droplets"]:
                        networks = item.get("networks", {})
                        addresses = networks.get("v4", []) + networks.get("v6", [])
                        address = next(
                            (net["ip_address"] for net in addresses if net["type"] == "public"),
                            None,
                        )
                        servers.append(
                            ProviderServer(
                                external_id=str(item["id"]),
                                name=item["name"],
                                status=item["status"],
                                ip_address=address,
                                tags=tuple(item.get("tags", [])),
                                metadata={
                                    key: item.get(key)
                                    for key in (
                                        "region",
                                        "size_slug",
                                        "vcpus",
                                        "memory",
                                        "disk",
                                        "image",
                                        "networks",
                                    )
                                },
                            )
                        )
                    if not data.get("links", {}).get("pages", {}).get("next"):
                        break
                    page += 1
            return servers
        raise ValueError("Import is not available for this provider type")
