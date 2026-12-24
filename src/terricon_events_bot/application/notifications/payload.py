"""Content of a notification batch as stored in ``NotificationOutbox.payload``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from terricon_events_bot.application.notifications.digest import (
    TELEGRAM_TEXT_LIMIT,
    DigestChunk,
)
from terricon_events_bot.application.notifications.gateway import EventButton
from terricon_events_bot.domain.enums import Locale

# Payload of a batch whose digest has not been assembled yet. An assembled payload has no
# such key, like the ready batches queued before digests were assembled at sending.
UNASSEMBLED = {"version": 1, "assembled": False}


def is_unassembled(payload: Mapping[str, Any]) -> bool:
    return payload.get("assembled") is False


def digest_payload(locale: Locale, chunks: Sequence[DigestChunk]) -> dict[str, Any]:
    return {
        "version": 1,
        "locale": locale.value,
        "chunks": [
            {
                "text": chunk.text,
                "delivery_ids": list(chunk.delivery_ids),
                "buttons": [[button.event_id, button.label] for button in chunk.buttons],
            }
            for chunk in chunks
        ],
    }


def payload_chunks(payload: Mapping[str, Any]) -> tuple[DigestChunk, ...]:
    if payload.get("version") != 1 or not isinstance(payload.get("chunks"), list):
        raise ValueError("Unsupported outbox payload")
    chunks: list[DigestChunk] = []
    for raw in payload["chunks"]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid outbox chunk")
        text = raw.get("text")
        delivery_ids = raw.get("delivery_ids")
        if (
            not isinstance(text, str)
            or not text
            or len(text) > TELEGRAM_TEXT_LIMIT
            or not isinstance(delivery_ids, list)
            or not delivery_ids
            or any(not isinstance(item, int) or isinstance(item, bool) for item in delivery_ids)
        ):
            raise ValueError("Invalid outbox chunk")
        # Payloads queued before buttons existed have no "buttons" key.
        buttons = raw.get("buttons", [])
        if not isinstance(buttons, list) or any(
            not isinstance(button, list)
            or len(button) != 2
            or not isinstance(button[0], int)
            or isinstance(button[0], bool)
            or not isinstance(button[1], str)
            or not button[1]
            for button in buttons
        ):
            raise ValueError("Invalid outbox chunk")
        chunks.append(
            DigestChunk(
                text=text,
                delivery_ids=tuple(delivery_ids),
                buttons=tuple(EventButton(event_id, label) for event_id, label in buttons),
            )
        )
    if not chunks:
        raise ValueError("Empty outbox payload")
    return tuple(chunks)
