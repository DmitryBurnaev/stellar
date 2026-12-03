from pathlib import Path
import stat

import pytest
from cryptography.fernet import Fernet

from src.modules.cli import generate_secrets


def test_generate_configuration_privately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    template = tmp_path / "template"
    config = tmp_path / "generated"
    template.write_text("DB_NAME=stellar\n")
    monkeypatch.setattr(generate_secrets, "ENV_TEMPLATE_PATH", template)
    monkeypatch.setattr(generate_secrets, "ENV_FILE_PATH", config)

    generate_secrets.main()

    values = dict(line.split("=", 1) for line in config.read_text().splitlines() if line)
    assert values.pop("DB_NAME") == "stellar"
    assert set(values) == {
        "DB_PASSWORD",
        "ADMIN_PASSWORD",
        "APP_SECRET_KEY",
        "PROVIDER_ENCRYPTION_KEY",
    }
    assert len(set(values.values())) == 4
    output = capsys.readouterr().out
    assert all(len(value) >= 32 and value not in output for value in values.values())
    assert stat.S_IMODE(config.stat().st_mode) == 0o600

    before = config.read_bytes()
    generate_secrets.main()
    assert config.read_bytes() == before


def test_make_secrets_adds_only_the_missing_provider_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".env"
    original = b"# Existing configuration\r\nAPP_SECRET_KEY=existing-signing-key"
    config.write_bytes(original)
    config.chmod(0o600)
    monkeypatch.setattr(generate_secrets, "ENV_FILE_PATH", config)
    monkeypatch.setattr(generate_secrets, "ENV_TEMPLATE_PATH", tmp_path / "absent")

    generate_secrets.main()

    updated = config.read_bytes()
    prefix = original + b"\nPROVIDER_ENCRYPTION_KEY="
    assert updated.startswith(prefix)
    key = updated[len(prefix) :].strip()
    assert Fernet(key).decrypt(Fernet(key).encrypt(b"test-token")) == b"test-token"
    assert key.decode() not in capsys.readouterr().out
    generate_secrets.main()
    assert config.read_bytes() == updated


def test_make_secrets_requires_private_permissions_before_adding_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".env"
    original = "APP_SECRET_KEY=existing-signing-key\n"
    config.write_text(original)
    config.chmod(0o644)
    monkeypatch.setattr(generate_secrets, "ENV_FILE_PATH", config)

    with pytest.raises(SystemExit, match="chmod 600"):
        generate_secrets.main()

    assert config.read_text() == original
