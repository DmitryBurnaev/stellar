from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.settings.utils import prepare_settings


class TaskSettings(BaseSettings):
    """Configuration shared by the web process, Taskiq worker and scheduler."""

    model_config = SettingsConfigDict(
        env_prefix="TASKIQ_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    redis_url: SecretStr = Field(
        default=SecretStr("redis://127.0.0.1:6379/0"), validation_alias="REDIS_URL"
    )
    provider_sync_cron: str = Field(default="", validation_alias="PROVIDER_SYNC_CRON")
    provider_sync_timezone: str = "Europe/Moscow"
    runtime_check_cron: str = "*/30 * * * *"
    inventory_check_cron: str = "0 3 * * *"
    server_check_timezone: str = "Europe/Moscow"

    queue_name: str = Field(default="stellar:tasks", min_length=1)
    consumer_group_name: str = Field(default="stellar", min_length=1)
    consumer_id: str = "0"
    xread_count: int = Field(default=1, gt=0)
    maxlen: int = Field(default=10_000, gt=0)
    idle_timeout_ms: int = Field(default=900_000, gt=0)
    unacknowledged_lock_timeout_seconds: int = Field(default=10, gt=0)
    socket_connect_timeout_seconds: float = Field(default=3, gt=0)
    socket_timeout_seconds: float | None = Field(default=None, gt=0)

    dispatch_timeout_seconds: float = Field(default=5, gt=0)
    execution_timeout_seconds: float = Field(default=710, gt=0)
    completion_grace_seconds: float = Field(default=10, ge=0)
    queue_timeout_seconds: float = Field(default=7200, gt=0)

    port_scan_concurrency: int = Field(default=256, gt=0)
    port_scan_connect_timeout_seconds: float = Field(default=0.75, gt=0)
    port_scan_read_timeout_seconds: float = Field(default=0.5, gt=0)
    udp_scan_timeout_seconds: float = Field(default=1, gt=0)


@lru_cache
def get_task_settings() -> TaskSettings:
    return prepare_settings(TaskSettings)
