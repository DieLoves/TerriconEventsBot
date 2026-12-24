"""Requests of one synchronization cycle."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol

from terricon_events_bot.domain.enums import Locale, SourceTheme, SyncRunStatus, SyncSource
from terricon_events_bot.infrastructure.terricon.client import (
    EndpointPayload,
    TerriconRequestError,
)


class TerriconSource(Protocol):
    async def fetch_stage(self, locale: Locale) -> EndpointPayload: ...

    async def fetch_detailed(self, locale: Locale, theme: SourceTheme) -> EndpointPayload: ...


@dataclass(frozen=True, slots=True)
class EndpointOutcome:
    source: SyncSource
    locale: Locale
    theme: SourceTheme | None
    payload: EndpointPayload | None
    error_code: str | None
    attempts: int

    @property
    def succeeded(self) -> bool:
        return self.payload is not None

    @property
    def records_seen(self) -> int:
        if self.payload is None:
            return 0
        return len(self.payload.events) + self.payload.invalid_records

    @property
    def key(self) -> str:
        if self.theme is None:
            return f"{self.source.value}:{self.locale.value}"
        return f"{self.locale.value}:{self.theme.value}"


@dataclass(frozen=True, slots=True)
class Cycle:
    """Requests of one cycle: ``data`` feeds the catalog, ``attempted`` the audit."""

    source: SyncSource
    data: tuple[EndpointOutcome, ...]
    attempted: tuple[EndpointOutcome, ...]

    @property
    def payloads(self) -> tuple[EndpointPayload, ...]:
        return tuple(outcome.payload for outcome in self.data if outcome.payload is not None)

    @property
    def successful_endpoints(self) -> int:
        return len(self.payloads)

    @property
    def failed_endpoints(self) -> int:
        return len(self.data) - self.successful_endpoints

    @property
    def records_seen(self) -> int:
        return sum(outcome.records_seen for outcome in self.data)

    @property
    def status(self) -> SyncRunStatus:
        if not self.failed_endpoints:
            return SyncRunStatus.SUCCEEDED
        return SyncRunStatus.PARTIAL if self.successful_endpoints else SyncRunStatus.FAILED

    @property
    def observed_source_ids(self) -> set[int]:
        """Every ID the source listed, including records that could not be parsed."""
        return {source_id for payload in self.payloads for source_id in payload.observed_source_ids}


async def fetch_cycle(source: TerriconSource, logger: logging.Logger) -> Cycle:
    """eventsByStage is primary; getAllEvents replaces it for the whole cycle."""
    stage = tuple(
        await asyncio.gather(*(_fetch_stage_endpoint(source, locale, logger) for locale in Locale))
    )
    if all(outcome.succeeded for outcome in stage):
        return Cycle(SyncSource.STAGE, stage, stage)
    legacy = tuple(
        await asyncio.gather(
            *(
                _fetch_endpoint(source, locale, theme, logger)
                for locale in Locale
                for theme in SourceTheme
            )
        )
    )
    return Cycle(SyncSource.LEGACY, legacy, stage + legacy)


async def _fetch_stage_endpoint(
    source: TerriconSource, locale: Locale, logger: logging.Logger
) -> EndpointOutcome:
    try:
        payload = await source.fetch_stage(locale)
    except TerriconRequestError as error:
        logger.warning(
            "Terricon eventsByStage failed after retries",
            extra={
                "attempts": error.attempts,
                "error_code": error.code,
                "locale": locale.value,
            },
        )
        return EndpointOutcome(SyncSource.STAGE, locale, None, None, error.code, error.attempts)
    except Exception as error:
        logger.exception(
            "Unexpected Terricon eventsByStage failure",
            extra={"error_code": type(error).__name__, "locale": locale.value},
        )
        return EndpointOutcome(SyncSource.STAGE, locale, None, None, "unexpected_error", 1)
    return EndpointOutcome(SyncSource.STAGE, locale, None, payload, None, payload.attempts)


async def _fetch_endpoint(
    source: TerriconSource, locale: Locale, theme: SourceTheme, logger: logging.Logger
) -> EndpointOutcome:
    try:
        payload = await source.fetch_detailed(locale, theme)
    except TerriconRequestError as error:
        logger.warning(
            "Terricon endpoint failed after retries",
            extra={
                "attempts": error.attempts,
                "error_code": error.code,
                "locale": locale.value,
                "source_theme": theme.value,
            },
        )
        return EndpointOutcome(SyncSource.LEGACY, locale, theme, None, error.code, error.attempts)
    except Exception as error:
        logger.exception(
            "Unexpected Terricon endpoint failure",
            extra={
                "error_code": type(error).__name__,
                "locale": locale.value,
                "source_theme": theme.value,
            },
        )
        return EndpointOutcome(SyncSource.LEGACY, locale, theme, None, "unexpected_error", 1)
    return EndpointOutcome(SyncSource.LEGACY, locale, theme, payload, None, payload.attempts)
