"""Validate the v1 wire report and adapt it to Stellar's two existing check kinds."""

from datetime import UTC, datetime, timedelta
import re
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.modules.ssh import SSHError

RUNTIME = ("cpu", "load", "memory", "disk", "containers")
INVENTORY = ("os", "packages", "updates", "apt_checked", "package_updates", "images")
OPTIONAL = {"kernel", "kernel_updates"}
KERNEL_IMAGE = re.compile(r"linux-image-(?:unsigned-)?[0-9][a-zA-Z0-9.+~-]*")
REASONS = {
    "disabled": "Collector disabled on host",
    "timeout": "Collector timed out",
    "missing": "Required tool or file is missing",
    "denied": "Permission denied",
    "invalid": "Invalid collector output",
    "failed": "Collector failed",
}
Name = Annotated[str, Field(min_length=1, max_length=1024)]
Size = Annotated[int, Field(ge=0, le=2**63 - 1)]
Epoch = Annotated[int, Field(ge=0, le=253402214399)]


class WireModel(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )


class Component(WireModel):
    name: Name
    version: Name
    architecture: Name


class Image(WireModel):
    name: Name
    id: Name
    digests: list[Name]
    created: AwareDatetime
    size: Size


class Container(WireModel):
    name: Name
    image: Name
    ports: str
    uptime: str


class Load(WireModel):
    cpus: int = Field(gt=0)
    values: list[Annotated[float, Field(ge=0)]] = Field(min_length=3, max_length=3)


class Memory(WireModel):
    total: Size = Field(gt=0)
    available: Size


class Disk(Memory):
    used: Size


class Kernel(WireModel):
    release: Name
    build: Name
    architecture: Name
    reboot_requested: bool
    container_detected: bool


class Sections(WireModel):
    kernel: Kernel | None = None
    kernel_updates: Epoch | None = None
    os: dict[Literal["ID", "ID_LIKE", "PRETTY_NAME", "VERSION_ID"], str] | None = None
    packages: list[Component] | None = None
    updates: list[Component] | None = None
    apt_checked: Epoch | None = None
    package_updates: Epoch | None = None
    images: list[Image] | None = None
    cpu: float | None = Field(default=None, ge=0, le=100)
    load: Load | None = None
    memory: Memory | None = None
    disk: Disk | None = None
    containers: list[Container] | None = None


class Report(WireModel):
    schema_version: int = Field(ge=1, le=1)
    agent_version: Name
    hostname: Name
    generated_at: AwareDatetime
    age_seconds: Size
    ttl_seconds: int = Field(ge=1, le=86400)
    stale: bool
    sections: Sections
    errors: dict[str, Literal["disabled", "timeout", "missing", "denied", "invalid", "failed"]]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        keys = self.sections.model_fields_set
        if keys.intersection(self.errors) or keys.union(self.errors) - OPTIONAL != set(
            RUNTIME + INVENTORY
        ):
            raise ValueError("Each collector must supply exactly one outcome")
        for key in keys - {"apt_checked", "package_updates", "kernel_updates"}:
            if getattr(self.sections, key) is None:
                raise ValueError("Unexpected null section")
        for value in (self.sections.memory, self.sections.disk):
            if value and value.available > value.total:
                raise ValueError("Invalid available capacity")
        disk = self.sections.disk
        if disk and disk.used > disk.total:
            raise ValueError("Invalid disk usage")
        return self


def kernel_packages(
    items: list[Component] | None, *, candidates: bool
) -> list[dict[str, str]] | None:
    """Include image meta packages as upgrade hints, never as bootable images."""
    if items is None:
        return None
    result = []
    for item in items:
        name = item.name.partition(":")[0]
        if name.endswith(("-dbg", "-dbgsym")):
            continue
        if KERNEL_IMAGE.fullmatch(name) or (candidates and name.startswith("linux-image-")):
            result.append({"name": name, "version": item.version})
    return result


def parse_report(raw: str, *, runtime: bool) -> dict[str, Any]:
    received = datetime.now(UTC)
    try:
        if "\x00" in raw or "\\u0000" in raw:
            raise ValueError("NUL is not supported in database text")
        report = Report.model_validate_json(raw)
        generated = report.generated_at.astimezone(UTC)
        if generated.year < 1970 or generated > received + timedelta(minutes=2):
            raise ValueError("Invalid report time")
    except (ValidationError, ValueError, OverflowError) as exc:
        reason = "Invalid Stellar Agent report. Check schema v1 and host clock."
        raise SSHError(reason, safe_reason=reason) from exc

    requested = set(RUNTIME if runtime else INVENTORY) | OPTIONAL
    if "kernel" in report.sections.model_fields_set or "kernel" in report.errors:
        requested.add("package_updates")
    errors = {key: REASONS[code] for key, code in report.errors.items() if key in requested}
    sections = report.sections.model_dump(mode="json", include=set(requested), exclude_unset=True)
    if "kernel" in sections:
        sections["kernel"]["installed"] = kernel_packages(
            report.sections.packages, candidates=False
        )
        sections["kernel"]["candidates"] = kernel_packages(report.sections.updates, candidates=True)
    for key, field in (
        ("apt_checked", "apt_checked_at"),
        ("package_updates", "packages_updated_at"),
        ("kernel_updates", "kernel_updated_at"),
    ):
        if key in sections:
            stamp = sections.pop(key)
            sections[field] = (
                datetime.fromtimestamp(stamp, UTC).isoformat() if stamp is not None else None
            )
            if key == "apt_checked":
                sections["apt_checked_unavailable"] = stamp is None
    metadata = report.model_dump(mode="json", exclude={"sections", "errors"})
    metadata["received_at"] = received.isoformat()
    # Ignore small positive clock skew when ordering provider and SSH samples.
    sampled = min(generated, received).isoformat()
    metadata["generated_at"] = sampled
    if (
        report.stale
        or max(report.age_seconds, (received - generated).total_seconds()) >= report.ttl_seconds
    ):
        metadata["stale"] = True
        errors["agent"] = "Agent returned a stale report"
    result: dict[str, Any] = {
        "available": True,
        "sections": sections,
        "errors": errors,
        "agent": metadata,
    }
    if runtime:
        result["ssh_checked_at"] = received.isoformat()
        result["ssh_sampled_at"] = {
            key: sampled for key in ("cpu", "memory", "disk") if key in sections
        }
    else:
        updates = sections.pop("updates", None)
        if "packages" in sections:
            candidates = {
                (item["name"], item["architecture"]): item["version"] for item in updates or []
            }
            for package in sections["packages"]:
                candidate_key = (package["name"].split(":", 1)[0], package["architecture"])
                package["candidate"] = candidates.get(candidate_key)
            sections["updates_known"] = updates is not None
    return result
