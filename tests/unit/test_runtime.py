import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from aiogram.exceptions import ClientDecodeError
from sqlalchemy.exc import SQLAlchemyError

from terricon_events_bot.composition import Foundation
from terricon_events_bot.config import Settings
from terricon_events_bot.domain.enums import SyncTrigger
from terricon_events_bot.infrastructure.logging import JsonFormatter
from terricon_events_bot.runtime import RuntimeJobs, _load_runtime_settings, build_scheduler


def settings() -> Settings:
    return Settings(
        _env_file=None,
        BASE_URL="https://api.example.test/events",
        TELEGRAM_BOT_TOKEN="123456:abcdefghijklmnopqrstuvwxyzABCDE12345678",
        GROQ_API_KEY="groq-secret",
        DATABASE_URL="postgresql+asyncpg://user:pass@db/events",
        ADMIN_TELEGRAM_IDS="100001",
        ACCESS_MODE="allowlist",
        ALLOWED_TELEGRAM_IDS="100001",
    )


def test_scheduler_registers_all_runtime_jobs_without_starting_external_io() -> None:
    jobs = RuntimeJobs(
        cast(Foundation, Mock()),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, Mock()),
    )

    scheduler = build_scheduler(settings(), jobs)

    assert {job.id for job in scheduler.get_jobs()} == {
        "admin_alerts",
        "broadcasts",
        "classification",
        "feedback_cleanup",
        "heartbeat",
        "notifications",
        "sync",
    }


@pytest.mark.asyncio
async def test_runtime_job_routes_database_failures_to_direct_alert() -> None:
    foundation = Mock()
    foundation.sync_service.run = AsyncMock(side_effect=SQLAlchemyError("database unavailable"))
    runtime_alerts = Mock()
    runtime_alerts.failed = AsyncMock(return_value=False)
    jobs = RuntimeJobs(
        cast(Foundation, foundation),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, runtime_alerts),
    )

    await jobs.sync()

    runtime_alerts.failed.assert_awaited_once_with("postgresql/sync", "SQLAlchemyError")


@pytest.mark.asyncio
async def test_due_reminders_are_queued_and_sent_in_the_same_run() -> None:
    steps: list[str] = []

    def step(name: str) -> AsyncMock:
        return AsyncMock(side_effect=lambda: steps.append(name))

    foundation = Mock()
    foundation.outbox_service.materialize = step("digests")
    foundation.reminder_service.enqueue_due = step("reminders")
    foundation.delivery_worker.run_batch = step("delivery")
    jobs = RuntimeJobs(
        cast(Foundation, foundation), cast(Any, Mock()), cast(Any, Mock()), cast(Any, Mock())
    )

    await jobs.notifications()

    assert sorted(steps[:2]) == ["digests", "reminders"]
    assert steps[2:] == ["delivery"]


@pytest.mark.asyncio
async def test_failed_job_does_not_log_the_message_from_an_undecodable_answer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "private broadcast text"

    async def send(*_: object) -> None:
        try:
            raise ValueError(f"unexpected field in {secret}")
        except ValueError as error:
            raise ClientDecodeError(
                "Failed to deserialize object", error, {"result": {"text": secret}}
            ) from error

    foundation = Mock()
    foundation.job_coordinator.run = AsyncMock(side_effect=send)
    runtime_alerts = Mock()
    runtime_alerts.failed = AsyncMock(return_value=False)
    jobs = RuntimeJobs(
        cast(Foundation, foundation),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, runtime_alerts),
    )

    await jobs.broadcasts()

    (record,) = [item for item in caplog.records if item.getMessage() == "Scheduled job failed"]
    logged = json.loads(JsonFormatter().format(record))
    assert secret not in json.dumps(logged, ensure_ascii=False)
    assert logged["error_code"] == "ClientDecodeError"
    assert logged["cause_types"] == ["ValueError"]
    assert "in send" in logged["traceback"]
    runtime_alerts.failed.assert_awaited_once_with("broadcasts", "ClientDecodeError")


@pytest.mark.asyncio
async def test_runtime_marks_only_the_first_sync_as_startup() -> None:
    foundation = Mock()
    foundation.sync_service.run = AsyncMock(return_value=object())
    runtime_alerts = Mock()
    jobs = RuntimeJobs(
        cast(Foundation, foundation),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, runtime_alerts),
    )

    await jobs.sync()
    await jobs.sync()

    assert foundation.sync_service.run.await_args_list[0].args == (SyncTrigger.STARTUP,)
    assert foundation.sync_service.run.await_args_list[1].args == (SyncTrigger.SCHEDULED,)


def test_docker_runtime_files_are_present() -> None:
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")

    assert (root / "Dockerfile").is_file()
    assert (root / "compose.yaml").is_file()
    assert (root / ".dockerignore").is_file()
    assert "python -m pip uninstall --yes pip" in dockerfile


