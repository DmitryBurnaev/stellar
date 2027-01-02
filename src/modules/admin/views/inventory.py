"""SQLAdmin views for the server inventory."""

from ipaddress import ip_address
from typing import Any

from starlette.requests import Request
from wtforms import PasswordField, SelectField
from wtforms.validators import IPAddress, Optional, Regexp

from src.db.models import (
    Application,
    ApplicationServer,
    Provider,
    Server,
    ServerDomain,
    ServerGroup,
    Tag,
)
from src.modules.admin.views.base import BaseModelView
from src.modules.admin.fields import MoscowDateTimeField
from src.modules.auth.permissions import Permission
from src.modules.providers import ProviderType, encrypt_token
from src.utils import admin_get_link


class ProviderAdminView(BaseModelView, model=Provider):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-cloud"
    column_list = (Provider.id, Provider.name, Provider.provider_type, Provider.description)
    column_details_exclude_list = (Provider.encrypted_token,)
    form_columns = (
        Provider.name,
        Provider.description,
        Provider.provider_type,
        Provider.encrypted_token,
    )
    form_overrides = {"provider_type": SelectField, "encrypted_token": PasswordField}
    form_args = {
        "provider_type": {
            "choices": [(kind.value, kind.name.replace("_", " ").title()) for kind in ProviderType]
        },
        "encrypted_token": {
            "label": "API token (leave empty to keep current token)",
            "validators": [Optional()],
        },
    }

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        provider_type = ProviderType(data["provider_type"])
        token = data.pop("encrypted_token", None)
        if not is_created and provider_type != model.provider_type and not token:
            data["encrypted_token"] = None
        if token:
            key = request.app.state.settings.provider_encryption_key
            if key is None:
                raise ValueError("Set PROVIDER_ENCRYPTION_KEY before saving a provider token")
            try:
                data["encrypted_token"] = encrypt_token(token, key.get_secret_value())
            except ValueError as exc:
                raise ValueError("PROVIDER_ENCRYPTION_KEY is invalid") from exc


class ApplicationAdminView(BaseModelView, model=Application):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-box"
    column_list = (Application.id, Application.name, Application.description)
    form_columns = (Application.name, Application.description)


class ServerGroupAdminView(BaseModelView, model=ServerGroup):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-layer-group"
    column_list = (ServerGroup.id, ServerGroup.name, ServerGroup.description)
    form_columns = (ServerGroup.name, ServerGroup.description, ServerGroup.servers)


class TagAdminView(BaseModelView, model=Tag):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-tags"
    column_list = (Tag.id, Tag.name)
    form_columns = (Tag.name, Tag.servers)


class ServerAdminView(BaseModelView, model=Server):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-server"
    column_formatters = {Server.name: lambda model, _: admin_get_link(model)}
    column_labels = {
        Server.ip_address: "IP address",
        Server.scan_address: "External scan address",
        Server.ssh_alias: "SSH alias",
        Server.use_agent: "Use Stellar Agent",
        Server.os_name: "Operating system",
        Server.os_version: "OS version",
        Server.last_updated_at: "Last manual update (МСК)",
    }
    form_args = {
        "ip_address": {"validators": [Optional(), IPAddress(ipv4=True, ipv6=True)]},
        "scan_address": {"validators": [Optional(), IPAddress(ipv4=True, ipv6=True)]},
        "ssh_alias": {"validators": [Regexp(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")]},
        "last_updated_at": {"render_kw": {"placeholder": "21 фев 2026 10:21"}},
    }
    form_overrides = {"last_updated_at": MoscowDateTimeField}
    column_list = (
        Server.name,
        Server.ip_address,
        Server.provider,
        Server.os_name,
        Server.os_version,
    )
    form_columns = (
        Server.ip_address,
        Server.name,
        Server.scan_address,
        Server.ssh_alias,
        Server.use_agent,
        Server.provider,
        Server.os_name,
        Server.os_version,
        Server.last_updated_at,
        Server.provider_name_override,
        Server.provider_status_override,
        Server.provider_tags_override,
        Server.provider_metadata_override,
        Server.groups,
        Server.tags,
    )

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        if not data.get("name") and is_created:
            data["name"] = data.get("ssh_alias")
        overrides = data.get("provider_metadata_override")
        if overrides is not None and not isinstance(overrides, dict):
            raise ValueError("Provider metadata override must be a JSON object")
        data["ip_address"] = str(ip_address(data["ip_address"])) if data.get("ip_address") else None
        model.ip_address = data["ip_address"]
        if data.get("scan_address"):
            data["scan_address"] = str(ip_address(data["scan_address"]))


class ApplicationServerAdminView(BaseModelView, model=ApplicationServer):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-link"
    column_list = (ApplicationServer.server, ApplicationServer.application, ApplicationServer.url)
    form_columns = (ApplicationServer.server, ApplicationServer.application, ApplicationServer.url)
    form_args = {"url": {"validators": [Optional(), Regexp(r"^https?://[^\s]+$")]}}

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        if not is_created and data.get("url") != model.url:
            data["available"] = None
            data["checked_at"] = None


class ServerDomainAdminView(BaseModelView, model=ServerDomain):
    required_permission = Permission.INVENTORY_ADMIN
    icon = "fa-solid fa-globe"
    form_args = {
        "name": {
            "validators": [
                Regexp(
                    r"(?i)^(?=.{1,253}[.]?$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?[.])*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?[.]?$"
                )
            ]
        }
    }
    column_list = (ServerDomain.id, ServerDomain.name, ServerDomain.server)
    form_columns = (ServerDomain.server, ServerDomain.name)

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        data["name"] = data["name"].lower().rstrip(".")
