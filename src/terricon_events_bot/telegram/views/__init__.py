from terricon_events_bot.telegram.views.catalog import CatalogViews
from terricon_events_bot.telegram.views.event import EventViews
from terricon_events_bot.telegram.views.feedback import FeedbackViews
from terricon_events_bot.telegram.views.menu import MenuViews
from terricon_events_bot.telegram.views.settings import SettingsViews
from terricon_events_bot.telegram.views.text import safe_http_url, split_html_chunks


class TelegramViews(MenuViews, CatalogViews, EventViews, SettingsViews, FeedbackViews):
    """Every screen of the bot, one mixin per section of the interface."""


__all__ = ["TelegramViews", "safe_http_url", "split_html_chunks"]
