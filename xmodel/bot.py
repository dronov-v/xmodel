import re
import logging
import asyncio
from contextlib import suppress
from dataclasses import replace
from html import escape
from time import time
from aiogram.types import BufferedInputFile
from .card import render
from .archive import media_kind
from .drive import finish_photo
from .menu import install_menu
from .profiles import Profiles, pick

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .services import Buffer, PostRejected, ServiceError, TextGenerator
from .store import Draft, DraftStore

logger = logging.getLogger(__name__)
EDIT_PROMPT = "Ответь на это сообщение новым текстом для черновика"
STATUS = {
    "draft": "На согласовании",
    "rejected": "Отклонён",
    "simulated": "Тестовое подтверждение",
    "sending": "Отправка начата. Проверь Buffer перед повторной публикацией.",
    "unknown": "Результат неизвестен. Проверь Buffer перед повторной публикацией.",
    "submitted": "Buffer принял пост",
    "sent": "Опубликован в X",
    "scheduled": "Запланирован Buffer",
    "error": "Buffer сообщил об ошибке публикации",
}
REVIEW_ACTIONS = {
    "approved": "одобрение публикации",
    "rejected": "отклонение",
    "edited": "правка текста",
    "photo_added": "добавление фото",
    "photo_removed": "удаление фото из черновика",
}


def review_event(action, user):
    name = f"@{user.username}" if user.username else user.full_name
    return action, user.id, name[:100]


def review_line(event):
    action, actor_id, name = event
    return f'<a href="tg://user?id={actor_id}">{escape(name or str(actor_id))}</a> · {REVIEW_ACTIONS[action]}'

class ReviewChat:
    def __init__(self, bot, chat_id):
        self.bot = bot
        self.chat_id = chat_id

    async def answer(self, text, **kwargs):
        return await self.bot.send_message(self.chat_id, text, **kwargs)

    async def answer_photo(self, photo, **kwargs):
        return await self.bot.send_photo(self.chat_id, photo, **kwargs)

    async def answer_animation(self, animation, **kwargs):
        return await self.bot.send_animation(self.chat_id, animation, **kwargs)

    async def answer_video(self, video, **kwargs):
        return await self.bot.send_video(self.chat_id, video, **kwargs)


class DraftAction(CallbackData, prefix="post"):
    action: str
    draft_id: int
    revision: int