def test_migration_container_receives_only_database_environment() -> None:
    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "compose.yaml").read_text(encoding="utf-8"))

    migrate = compose["services"]["migrate"]
    app = compose["services"]["app"]
    assert "env_file" not in migrate
    assert set(migrate["environment"]) == {"DATABASE_URL"}
    assert app["env_file"] == ".env"
    assert app["stop_grace_period"] == "360s"
    for service in (migrate, app):
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert service["tmpfs"] == ["/tmp:rw,noexec,nosuid,size=64m"]  # noqa: S108


def test_runtime_configuration_error_does_not_print_secret_values(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "must-not-be-printed"

    def invalid_settings() -> Settings:
        return Settings(
            _env_file=None,
            BASE_URL="not-a-url",
            TELEGRAM_BOT_TOKEN=secret,
            GROQ_API_KEY=secret,
            DATABASE_URL="not-a-database-url",
            ADMIN_TELEGRAM_IDS="100001",
            ACCESS_MODE="allowlist",
            ALLOWED_TELEGRAM_IDS="100001",
        )

    monkeypatch.setattr("terricon_events_bot.runtime.load_settings", invalid_settings)

    with pytest.raises(SystemExit) as caught:
        _load_runtime_settings()

    assert caught.value.code == 2
    assert secret not in capsys.readouterr().err


def heartbeat_jobs(heartbeat: AsyncMock, heartbeat_file: Path | None) -> RuntimeJobs:
    operations = Mock()
    operations.heartbeat = heartbeat
    runtime_alerts = Mock()
    runtime_alerts.failed = AsyncMock(return_value=False)
    return RuntimeJobs(
        cast(Foundation, Mock()),
        cast(Any, operations),
        cast(Any, Mock()),
        cast(Any, runtime_alerts),
        heartbeat_file=heartbeat_file,
    )


@pytest.mark.asyncio
async def test_heartbeat_refreshes_file_only_after_database_write(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "heartbeat"

    async def write_to_database(*, details: dict[str, object]) -> None:
        assert not heartbeat_file.exists()

    await heartbeat_jobs(AsyncMock(side_effect=write_to_database), heartbeat_file).heartbeat()

    assert heartbeat_file.exists()


@pytest.mark.asyncio
async def test_heartbeat_updates_age_of_an_existing_file(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "heartbeat"
    heartbeat_file.touch()
    os.utime(heartbeat_file, (1, 1))

    await heartbeat_jobs(AsyncMock(), heartbeat_file).heartbeat()

    assert time.time() - heartbeat_file.stat().st_mtime < 60


@pytest.mark.asyncio
async def test_failed_heartbeat_leaves_file_stale(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "heartbeat"
    heartbeat_file.touch()
    os.utime(heartbeat_file, (1, 1))

    await heartbeat_jobs(
        AsyncMock(side_effect=SQLAlchemyError("database unavailable")), heartbeat_file
    ).heartbeat()

    assert heartbeat_file.stat().st_mtime == 1


@pytest.mark.asyncio
async def test_heartbeat_works_without_a_file() -> None:
    heartbeat = AsyncMock()

    await heartbeat_jobs(heartbeat, None).heartbeat()

    heartbeat.assert_awaited_once()


@pytest.mark.parametrize(
    ("age_seconds", "expected"),
    [(0, 0), (60, 0), (120, 1), (None, 1)],
)
def test_container_healthcheck_checks_heartbeat_age_without_python(
    tmp_path: Path, age_seconds: int | None, expected: int
) -> None:
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^HEALTHCHECK .*\\\n\s+CMD (?P<command>.+)$", dockerfile, re.MULTILINE)
    assert match is not None
    command = match["command"]
    assert "python" not in command
    assert "terricon-healthcheck" not in command
    assert re.search(r"HEARTBEAT_FILE=/tmp/\S+", dockerfile)
    heartbeat_file = tmp_path / "heartbeat"
    if age_seconds is not None:
        heartbeat_file.touch()
        modified = time.time() - age_seconds
        os.utime(heartbeat_file, (modified, modified))

    completed = subprocess.run(
        ["/bin/sh", "-c", command],
        env={"PATH": os.environ["PATH"], "HEARTBEAT_FILE": str(heartbeat_file)},
        check=False,
    )

    assert completed.returncode == expected


def test_postgres_healthchecks_ignore_the_socket_only_initialization_server() -> None:
    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "compose.yaml").read_text(encoding="utf-8"))
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))

    assert "-h 127.0.0.1" in compose["services"]["db"]["healthcheck"]["test"][1]
    assert "-h 127.0.0.1" in workflow["jobs"]["checks"]["services"]["postgres"]["options"]
