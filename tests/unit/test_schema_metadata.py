from alembic.config import Config
from alembic.script import ScriptDirectory

from terricon_events_bot.infrastructure import models
from terricon_events_bot.infrastructure.database import Base

_ = models

EXPECTED_TABLES = {
    "ai_quota_reservations",
    "ai_quota_states",
    "admin_alerts",
    "app_heartbeats",
    "beta_allowlist",
    "broadcast_deliveries",
    "broadcast_localizations",
    "broadcasts",
    "domain_changes",
    "event_attendance",
    "event_categories",
    "event_classifications",
    "event_localizations",
    "events",
    "feedback_messages",
    "feedback_tickets",
    "fsm_states",
    "notification_deliveries",
    "notification_outbox",
    "openai_usage",
    "subscription_categories",
    "subscription_settings",
    "sync_endpoint_states",
    "sync_run_endpoints",
    "sync_runs",
    "sync_state",
    "users",
}


def test_metadata_contains_complete_stage_two_schema() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_critical_indexes_are_declared() -> None:
    index_names = {index.name for table in Base.metadata.tables.values() for index in table.indexes}

    assert {
        "ix_events_starts_at",
        "ix_events_available_starts_at",
        "ix_event_categories_category_event_id",
        "ix_notification_outbox_pending_available",
        "ix_notification_outbox_claimable",
        "ix_notification_outbox_active_user_id",
        "uq_notification_outbox_active_batch_key",
        "uq_notification_outbox_reminder_key",
        "ix_notification_deliveries_outbox_id_status",
        "ix_notification_deliveries_unbundled_user_id_id",
        "ix_domain_changes_unmaterialized",
        "ix_broadcast_deliveries_claimable",
        "ix_broadcast_deliveries_active_user_id",
        "ix_feedback_tickets_open_updated_at",
        "ix_feedback_tickets_closed_at",
        "ix_broadcasts_unfinished_updated_at",
        "ix_broadcasts_pending_report",
    } <= index_names


def test_delivery_idempotency_constraint_has_required_dimensions() -> None:
    table = Base.metadata.tables["notification_deliveries"]
    unique_column_sets = {
        tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }

    assert ("user_id", "event_id", "event_revision", "notification_type") in unique_column_sets


def test_subscription_mode_is_enforced_by_composite_foreign_key() -> None:
    table = Base.metadata.tables["subscription_categories"]
    foreign_keys = {
        tuple(element.parent.name for element in constraint.elements): tuple(
            element.target_fullname for element in constraint.elements
        )
        for constraint in table.foreign_key_constraints
    }

    assert foreign_keys[("user_id", "subscribe_all")] == (
        "subscription_settings.user_id",
        "subscription_settings.subscribe_all",
    )


def test_alembic_history_is_linear_and_has_expected_head() -> None:
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    revisions = list(scripts.walk_revisions(base="base", head="heads"))

    assert scripts.get_heads() == ["0022_event_search"]
    assert [revision.revision for revision in reversed(revisions)] == [
        "0001_core",
        "0002_sync_subscriptions",
        "0003_notification_delivery",
        "0004_feedback_broadcasts",
        "0005_operations",
        "0006_localized_details_url",
        "0007_openai_cost_precision",
        "0008_stage6_delivery_state",
        "0009_stage7_broadcast_state",
        "0010_hardening_queue_state",
        "0011_groq_shared_quota",
        "0012_hybrid_source",
        "0013_default_subscriptions",
        "0014_mass_missing",
        "0015_active_batch_key",
        "0016_skipped_delivery",
        "0017_broadcast_locale",
        "0018_hidden_at",
        "0019_menu_photo",
        "0020_event_attendance",
        "0021_reminder_key",
        "0022_event_search",
    ]


def test_details_url_belongs_to_event_localization() -> None:
    events = Base.metadata.tables["events"]
    localizations = Base.metadata.tables["event_localizations"]

    assert "details_url" not in events.c
    assert "details_url" in localizations.c


def test_broadcast_schema_tracks_restart_and_final_report_progress() -> None:
    broadcasts = Base.metadata.tables["broadcasts"]
    deliveries = Base.metadata.tables["broadcast_deliveries"]

    assert "report_sent_at" in broadcasts.c
    assert "report_locked_at" in broadcasts.c
    assert "locked_at" in deliveries.c
    assert "telegram_message_ids" in deliveries.c
    assert "locale" in deliveries.c