def build_router(
    owner_id: int | None,
    store: DraftStore,
    generator: TextGenerator,
    connections: dict[str, Buffer],
    channel_id: str,
    channel_name: str,
    drive=None,
) -> Router:
    profiles = Profiles(store.path)
    profiles.add({"id": channel_id, "name": channel_name})
    router = Router()
    router.message.filter(F.chat.type == "private")

    def admin_ids():
        return store.admins() | {owner_id}

    def is_admin(event):
        return bool(event.from_user and event.from_user.id in admin_ids())

    @router.message(Command("id"))
    async def identify(message: Message):
        if message.from_user:
            await message.answer(f"Твой Telegram ID — {message.from_user.id}")

    @router.message(Command("start", "menu", "help"), ~F.func(is_admin))
    async def unauthorized(message: Message):
        await message.answer("Меню доступно администраторам. Свой Telegram ID можно узнать командой /id.")

    private = Router()
    private.message.filter(F.func(is_admin))
    private.callback_query.filter(F.func(is_admin), F.message.chat.type == "private")
    router.include_router(private)

    async def preview(message: Message, draft: Draft, image=None):
        profile = profiles.all().get(draft.destination)
        reachable = bool(profile)
        destination = profile.name if reachable else "профиль или режим изменился"
        keyboard = None
        photo = store.photo(draft.id)
        if reachable and draft.status == "draft":
            def button(action, label):
                return InlineKeyboardButton(
                    text=label,
                    callback_data=DraftAction(
                        action=action, draft_id=draft.id, revision=draft.revision
                    ).pack(),
                )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [button("publish", "✅ Одобрить и опубликовать")],
                ([button("edit", "✏️ Редактировать")] if draft.text else []) + [button("reject", "❌ Отклонить")],
                [InlineKeyboardButton(text="👤 Профиль", callback_data=f"ui:view:{profile.id}")],
            ])
            if photo:
                keyboard.inline_keyboard.insert(0, [button("nophoto", "🗑 Убрать фото")])
            elif drive and profile.post_format != "text":
                keyboard.inline_keyboard.insert(0, [button("photo", "🖼 Добавить фото")])
        elif reachable and draft.post_id:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📬 Проверить статус", callback_data=DraftAction(
                    action="status", draft_id=draft.id, revision=draft.revision).pack()),
                InlineKeyboardButton(text="👤 Профиль", callback_data=f"ui:view:{profile.id}"),
            ]])
        if profile and profile.theme != "text" and draft.text:
            try:
                card_text = draft.text[:1800] + ("…" if len(draft.text) > 1800 else "")
                card = render(profile.name, card_text, profile.theme)
                await message.answer_photo(BufferedInputFile(card, filename="preview.png"))
            except (OSError, ValueError, TelegramAPIError) as error:
                logger.warning("Card unavailable for draft %s: %s", draft.id, type(error).__name__)
        photo_note = ""
        if photo:
            label = escape(photo.name)
            photo_note = f"\nФото  {label}" if photo.url.startswith("zip:") else (
                f"\nФото  <a href=\"{escape(photo.url, quote=True)}\">{label}</a>"
            )
            if not image and drive:
                image = await drive.public_image(photo.url)
            if image:
                try:
                    send_media = getattr(message, "answer_" + media_kind(photo.name))
                    await send_media(BufferedInputFile(image, filename=photo.name))
                except TelegramAPIError:
                    logger.warning("Telegram could not show photo for draft %s", draft.id)
        events = store.recent_events(draft.id)
        history = ("\n\n<b>Действия администраторов</b>\n" + "\n".join(map(review_line, events))) if events else ""
        header = f"<b>@{escape(destination)}</b> · <code>№{draft.id}</code>\n<i>{STATUS[draft.status]}</i>{photo_note}{history}\n\n"
        text = draft.text or "Пост без подписи"
        for offset in range(0, len(text), 1500):
            part = escape(text[offset:offset + 1500])
            await message.answer(
                (header if offset == 0 else "") + part,
                parse_mode="HTML", reply_markup=keyboard if offset + 1500 >= len(text) else None,
                disable_web_page_preview=True,
            )

    async def notify_review(bot, draft, event, *, updated=False, image=None):
        notice = f"<b>Черновик №{draft.id}</b>\n{review_line(event)}"
        for ident in admin_ids():
            target = ReviewChat(bot, ident)
            try:
                await target.answer(notice, parse_mode="HTML")
                if updated:
                    await preview(target, draft, image)
            except TelegramAPIError as error:
                logger.warning("Review notice failed for draft %s: %s", draft.id, type(error).__name__)

    async def attach_from_drive(message, draft, profile, event=None):
        if not drive or (profile.media_source == "drive" and not profile.drive_folder):
            await message.answer("Сначала настрой источник фото в профиле.")
            return draft, None
        try:
            photos = drive.archive_photos(profile.id) if profile.media_source == "archive" else drive.photos(profile.drive_folder)
            async for item in photos:
                if store.photo_used(item["id"]):
                    continue
                image = await drive.public_image(item["webContentLink"])
                if image and store.attach_photo(draft, item, event):
                    return replace(draft, revision=draft.revision + 1), image
            await message.answer("У профиля нет доступных неиспользованных файлов.")
        except ServiceError as error:
            await message.answer(str(error))
        return draft, None

    async def generate(message, profile, topic, *, automatic=False, bot=None):
        photo_only = profile.post_format == "photo"
        topic = (topic or "").strip()
        if not topic and not photo_only:
            if not profile.instructions:
                await message.answer(
                    "Сначала отправь тему: в параметрах ИИ нет инструкции, и модели не о чём писать."
                )
                return False
            topic = "Выбери тему и напиши пост по инструкции профиля."
        if not automatic:
            await message.answer("Готовлю черновик.")
        try:
            text = "" if photo_only else await generator.generate(topic, profile)
        except (ValueError, ServiceError) as error:
            await message.answer(str(error))
            return False
        draft = store.create(text, profile.id)
        image = None
        need_photo = profile.post_format != "text" and (photo_only or automatic or profile.photo_mode == "auto")
        if need_photo:
            draft, image = await attach_from_drive(message, draft, profile)
            if not image:
                store.transition(draft, "rejected")
                return False
        bot = bot or message.bot
        for ident in admin_ids():
            target = message if not automatic and ident == message.chat.id else ReviewChat(bot, ident)
            try:
                await preview(target, draft, image)
            except TelegramAPIError as error:
                logger.warning("Review delivery failed for draft %s: %s", draft.id, type(error).__name__)
        return True

    install_menu(private, profiles, connections, generate, store, preview, admin_ids, owner_id, drive)

    build_task = None

    async def build_drafts(bot):
        while True:
            now = int(time())
            for profile in profiles.all().values():
                if not profile.next_build or profile.next_build > now:
                    continue
                interval = pick(profile.frequency, int)
                if not interval or not profiles.advance(profile, now + 60 * interval):
                    continue
                try:
                    await generate(
                        ReviewChat(bot, owner_id), profile,
                        "Выбери тему в рамках инструкции профиля и подготовь один самостоятельный пост.",
                        automatic=True, bot=bot,
                    )
                except Exception:
                    logger.exception("Automatic draft failed for channel %s", profile.id)
            await asyncio.sleep(10)

    @router.startup()
    async def start_building(bot: Bot):
        nonlocal build_task
        build_task = asyncio.create_task(build_drafts(bot))

    @router.shutdown()
    async def stop_building():
        if build_task:
            build_task.cancel()
            with suppress(asyncio.CancelledError):
                await build_task

    @private.message(Command("draft"))
    async def create(message: Message, command: CommandObject):
        await generate(message, profiles.all()[channel_id], (command.args or "").strip())

    @private.message(Command("preview", "status"))
    async def show(message: Message, command: CommandObject):
        number = (command.args or "").strip()
        draft = store.get(int(number)) if re.fullmatch(r"[0-9]{1,18}", number) else None
        if not draft:
            await message.answer("Укажи существующий номер черновика.")
            return
        if command.command == "preview":
            await preview(message, draft)
            return
        await show_status(message, draft)

    async def show_status(message, draft):
        if not draft.post_id:
            await message.answer(f"Черновик №{draft.id}. {STATUS[draft.status]}")
            return
        profile = profiles.all().get(draft.destination)
        buffer = connections.get(profile.connection) if profile else None
        if not buffer:
            await message.answer("Подключение Buffer для этого профиля отсутствует в конфигурации.")
            return
        try:
            post = await buffer.status(draft.post_id)
        except ServiceError as error:
            await message.answer(str(error))
            return
        if drive:
            await finish_photo(store, drive, draft.id, post)
        result = post_result(draft.id, post)
        photo = store.photo(draft.id)
        if photo and str(post.get("status", "")).lower() == "sent":
            result += "\nФото помечено _done в Drive." if photo.marked else "\nПометка _done в Drive ожидает повторной попытки."
        await message.answer(result, disable_web_page_preview=True)

    @private.message(F.reply_to_message, F.text)
    async def edit_reply(message: Message, bot: Bot):
        reply = message.reply_to_message
        if not reply.from_user or reply.from_user.id != bot.id:
            return
        match = re.fullmatch(rf"{EDIT_PROMPT} №([0-9]+) \(версия ([0-9]+)\)\.", reply.text or "")
        if not match:
            return
        draft = store.get(int(match[1]))
        if not draft or draft.revision != int(match[2]) or draft.destination not in profiles.all() or not draft.text:
            await message.answer("Эта версия черновика устарела.")
            return
        text = message.text.strip()
        if not text or len(text) > 1800:
            await message.answer("Отправь от 1 до 1800 символов ответом на запрос редактирования.")
            return
        if text == draft.text:
            await message.answer("Текст черновика совпадает с текущей версией.")
            return
        event = review_event("edited", message.from_user)
        if not store.edit(draft, text, event):
            await message.answer("Черновик уже изменён или обработан.")
            return
        await notify_review(bot, replace(draft, text=text, revision=draft.revision + 1), event, updated=True)

    @private.callback_query(DraftAction.filter())
    async def action(callback: CallbackQuery, callback_data: DraftAction):
        message = callback.message
        draft = store.get(callback_data.draft_id)
        if isinstance(message, Message) and draft and callback_data.action == "status":
            await callback.answer()
            await show_status(message, draft)
            return
        if (
            not isinstance(message, Message)
            or not draft
            or draft.revision != callback_data.revision
            or draft.status != "draft"
            or draft.destination not in profiles.all()
        ):
            await callback.answer("Эта версия черновика уже обработана или устарела.", show_alert=True)
            return
        await callback.answer()
        if callback_data.action == "photo":
            profile = profiles.all()[draft.destination]
            event = review_event("photo_added", callback.from_user)
            updated, image = await attach_from_drive(message, draft, profile, event)
            if updated != draft:
                await notify_review(callback.bot, updated, event, updated=True, image=image)
        elif callback_data.action == "nophoto":
            event = review_event("photo_removed", callback.from_user)
            if store.remove_photo(draft, event):
                await notify_review(callback.bot, replace(draft, revision=draft.revision + 1), event, updated=True)
        elif callback_data.action == "edit" and draft.text:
            await message.answer(
                f"{EDIT_PROMPT} №{draft.id} (версия {draft.revision}).",
                reply_markup=ForceReply(input_field_placeholder="Новый текст поста"),
            )
        elif callback_data.action == "reject":
            event = review_event("rejected", callback.from_user)
            if store.transition(draft, "rejected", event=event):
                await notify_review(callback.bot, draft, event)
        elif callback_data.action == "publish":
            profile = profiles.all()[draft.destination]
            buffer = connections.get(profile.connection)
            if not buffer:
                await message.answer("Подключение Buffer для этого профиля отсутствует в конфигурации.")
                return
            photo = store.photo(draft.id)
            if (not draft.text or profile.post_format == "mixed") and not photo:
                await message.answer("Прикрепи фото перед одобрением.")
                return
            event = review_event("approved", callback.from_user)
            if not store.transition(draft, "sending", event=event):
                return
            await notify_review(callback.bot, draft, event)
            sending = replace(draft, status="sending")
            try:
                photo = store.photo(draft.id)
                if photo:
                    if not drive or not await drive.public_image(photo.url):
                        raise PostRejected("Ссылка на фото стала недоступна. Восстанови доступ по ссылке.")
                    try:
                        url = await drive.delivery_url(photo.url) if photo.url.startswith("zip:") else photo.url
                    except ServiceError as error:
                        raise PostRejected(str(error)) from error
                    if media_kind(photo.name) == "video":
                        post = await buffer.publish(draft.destination, draft.text, url, video=True)
                    else:
                        post = await buffer.publish(draft.destination, draft.text, url)
                else:
                    post = await buffer.publish(draft.destination, draft.text)
            except PostRejected as error:
                store.transition(sending, "draft")
                await message.answer(f"{error}\nИсправь черновик перед повторной отправкой.")
                return
            except ServiceError:
                store.transition(sending, "unknown")
                await message.answer(STATUS["unknown"])
                return
            store.transition(sending, "submitted", post["id"])
            if drive:
                await finish_photo(store, drive, draft.id, post)
            await message.answer(post_result(draft.id, post), disable_web_page_preview=True)

    return router


def post_result(draft_id: int, post: dict) -> str:
    status = STATUS.get(str(post.get("status")).lower(), STATUS["submitted"])
    url = post.get("externalLink")
    return f"Черновик №{draft_id}. {status}" + (f"\n{url}" if url else "")

