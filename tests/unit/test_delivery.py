from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from terricon_events_bot.application.notifications import (
    DigestEntry,
    DigestRenderer,
    EventButton,
    QuietHours,
    digest_entry_type,
)
from terricon_events_bot.application.notifications.changes import visible_changes
from terricon_events_bot.domain.enums import Locale, NotificationType
from terricon_events_bot.localization import LocalizationCatalog

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALMATY = ZoneInfo("Asia/Almaty")


def utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_quiet_hours_cross_midnight_and_release_at_almaty_nine() -> None:
    quiet = QuietHours(ALMATY, time(22), time(9))

    before = utc(2030, 1, 1, 16, 59)  # 21:59 Almaty
    evening = utc(2030, 1, 1, 17)  # 22:00 Almaty
    morning = utc(2030, 1, 2, 3, 59)  # 08:59 Almaty
    end = utc(2030, 1, 2, 4)  # 09:00 Almaty

    assert quiet.delivery_time(before) == before
    assert quiet.delivery_time(evening) == end
    assert quiet.delivery_time(morning) == end
    assert quiet.delivery_time(end) == end


def test_quiet_hours_reject_naive_clock_values() -> None:
    quiet = QuietHours(ALMATY, time(22), time(9))

    try:
        quiet.delivery_time(datetime(2030, 1, 1, 22))
    except ValueError as error:
        assert "timezone-aware" in str(error)
    else:  # pragma: no cover - assertion helper
        raise AssertionError("Naive datetime must be rejected")


def test_digest_renderer_splits_messages_and_keeps_delivery_mapping() -> None:
    renderer = DigestRenderer(
        LocalizationCatalog.load(PROJECT_ROOT / "locales"),
        timezone=ALMATY,
        text_limit=90,
    )
    entries = (
        DigestEntry(
            event_id=1,
            delivery_ids=(10, 11),
            notification_type=NotificationType.NEW_EVENT,
            title="A" * 60,
            starts_at=utc(2030, 1, 1, 3),
        ),
        DigestEntry(
            event_id=2,
            delivery_ids=(12,),
            notification_type=NotificationType.NEW_EVENT,
            title="B" * 60,
            starts_at=utc(2030, 1, 2, 3),
        ),
        DigestEntry(
            event_id=3,
            delivery_ids=(13,),
            notification_type=NotificationType.CANCELLATION,
            title="Cancelled",
            starts_at=utc(2030, 1, 3, 3),
        ),
    )

    chunks = renderer.render(entries, Locale.RU)

    assert len(chunks) == 3
    assert all(utf16_length(chunk.text) <= 90 for chunk in chunks)
    assert tuple(item for chunk in chunks for item in chunk.delivery_ids) == (10, 11, 12, 13)
    assert chunks[0].text.startswith("🆕 Новые мероприятия")
    assert chunks[-1].text.startswith("✏️ Важные изменения")
    assert "Событие отменено" in chunks[-1].text


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def test_digest_limit_counts_telegram_utf16_units_for_emoji_titles() -> None:
    renderer = DigestRenderer(
        LocalizationCatalog.load(PROJECT_ROOT / "locales"),
        timezone=ALMATY,
        text_limit=90,
    )
    entry = DigestEntry(
        event_id=1,
        delivery_ids=(10,),
        notification_type=NotificationType.NEW_EVENT,
        title="🎉" * 80,
        starts_at=utc(2030, 1, 1, 3),
    )

    (chunk,) = renderer.render((entry,), Locale.RU)

    assert len(chunk.text) <= 90 < utf16_length("🎉" * 80)
    assert utf16_length(chunk.text) <= 90
    chunk.text.encode("utf-8")  # raises on a surrogate pair cut in half


def test_digest_entries_link_to_registration_but_not_cancellations() -> None:
    renderer = DigestRenderer(
        LocalizationCatalog.load(PROJECT_ROOT / "locales"),
        timezone=ALMATY,
    )
    entries = (
        DigestEntry(
            event_id=1,
            delivery_ids=(10,),
            notification_type=NotificationType.NEW_EVENT,
            title="Meetup",
            starts_at=utc(2030, 1, 1, 3),
            url="https://share.kz/abc",
        ),
        DigestEntry(
            event_id=2,
            delivery_ids=(11,),
            notification_type=NotificationType.CANCELLATION,
            title="Cancelled",
            starts_at=utc(2030, 1, 2, 3),
            url="https://share.kz/old",
        ),
    )

    text = "\n".join(chunk.text for chunk in renderer.render(entries, Locale.RU))

    assert "• Meetup\n📅 01.01.2030 08:00\n🔗 https://share.kz/abc" in text
    assert "https://share.kz/old" not in text


