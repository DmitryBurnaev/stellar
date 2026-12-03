"""Generate credentials for a new or existing Stellar configuration."""

import fcntl
from io import StringIO
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import dotenv_values

ENV_FILE_PATH = Path(".env")
ENV_TEMPLATE_PATH = Path(".env.template")
PROVIDER_KEY = "PROVIDER_ENCRYPTION_KEY"


def main() -> None:
    fd = os.open(ENV_FILE_PATH, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8", newline="") as config:
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = config.read()
        if current and PROVIDER_KEY in dotenv_values(stream=StringIO(current), interpolate=False):
            print(f"{PROVIDER_KEY} is already defined in {ENV_FILE_PATH}.")
            return
        if os.fstat(fd).st_mode & 0o077:
            raise SystemExit(
                f"Restrict access to {ENV_FILE_PATH} with chmod 600 before adding secrets"
            )

        provider_line = f"{PROVIDER_KEY}={Fernet.generate_key().decode()}\n"
        if current:
            config.seek(0, os.SEEK_END)
            separator = "" if current.endswith("\n") else "\n"
            config.write(separator + provider_line)
            print(f"Added {PROVIDER_KEY} to {ENV_FILE_PATH}.")
        else:
            template = ENV_TEMPLATE_PATH.read_text(encoding="utf-8")
            lines = (
                f"DB_PASSWORD={secrets.token_urlsafe(24)}",
                f"ADMIN_PASSWORD={secrets.token_urlsafe(24)}",
                f"APP_SECRET_KEY={secrets.token_urlsafe(48)}",
            )
            config.write(template.rstrip() + "\n\n" + "\n".join(lines) + "\n" + provider_line)
            print(f"Created {ENV_FILE_PATH} with generated credentials.")


if __name__ == "__main__":
    main()
