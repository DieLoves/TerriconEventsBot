from datetime import time
from decimal import Decimal

import pytest
from pydantic import ValidationError

from terricon_events_bot.config import Settings
from terricon_events_bot.domain.enums import AccessMode


def valid_values() -> dict[str, object]:
    return {
        "BASE_URL": "https://api.example.test/events",
        "TELEGRAM_BOT_TOKEN": "123456:abcdefghijklmnopqrstuvwxyzABCDE12345678",
        "GROQ_API_KEY": "groq-secret",
        "DATABASE_URL": "postgresql+asyncpg://user:pass@db/events",
        "ADMIN_TELEGRAM_IDS": "100001, 100002",
        "ACCESS_MODE": "allowlist",
        "ALLOWED_TELEGRAM_IDS": "100003",
    }


def test_settings_parse_ids_defaults_and_aliases() -> None:
    values = valid_values()
    values.pop("TELEGRAM_BOT_TOKEN")
    values["BOT_TOKEN"] = "654321:abcdefghijklmnopqrstuvwxyzABCDE12345678"

    settings = Settings(_env_file=None, **values)

    assert settings.admin_telegram_ids == frozenset({100001, 100002})
    assert settings.allowed_telegram_ids == frozenset({100003})
    assert settings.access_mode is AccessMode.ALLOWLIST
    assert settings.quiet_hours_start == time(22)
    assert settings.events_page_size == 5
    assert settings.sync_interval_hours == 2
    assert settings.groq_input_price_per_million_usd == Decimal("0")
    assert settings.groq_output_price_per_million_usd == Decimal("0")
    assert settings.groq_timeout_seconds == 30
    assert (
        settings.telegram_bot_token.get_secret_value()
        == "654321:abcdefghijklmnopqrstuvwxyzABCDE12345678"
    )
    assert settings.resolved_admin_chat_id == 100001


def test_explicit_admin_chat_id_can_be_a_group() -> None:
    values = valid_values()
    values["ADMIN_CHAT_ID"] = "-1001234567890"

    settings = Settings(_env_file=None, **values)

    assert settings.resolved_admin_chat_id == -1001234567890


@pytest.mark.parametrize("missing", ["TELEGRAM_BOT_TOKEN", "GROQ_API_KEY", "DATABASE_URL"])
def test_required_secrets_and_database_are_validated(missing: str) -> None:
    values = valid_values()
    values.pop(missing)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_allowlist_requires_allowed_ids() -> None:
    values = valid_values()
    values["ALLOWED_TELEGRAM_IDS"] = ""

    with pytest.raises(ValidationError, match="ALLOWED_TELEGRAM_IDS"):
        Settings(_env_file=None, **values)


def test_public_mode_does_not_require_allowlist() -> None:
    values = valid_values()
    values["ACCESS_MODE"] = "public"
    values["ALLOWED_TELEGRAM_IDS"] = ""

    settings = Settings(_env_file=None, **values)

    assert settings.access_mode is AccessMode.PUBLIC


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SYNC_INTERVAL_HOURS", "0"),
        ("SYNC_MAX_RETRIES", "11"),
        ("EVENTS_PAGE_SIZE", "0"),
        ("FEEDBACK_RETENTION_DAYS", "0"),
        ("GROQ_INPUT_PRICE_PER_MILLION_USD", "-0.01"),
        ("GROQ_OUTPUT_PRICE_PER_MILLION_USD", "-0.01"),
        ("GROQ_MONTHLY_BUDGET_USD", "NaN"),
        ("GROQ_INPUT_PRICE_PER_MILLION_USD", "Infinity"),
        ("GROQ_TIMEOUT_SECONDS", "0"),
        ("GROQ_TIMEOUT_SECONDS", "NaN"),
        ("GROQ_MODEL", "   "),
        ("GROQ_MODEL", "x" * 129),
        ("ADMIN_TELEGRAM_IDS", "not-an-id"),
        ("TELEGRAM_BOT_TOKEN", "not-a-telegram-token"),
        ("DATABASE_URL", "sqlite:///events.db"),
        ("DATABASE_URL", "postgresql+asyncpg://user:secret@db:not-a-port/events"),
        ("APP_TIMEZONE", "Mars/Olympus"),
        ("LOG_LEVEL", "VERBOSE"),
    ],
)
def test_invalid_configuration_is_rejected(name: str, value: str) -> None:
    values = valid_values()
    values[name] = value

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_secret_representation_does_not_reveal_values() -> None:
    settings = Settings(_env_file=None, **valid_values())

    representation = repr(settings)

    assert "abcdefghijklmnopqrstuvwxyzABCDE12345678" not in representation
    assert "groq-secret" not in representation
    assert "user:pass" not in representation
    assert "100001" not in representation
    assert "100003" not in representation


def test_shared_groq_quotas_have_conservative_defaults_and_validate():
    settings = Settings(_env_file=None, **valid_values())
    assert (settings.groq_rpm, settings.groq_rpd, settings.groq_tpm, settings.groq_tpd) == (
        24,
        800,
        6400,
        160000,
    )
    assert settings.groq_quota_scope == "groq:default"


@pytest.mark.parametrize(
    ("name", "value"),
    [("GROQ_RPM", 0), ("GROQ_TPM", -1), ("GROQ_RPD", 0), ("GROQ_TPD", 0), ("GROQ_QUOTA_SCOPE", "")],
)
def test_invalid_quotas_are_rejected(name, value):
    values = valid_values()
    values[name] = value
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)