def digest_entry(
    event_id: int, title: str, notification_type: NotificationType = NotificationType.NEW_EVENT
) -> DigestEntry:
    return DigestEntry(
        event_id=event_id,
        delivery_ids=(event_id * 10,),
        notification_type=notification_type,
        title=title,
        starts_at=utc(2030, 1, 1, 3),
        changes=(
            {"address": {"old": "A", "new": "B"}}
            if notification_type is not NotificationType.NEW_EVENT
            else {}
        ),
    )


def test_digest_offers_a_bot_button_for_each_event_that_still_has_a_card() -> None:
    renderer = DigestRenderer(LocalizationCatalog.load(PROJECT_ROOT / "locales"), timezone=ALMATY)

    (single, changes) = renderer.render(
        (
            digest_entry(1, "Meetup"),
            digest_entry(2, "Changed", NotificationType.IMPORTANT_CHANGE),
            digest_entry(5, "Cancelled", NotificationType.CANCELLATION),
        ),
        Locale.RU,
    )
    (several,) = renderer.render(
        (digest_entry(3, "Short"), digest_entry(4, "Very " * 20 + "long")), Locale.KZ
    )

    assert single.buttons == (EventButton(1, "📋 Открыть в боте"),)
    assert changes.buttons == (EventButton(2, "📋 Открыть в боте"),)
    assert [button.event_id for button in several.buttons] == [3, 4]
    assert several.buttons[0].label == "📋 Short"
    assert several.buttons[1].label.endswith("…")
    assert len(several.buttons[1].label) <= len("📋 ") + 40


NEW = NotificationType.NEW_EVENT
CHANGE = NotificationType.IMPORTANT_CHANGE
CANCEL = NotificationType.CANCELLATION
ADDRESS = {"address": {"old": "A", "new": "B"}}
GONE = {"is_available": {"old": True, "new": False}}
BACK = {"is_available": {"old": False, "new": True}}
NOW = utc(2030, 1, 10, 7)
DAY_START = utc(2030, 1, 9, 19)


@pytest.mark.parametrize(
    ("types", "changes", "available", "starts_at", "expected"),
    [
        ({NEW}, {}, True, NOW + timedelta(days=1), NEW),
        ({NEW, CANCEL, CHANGE}, {}, True, NOW + timedelta(days=1), NEW),
        ({NEW}, {}, True, DAY_START, NEW),
        ({NEW}, {}, True, DAY_START - timedelta(seconds=1), None),
        ({NEW, CANCEL}, {}, False, NOW + timedelta(days=1), None),
        ({CHANGE}, ADDRESS, True, NOW + timedelta(seconds=1), CHANGE),
        ({CHANGE}, ADDRESS, True, NOW, None),
        ({CHANGE}, BACK, True, NOW + timedelta(days=1), CHANGE),
        ({CANCEL, CHANGE}, {}, True, NOW + timedelta(days=1), None),
        ({CANCEL, CHANGE}, ADDRESS, True, NOW + timedelta(days=1), CHANGE),
        ({CANCEL}, GONE, True, NOW + timedelta(days=1), None),
        ({CANCEL}, GONE, False, NOW + timedelta(days=1), CANCEL),
        ({CANCEL, CHANGE}, {**ADDRESS, **GONE}, False, NOW + timedelta(days=1), CANCEL),
        ({CANCEL}, GONE, False, NOW, None),
        ({CHANGE}, ADDRESS, False, NOW + timedelta(days=1), None),
        ({CANCEL, CHANGE}, ADDRESS, False, NOW + timedelta(days=1), None),
    ],
)
def test_digest_entry_type_follows_the_current_state_of_the_event(
    types: set[NotificationType],
    changes: dict[str, dict[str, object]],
    available: bool,
    starts_at: datetime,
    expected: NotificationType | None,
) -> None:
    assert (
        digest_entry_type(
            types,
            changes,
            is_available=available,
            starts_at=starts_at,
            now=NOW,
            day_start=DAY_START,
        )
        is expected
    )


