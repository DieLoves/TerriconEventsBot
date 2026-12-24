from __future__ import annotations

# ruff: noqa: RUF001 - Russian admin UI intentionally mixes technical terms.
from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from terricon_events_bot.application.admin import AdminService
from terricon_events_bot.application.broadcasts import (
    BroadcastDraft,
    BroadcastService,
    BroadcastStateError,
)
from terricon_events_bot.application.feedback import FeedbackService, FeedbackTicketView
from terricon_events_bot.application.notifications import TelegramSendError
from terricon_events_bot.application.operations import (
    JobAlreadyRunningError,
    SyncRunner,
)
from terricon_events_bot.application.users import UserService
from terricon_events_bot.domain.enums import (
    BroadcastAudience,
    BroadcastStatus,
    FeedbackAuthor,
    Locale,
    SyncSource,
    SyncTrigger,
    TicketStatus,
)
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import (
    AdminAction,
    AdminActionCallback,
    AdminTicketAction,
    AdminTicketCallback,
    BroadcastAction,
    BroadcastActionCallback,
    BroadcastAudienceCallback,
)
from terricon_events_bot.telegram.feedback import AiogramFeedbackGateway
from terricon_events_bot.telegram.middleware import UserContextMiddleware

_WRONG_CHAT_TEXT = "Команда доступна только в личном чате с ботом или в админ-чате."
_MESSAGE_LIMIT = 4096
_HIDDEN_MESSAGES = "… ранние сообщения скрыты"


class AdminTelegramController:
    def __init__(
        self,
        admin: AdminService,
        feedback: FeedbackService,
        broadcasts: BroadcastService,
        sync: SyncRunner,
        feedback_gateway: AiogramFeedbackGateway,
        users: UserService,
        *,
        admin_chat_id: int,
    ) -> None:
        self._admin = admin
        self._feedback = feedback
        self._broadcasts = broadcasts
        self._sync = sync
        self._feedback_gateway = feedback_gateway
        self._users = users
        self._admin_chat_id = admin_chat_id

    async def menu(self, message: Message, is_admin: bool) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        await message.answer("Администрирование", reply_markup=self._admin_keyboard())

    async def status(self, message: Message, is_admin: bool) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        await message.answer(await self._status_text())

    async def stats(self, message: Message, is_admin: bool) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        await message.answer(await self._stats_text())

    async def sync(self, message: Message, is_admin: bool) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        await message.answer("Синхронизация запущена.")
        try:
            result = await self._sync.run(SyncTrigger.MANUAL)
        except JobAlreadyRunningError:
            await message.answer("Синхронизация уже выполняется.")
            return
        await message.answer(
            "Синхронизация завершена: "
            f"{result.status.value}; endpoints "
            f"{result.successful_endpoints}/"
            f"{result.successful_endpoints + result.failed_endpoints}; "
            f"создано {result.created_events}, обновлено {result.updated_events}."
        )

    async def confirm_missing(
        self,
        message: Message,
        command: CommandObject,
        is_admin: bool,
    ) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        code = (command.args or "").strip().lower()
        result = await self._admin.confirm_missing(code or None)
        if not result.count:
            await message.answer("Подтверждать нечего: массово пропавших событий нет.")
            return
        if not result.confirmed:
            await message.answer(
                f"Ничего не подтверждено. Сейчас пропавших событий: {result.count}.\n"
                "Если они действительно удалены с сайта, отправьте:\n"
                f"/confirm_missing {result.code}"
            )
            return
        await message.answer(
            f"Подтверждено событий: {result.count}. Если сайт их не вернёт, они будут скрыты "
            "по обычному правилу: после двух учтённых пропусков."
        )

    async def reclassify(
        self,
        message: Message,
        command: CommandObject,
        is_admin: bool,
    ) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        event_id = self._positive_id(command.args)
        if event_id is None:
            await message.answer("Использование: /reclassify <event_id>")
            return
        try:
            await self._admin.reclassify(event_id)
        except (LookupError, ValueError) as error:
            await message.answer(f"Не удалось поставить событие в очередь: {error}")
            return
        await message.answer(f"Событие {event_id} поставлено в очередь классификации.")

    async def tickets(self, message: Message, is_admin: bool) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        tickets = await self._feedback.list_open()
        if not tickets:
            await message.answer("Открытых обращений нет.")
            return
        for ticket in tickets:
            await message.answer(
                self._ticket_text(ticket),
                reply_markup=self._feedback_gateway.ticket_keyboard(
                    ticket.ticket_id,
                    blocked=ticket.feedback_blocked,
                ),
            )

    async def block(
        self,
        message: Message,
        command: CommandObject,
        current_user: User,
        is_admin: bool,
    ) -> None:
        await self._set_block_from_command(message, command, current_user, is_admin, True)

    async def unblock(
        self,
        message: Message,
        command: CommandObject,
        current_user: User,
        is_admin: bool,
    ) -> None:
        await self._set_block_from_command(message, command, current_user, is_admin, False)

    async def broadcast(self, message: Message, is_admin: bool) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        await self._ask_audience(message)

    async def _ask_audience(self, message: Message) -> None:
        await message.answer(
            "Выберите аудиторию рассылки.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        self._button(
                            "RU", BroadcastAudienceCallback(audience=BroadcastAudience.RU)
                        ),
                        self._button(
                            "KZ", BroadcastAudienceCallback(audience=BroadcastAudience.KZ)
                        ),
                        self._button(
                            "RU + KZ",
                            BroadcastAudienceCallback(audience=BroadcastAudience.BOTH),
                        ),
                    ]
                ]
            ),
        )

    async def cancel(self, message: Message, current_user: User, is_admin: bool) -> None:
        if not is_admin:
            raise SkipHandler
        if not await self._require_message_admin(message, is_admin):
            return
        cancelled = await self._feedback.cancel_admin_reply(current_user.id)
        draft = await self._broadcasts.active_draft(current_user.telegram_id)
        if draft is not None:
            await self._broadcasts.cancel(draft.broadcast_id)
            cancelled = True
        await message.answer("Действие отменено." if cancelled else "Нечего отменять.")

    async def action(
        self,
        callback: CallbackQuery,
        callback_data: AdminActionCallback,
        is_admin: bool,
    ) -> None:
        if not await self._require_callback_admin(callback, is_admin):
            return
        await callback.answer()
        if callback.message is None:
            return
        if callback_data.action is AdminAction.STATUS:
            await callback.message.answer(await self._status_text())
        elif callback_data.action is AdminAction.STATS:
            await callback.message.answer(await self._stats_text())
        elif callback_data.action is AdminAction.SYNC:
            await callback.message.answer("Синхронизация запущена.")
            try:
                result = await self._sync.run(SyncTrigger.MANUAL)
            except JobAlreadyRunningError:
                await callback.message.answer("Синхронизация уже выполняется.")
                return
            await callback.message.answer(f"Синхронизация: {result.status.value}.")
        elif callback_data.action is AdminAction.TICKETS:
            tickets = await self._feedback.list_open()
            if not tickets:
                await callback.message.answer("Открытых обращений нет.")
            for ticket in tickets:
                await callback.message.answer(
                    self._ticket_text(ticket),
                    reply_markup=self._feedback_gateway.ticket_keyboard(
                        ticket.ticket_id,
                        blocked=ticket.feedback_blocked,
                    ),
                )
        elif callback_data.action is AdminAction.BROADCAST and isinstance(
            callback.message, Message
        ):
            await self._ask_audience(callback.message)
        else:
            await callback.message.answer("Администрирование", reply_markup=self._admin_keyboard())

    async def ticket_action(
        self,
        callback: CallbackQuery,
        callback_data: AdminTicketCallback,
        current_user: User,
        is_admin: bool,
    ) -> None:
        if not await self._require_callback_admin(callback, is_admin):
            return
        ticket = await self._feedback.ticket(callback_data.ticket_id)
        if ticket is None:
            await callback.answer("Обращение не найдено.", show_alert=True)
            return
        if callback_data.action is AdminTicketAction.VIEW:
            await callback.answer()
            if callback.message is not None:
                await callback.message.answer(self._ticket_text(ticket))
            return
        if callback_data.action is AdminTicketAction.REPLY:
            if ticket.status is TicketStatus.CLOSED:
                await callback.answer("Обращение уже закрыто.", show_alert=True)
                return
            if callback.message is not None:
                await self._feedback.begin_admin_reply(
                    current_user.id, ticket.ticket_id, callback.message.chat.id
                )
                await callback.answer()
                await callback.message.answer(
                    f"Введите ответ для обращения #{ticket.ticket_id}. /cancel — отменить."
                )
            return
        if callback_data.action is AdminTicketAction.CLOSE:
            if not await self._feedback.close(ticket.ticket_id):
                await callback.answer("Обращение уже закрыто.", show_alert=True)
                return
            try:
                await self._feedback_gateway.notify_closed(ticket.telegram_id, ticket.locale)
            except TelegramSendError as error:
                if error.blocked:
                    await self._users.deactivate(ticket.user_id)
            await callback.answer("Обращение закрыто.")
            return
        blocked = callback_data.action is AdminTicketAction.BLOCK
        await self._feedback.set_blocked(
            ticket.ticket_id,
            blocked=blocked,
            admin_telegram_id=current_user.telegram_id,
        )
        await callback.answer("Блокировка обновлена.")
        if isinstance(callback.message, Message):
            await callback.message.edit_reply_markup(
                reply_markup=self._feedback_gateway.ticket_keyboard(
                    ticket.ticket_id,
                    blocked=blocked,
                )
            )

    async def choose_audience(
        self,
        callback: CallbackQuery,
        callback_data: BroadcastAudienceCallback,
        current_user: User,
        is_admin: bool,
    ) -> None:
        if not await self._require_callback_admin(callback, is_admin):
            return
        if callback.message is None:  # refused above
            return
        draft = await self._broadcasts.create_draft(
            current_user.telegram_id,
            callback_data.audience,
            chat_id=callback.message.chat.id,
        )
        await callback.answer()
        await callback.message.answer(self._body_prompt(draft))

    async def broadcast_action(
        self,
        callback: CallbackQuery,
        callback_data: BroadcastActionCallback,
        current_user: User,
        is_admin: bool,
    ) -> None:
        if not await self._require_callback_admin(callback, is_admin):
            return
        draft = await self._broadcasts.draft(callback_data.broadcast_id)
        if (
            draft is None
            or draft.created_by_telegram_id != current_user.telegram_id
            or draft.status is not BroadcastStatus.DRAFT
        ):
            await callback.answer("Черновик недоступен.", show_alert=True)
            return
        if callback_data.action is BroadcastAction.CANCEL:
            await self._broadcasts.cancel(draft.broadcast_id)
            await callback.answer("Рассылка отменена.")
            return
        if callback_data.action is BroadcastAction.SKIP_PHOTO:
            draft = await self._broadcasts.set_photo(draft.broadcast_id, None)
            await callback.answer()
            if callback.message is not None:
                await callback.message.answer(
                    self._broadcast_preview(draft),
                    reply_markup=self._broadcast_confirm_keyboard(draft.broadcast_id),
                )
            return
        try:
            report = await self._broadcasts.confirm(draft.broadcast_id)
        except BroadcastStateError:
            await callback.answer("Черновик заполнен не полностью.", show_alert=True)
            return
        await callback.answer("Рассылка подтверждена.")
        if callback.message is not None:
            await callback.message.answer(
                f"Рассылка #{report.broadcast_id}: получателей {report.total}, "
                f"статус {report.status.value}."
            )

    async def handle_message(
        self,
        message: Message,
        current_user: User,
        is_admin: bool,
    ) -> None:
        if not is_admin or (message.text is not None and message.text.startswith("/")):
            # Commands keep their meaning even while a reply or broadcast is pending.
            raise SkipHandler
        if not self._is_allowed_chat(message.chat.id, current_user.telegram_id):
            raise SkipHandler
        ticket_id = await self._feedback.pending_admin_reply(current_user.id, message.chat.id)
        if ticket_id is not None:
            ticket = await self._feedback.ticket(ticket_id)
            if ticket is None or ticket.status is TicketStatus.CLOSED:
                # Not a mode started for another ticket in the meantime.
                await self._feedback.cancel_admin_reply(current_user.id, ticket_id=ticket_id)
                raise SkipHandler
            if not message.text:
                await message.answer("Ответ должен быть текстовым сообщением.")
                return
            try:
                telegram_message_id = await self._feedback_gateway.send_user_reply(
                    ticket.telegram_id,
                    ticket.locale,
                    message.text,
                )
            except TelegramSendError as error:
                if error.blocked:
                    await self._users.deactivate(ticket.user_id)
                await message.answer("Не удалось доставить ответ пользователю.")
                return
            await self._feedback.complete_admin_reply(
                current_user.id,
                ticket_id,
                message.text,
                telegram_message_id,
            )
            await message.answer(f"Ответ по обращению #{ticket_id} доставлен.")
            return

        draft = await self._broadcasts.pending_draft(current_user.telegram_id, message.chat.id)
        if draft is None:
            raise SkipHandler
        missing = self._missing_locales(draft)
        if missing:
            if not message.text:
                await message.answer(self._body_prompt(draft))
                return
            draft = await self._broadcasts.set_body(
                draft.broadcast_id,
                missing[0],
                message.text,
            )
            if self._missing_locales(draft):
                await message.answer(self._body_prompt(draft))
            else:
                await message.answer(
                    "Прикрепите одно фото или пропустите шаг.",
                    reply_markup=self._broadcast_photo_keyboard(draft.broadcast_id),
                )
            return
        if not message.photo:
            await message.answer(
                "Ожидается фото или кнопка «Без фото».",
                reply_markup=self._broadcast_photo_keyboard(draft.broadcast_id),
            )
            return
        draft = await self._broadcasts.set_photo(
            draft.broadcast_id,
            message.photo[-1].file_id,
        )
        await message.answer(
            self._broadcast_preview(draft),
            reply_markup=self._broadcast_confirm_keyboard(draft.broadcast_id),
        )

    async def _status_text(self) -> str:
        status = await self._admin.status()
        endpoint_lines = [
            (
                f"- {endpoint.source.value}/{endpoint.locale.value}"
                + (f"/{endpoint.source_theme.value}" if endpoint.source_theme else "")
                + ": "
                f"{endpoint.last_status.value if endpoint.last_status else 'нет данных'}; "
                f"ошибок подряд {endpoint.consecutive_failures}; "
                f"последний успех {endpoint.last_success_at or 'нет'}"
                + (f"; код {endpoint.last_error_code}" if endpoint.last_error_code else "")
            )
            for endpoint in status.endpoints
        ]
        if status.source is SyncSource.STAGE:
            source = "eventsByStage (основной)"
        elif status.source is SyncSource.LEGACY:
            source = f"резерв getAllEvents с {status.fallback_since or 'нет данных'}"
        else:
            source = "нет данных"
        # The alert is sent once, and the set may have changed since.
        missing = (
            f"Массово пропавшие события: {status.suspected_missing}. Если они действительно "
            f"удалены с сайта: /confirm_missing {status.missing_code}\n"
            if status.suspected_missing
            else ""
        )
        return (
            "Состояние приложения\n"
            f"Источник: {source}\n"
            f"Baseline: {status.baseline_completed_at or 'нет'}\n"
            f"Последняя полная синхронизация: {status.last_full_success_at or 'нет'}\n"
            f"{missing}"
            f"Endpoint с ошибками: {status.endpoint_failures}\n"
            f"Классификация в очереди: {status.pending_classifications}\n"
            f"Outbox в очереди: {status.pending_outbox}\n"
            f"Незавершённые рассылки: {status.unfinished_broadcasts}\n"
            "Endpoint:\n" + ("\n".join(endpoint_lines) if endpoint_lines else "- нет данных")
        )

    async def _stats_text(self) -> str:
        stats = await self._admin.stats()
        return (
            "Статистика\n"
            f"Пользователи: {stats.users} (активных {stats.active_users})\n"
            f"Подписки на всё: {stats.subscribe_all}\n"
            f"Подписки на категории: {stats.category_subscriptions}\n"
            f"События: {stats.events}\n"
            f"Открытые обращения: {stats.open_tickets}\n"
            f"Рассылки: {stats.broadcasts}\n"
            f"Нейросеть за месяц: ${stats.ai_cost_usd}"
        )

    async def _set_block_from_command(
        self,
        message: Message,
        command: CommandObject,
        current_user: User,
        is_admin: bool,
        blocked: bool,
    ) -> None:
        if not await self._require_message_admin(message, is_admin):
            return
        ticket_id = self._positive_id(command.args)
        if ticket_id is None:
            name = "block" if blocked else "unblock"
            await message.answer(f"Использование: /{name} <ticket_id>")
            return
        try:
            await self._feedback.set_blocked(
                ticket_id,
                blocked=blocked,
                admin_telegram_id=current_user.telegram_id,
            )
        except LookupError:
            await message.answer("Обращение не найдено.")
            return
        await message.answer("Блокировка обновлена.")

    @staticmethod
    def _ticket_text(ticket: FeedbackTicketView) -> str:
        username = f"@{ticket.username}" if ticket.username else "не указан"
        header = [
            f"Обращение #{ticket.ticket_id}",
            f"Тип: {ticket.kind.value}",
            f"Статус: {ticket.status.value}",
            f"Имя: {ticket.display_name or 'не указано'}",
            f"Username: {username}",
            "",
        ]
        entries: list[tuple[str, str, str]] = []
        for author, body, file_id in ticket.messages:
            prefix = "Пользователь" if author is FeedbackAuthor.USER else "Администратор"
            photo = "\nФото приложено." if file_id else ""
            entries.append((f"{prefix}: ", body or "[фото]", photo))

        blocks = ["".join(entry) for entry in entries]
        text = "\n".join(header + blocks)
        hidden = 0
        while _utf16_length(text) > _MESSAGE_LIMIT and hidden < len(blocks) - 1:
            hidden += 1
            text = "\n".join([*header, _HIDDEN_MESSAGES, *blocks[hidden:]])
        if _utf16_length(text) <= _MESSAGE_LIMIT:
            return text

        # Even the latest message does not fit: keep its author, its end and the photo note.
        prefix, body, photo = entries[-1]
        head = "\n".join([*header, *([_HIDDEN_MESSAGES] if hidden else []), f"{prefix}…"])
        budget = _MESSAGE_LIMIT - _utf16_length(head) - _utf16_length(photo)
        # "ignore" drops the half of a surrogate pair left at the cut.
        tail = body.encode("utf-16-le")[-2 * budget :].decode("utf-16-le", "ignore")
        return f"{head}{tail}{photo}"

    @staticmethod
    def _missing_locales(draft: BroadcastDraft) -> tuple[Locale, ...]:
        required = (
            (Locale.RU,)
            if draft.audience is BroadcastAudience.RU
            else (Locale.KZ,)
            if draft.audience is BroadcastAudience.KZ
            else (Locale.RU, Locale.KZ)
        )
        return tuple(locale for locale in required if locale not in draft.bodies)

    def _body_prompt(self, draft: BroadcastDraft) -> str:
        missing = self._missing_locales(draft)
        locale = missing[0] if missing else None
        return (
            f"Введите текст рассылки для {locale.value.upper()}. /cancel — отменить."
            if locale
            else "Текст готов."
        )

    @staticmethod
    def _broadcast_preview(draft: BroadcastDraft) -> str:
        sections = [f"Предпросмотр рассылки #{draft.broadcast_id}"]
        for locale in (Locale.RU, Locale.KZ):
            body = draft.bodies.get(locale)
            if body is not None:
                shortened = body if len(body) <= 1600 else f"{body[:1599]}…"
                sections.extend(("", f"{locale.value.upper()}:\n{shortened}"))
        sections.extend(("", f"Фото: {'да' if draft.telegram_file_id else 'нет'}"))
        return "\n".join(sections)[:4096]

    @staticmethod
    def _admin_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    AdminTelegramController._button(
                        "Статус", AdminActionCallback(action=AdminAction.STATUS)
                    ),
                    AdminTelegramController._button(
                        "Статистика", AdminActionCallback(action=AdminAction.STATS)
                    ),
                ],
                [
                    AdminTelegramController._button(
                        "Синхронизация", AdminActionCallback(action=AdminAction.SYNC)
                    ),
                    AdminTelegramController._button(
                        "Обращения", AdminActionCallback(action=AdminAction.TICKETS)
                    ),
                ],
                [
                    AdminTelegramController._button(
                        "Рассылка", AdminActionCallback(action=AdminAction.BROADCAST)
                    )
                ],
            ]
        )

    @staticmethod
    def _broadcast_photo_keyboard(broadcast_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    AdminTelegramController._button(
                        "Без фото",
                        BroadcastActionCallback(
                            broadcast_id=broadcast_id,
                            action=BroadcastAction.SKIP_PHOTO,
                        ),
                    )
                ],
                [
                    AdminTelegramController._button(
                        "Отмена",
                        BroadcastActionCallback(
                            broadcast_id=broadcast_id,
                            action=BroadcastAction.CANCEL,
                        ),
                    )
                ],
            ]
        )

    @staticmethod
    def _broadcast_confirm_keyboard(broadcast_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    AdminTelegramController._button(
                        "Подтвердить",
                        BroadcastActionCallback(
                            broadcast_id=broadcast_id,
                            action=BroadcastAction.CONFIRM,
                        ),
                    ),
                    AdminTelegramController._button(
                        "Отмена",
                        BroadcastActionCallback(
                            broadcast_id=broadcast_id,
                            action=BroadcastAction.CANCEL,
                        ),
                    ),
                ]
            ]
        )

    @staticmethod
    def _button(text: str, callback_data: object) -> InlineKeyboardButton:
        from aiogram.filters.callback_data import CallbackData

        if not isinstance(callback_data, CallbackData):
            raise TypeError("callback_data must be a CallbackData instance")
        return InlineKeyboardButton(text=text, callback_data=callback_data.pack())

    def _is_allowed_chat(self, chat_id: int, telegram_id: int) -> bool:
        # A private chat with the bot has the same ID as the user.
        return chat_id in (telegram_id, self._admin_chat_id)

    # Every admin command and admin button passes one of these two checks.
    async def _require_message_admin(self, message: Message, is_admin: bool) -> bool:
        if not is_admin:
            await message.answer("Команда доступна только администраторам.")
            return False
        if message.from_user is None or not self._is_allowed_chat(
            message.chat.id, message.from_user.id
        ):
            await message.answer(_WRONG_CHAT_TEXT)
            return False
        return True

    async def _require_callback_admin(self, callback: CallbackQuery, is_admin: bool) -> bool:
        if not is_admin:
            await callback.answer("Действие доступно только администраторам.", show_alert=True)
            return False
        if callback.message is None or not self._is_allowed_chat(
            callback.message.chat.id, callback.from_user.id
        ):
            await callback.answer(_WRONG_CHAT_TEXT, show_alert=True)
            return False
        return True

    @staticmethod
    def _positive_id(value: str | None) -> int | None:
        if value is None or not value.strip().isdecimal():
            return None
        result = int(value.strip())
        return result if result > 0 else None


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def build_admin_router(
    controller: AdminTelegramController,
    middleware: UserContextMiddleware | None = None,
) -> Router:
    router = Router(name="admin-ui")
    if middleware is not None:
        router.message.outer_middleware(middleware)
        router.callback_query.outer_middleware(middleware)

    router.message.register(controller.menu, Command("admin"))
    router.message.register(controller.status, Command("status"))
    router.message.register(controller.stats, Command("stats"))
    router.message.register(controller.sync, Command("sync"))
    router.message.register(controller.confirm_missing, Command("confirm_missing"))
    router.message.register(controller.reclassify, Command("reclassify"))
    router.message.register(controller.tickets, Command("tickets"))
    router.message.register(controller.block, Command("block"))
    router.message.register(controller.unblock, Command("unblock"))
    router.message.register(controller.broadcast, Command("broadcast"))
    router.message.register(controller.cancel, Command("cancel"))
    router.callback_query.register(controller.action, AdminActionCallback.filter())
    router.callback_query.register(controller.ticket_action, AdminTicketCallback.filter())
    router.callback_query.register(
        controller.choose_audience,
        BroadcastAudienceCallback.filter(),
    )
    router.callback_query.register(
        controller.broadcast_action,
        BroadcastActionCallback.filter(),
    )
    router.message.register(controller.handle_message, F.text | F.photo)
    return router