MOVED_TO = utc(2030, 11, 12, 10)


def change_text(
    changes: dict[str, dict[str, object]],
    locale: Locale = Locale.RU,
    *,
    starts_at: datetime = MOVED_TO,
) -> str:
    renderer = DigestRenderer(LocalizationCatalog.load(PROJECT_ROOT / "locales"), timezone=ALMATY)
    entry = DigestEntry(
        event_id=1,
        delivery_ids=(10,),
        notification_type=CHANGE,
        title="Meetup",
        starts_at=starts_at,
        url="https://share.kz/abc",
        changes=changes,
    )
    (chunk,) = renderer.render((entry,), locale)
    return chunk.text


def test_changed_date_shows_the_old_and_the_new_one_in_almaty_time() -> None:
    moved = change_text(
        {"starts_at": {"old": "2030-11-09T08:00:00+00:00", "new": "2030-11-12T10:00:00+00:00"}}
    )
    next_year = change_text(
        {"starts_at": {"old": "2030-12-31T18:30:00+00:00", "new": "2030-12-31T20:00:00+00:00"}},
        starts_at=utc(2030, 12, 31, 20),
    )

    assert "• Meetup\n📅 09.11 13:00 → 12.11 15:00\n🔗 https://share.kz/abc" in moved
    # The years differ in Almaty although both dates belong to 2030 in UTC.
    assert "📅 31.12.2030 23:30 → 01.01.2031 01:00" in next_year


def test_other_changes_keep_the_date_and_show_both_values() -> None:
    text = change_text(
        {
            "address": {"old": None, "new": "пр. Бухар Жырау 53"},
            "format": {"old": "online", "new": "offline"},
            "titles": {"old": {"ru": "Старое", "kz": "Same"}, "new": {"ru": "Новое", "kz": "Same"}},
            "registration_url": {"old": "https://old.example/", "new": "https://new.example/"},
        }
    )

    assert text.endswith(
        "• Meetup\n📅 12.11.2030 15:00\n"
        "💻 Формат: Онлайн → Офлайн\n"
        "📍 Адрес: не указан → пр. Бухар Жырау 53\n"
        "✏️ Название: Старое → Новое\n"
        "📝 Ссылка на регистрацию изменилась\n"
        "🔗 https://share.kz/abc"
    )
    assert "example" not in text


def test_event_that_came_back_is_named_available_again() -> None:
    text = change_text(
        {
            "is_available": {"old": False, "new": True},
            "state": {"old": "hidden", "new": "active"},
        }
    )

    assert "✅ Мероприятие снова доступно" in text


def test_long_old_and_new_values_leave_room_for_the_rest_of_the_message() -> None:
    text = change_text(
        {
            "address": {"old": "A" * 3000, "new": "B" * 3000},
            "titles": {"old": {"ru": "C" * 3000}, "new": {"ru": "D" * 3000}},
        }
    )

    assert utf16_length(text) <= 4000
    assert "A… → B" in text and "C… → D" in text
    assert text.endswith("https://share.kz/abc")


@pytest.mark.parametrize(
    ("old", "new", "locale", "expected"),
    [
        ({"ru": "A", "kz": "B"}, {"ru": "A2", "kz": "B"}, Locale.RU, ("A", "A2")),
        ({"ru": "A", "kz": "B"}, {"ru": "A2", "kz": "B"}, Locale.KZ, None),
        # Without an official text in the language of the user the other one is compared.
        ({"ru": "A"}, {"ru": "A2"}, Locale.KZ, ("A", "A2")),
        ({"ru": "A"}, {"ru": "A2", "kz": "B"}, Locale.KZ, ("A", "A2")),
        # A translation that appeared is not a new title.
        ({"ru": "A"}, {"ru": "A", "kz": "B"}, Locale.KZ, None),
        ({"ru": "A"}, {"kz": "B"}, Locale.RU, ("A", "B")),
        ({"ru": "A  b"}, {"ru": "A b"}, Locale.RU, None),
    ],
)
def test_title_change_is_the_one_visible_in_the_language_of_the_user(
    old: dict[str, str], new: dict[str, str], locale: Locale, expected: tuple[str, str] | None
) -> None:
    changes = visible_changes({"titles": {"old": old, "new": new}}, locale)

    assert changes.title == expected
    assert bool(changes) is (expected is not None)
