import re
import os
from html import escape
from secrets import token_hex
from time import monotonic, time
from datetime import datetime, timedelta, timezone

from dotenv import set_key

from aiogram import F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from .archive import ZIP_LIMIT
from .config import ROOT
from .drive import folder_id
from .profiles import PARAMETERS, POST_FORMATS, parse_range, pick, providers
from .services import Buffer, ServiceError


BUTTON_ICONS = {
    "Мои аккаунты": "👥", "Добавить аккаунт X": "➕", "Добавить аккаунт": "➕",
    "Создать черновик": "📝", "Сгенерировать": "✨", "Параметры ИИ": "🤖",
    "Вид карточки": "🎨", "Фото из Google Drive": "🖼", "Обновить лимиты": "🔄",
    "Провайдер": "🔌", "Изменить модель": "🤖", "Изменить инструкцию": "📋",
    "Символы": "🔤", "Токены": "🔢", "Температура": "🌡", "Top P": "🎲",
    "Указать папку": "📁", "Отмена": "❌", "Обновить": "🔄",
}
PARAMETER_HELP = {
    "characters": "Ограничивает длину текста от ИИ. 0 отключает этот лимит. "
                  "В диапазоне 0..1800 выпавший 0 отключит лимит для одной генерации.",
    "max_tokens": "Ограничивает объём ответа модели в токенах. Токен может быть частью слова.",
    "temperature": "Управляет разнообразием ответов. Более высокие значения обычно дают больше вариативности.",
    "top_p": "Ограничивает выбор модели группой наиболее вероятных токенов. Меньшее значение сужает выбор.",
    "frequency_penalty": "Положительное значение уменьшает повторение уже использованных слов и фраз.",
    "presence_penalty": "Положительное значение побуждает модель вводить новые слова и темы.",
}
FORMAT_HELP = (
    "Формат поста определяет, что уйдёт в X: только текст, только фото или текст и фото. "
    "«По кнопке» означает, что при ручной сборке поста «Текст и фото» изображение "
    "добавляется кнопкой «🖼 Добавить фото». При автосборке бот сам подбирает фото, "
    "если оно входит в формат."
)
INTERVAL_HELP = (
    "Интервал задаёт время до сборки следующего черновика. Для диапазона бот выбирает "
    "случайное число минут. После сборки пост ждёт одобрения администратора. "
    "0 выключает автосборку."
)


def keys(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{BUTTON_ICONS[text]} {text}" if text in BUTTON_ICONS else text,
                              callback_data=data) for text, data in row] for row in rows
    ])


def install_menu(router, profiles, connections, generate, store, preview, admin_ids, owner_id, drive=None):
    home = keys([("Мои аккаунты", "ui:list")], [("Добавить аккаунт X", "ui:add")],
                [("🔐 Администраторы", "ui:admins")])
    back_home = ("‹ Главное меню", "ui:home")
    labels = {"model": "ID модели", "instructions": "Инструкция", "drive_folder": "Папка Google Drive"}
    themes = {"dark": "Тёмная карточка", "light": "Светлая карточка", "text": "Текст"}
    pending = {}
    topics = {}
    key_candidates = {}
    limits_cache = {}
    photo_modes = {"off": "Без фото", "manual": "По кнопке", "auto": "Автоматически"}

    async def screen(message, text, markup, *, inline=True):
        if inline:
            try:
                await message.edit_text(text, parse_mode="HTML", reply_markup=markup)
                return
            except TelegramBadRequest as error:
                if "message is not modified" in str(error).lower():
                    return
                if "message can't be edited" not in str(error).lower():
                    raise
        await message.answer(text, parse_mode="HTML", reply_markup=markup)

    async def detail(message, profile, *, inline=True, refresh=False):
        ident = profile.id
        connection = "Основное" if profile.connection == "DEFAULT" else profile.connection
        markup = keys(
            [("Создать черновик", f"ui:topic:{ident}")],
            [("📄 Черновики", f"ui:history:{ident}:draft:0"), ("📤 Отправленные", f"ui:history:{ident}:sent:0")],
            [("⏱ Постинг", f"ui:posting:{ident}")],
            [("Параметры ИИ", f"ui:ai:{ident}"), ("Вид карточки", f"ui:themes:{ident}")],
            [("📦 Фото и ZIP", f"ui:photos:{ident}")],
            [("Обновить лимиты", f"ui:limits:{ident}")],
            [("‹ Аккаунты", "ui:list"), back_home],
        )
        handle = profile.name.lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]+", handle):
            markup.inline_keyboard.insert(0, [InlineKeyboardButton(text="🔗 Открыть в X", url=f"https://x.com/{handle}")])
        quota = "<i>Данные Buffer недоступны</i>"
        display_name = ""
        buffer_name = ""
        buffer = connections.get(profile.connection)
        if buffer:
            cached = limits_cache.get(ident)
            if refresh or not cached or monotonic() - cached[0] > 45:
                try:
                    cached = (monotonic(), await buffer.usage(ident))
                    limits_cache[ident] = cached
                except ServiceError:
                    pass
            if cached:
                channel, daily, queued, windows = cached[1]
                identity = [name for name in (channel.get("buffer_account"), channel.get("buffer_org")) if name]
                if identity:
                    buffer_name = " · " + escape(" / ".join(dict.fromkeys(identity)))
                if channel.get("displayName") and channel["displayName"] != handle:
                    display_name = "\n" + escape(channel["displayName"])
                rows = [f"В очереди  <code>{queued}</code>"]
                if daily:
                    limit = daily[0]
                    maximum = limit["limit"] if limit["limit"] is not None else "∞"
                    rows.insert(0, f"За окно 24 ч  <code>{limit['sent']} опубликовано + "
                                   f"{limit['scheduled']} запланировано / {maximum}</code>")
                periods = {900: "15 мин", 86400: "24 ч", 2592000: "30 дней"}
                rows.append("API использовано  " + (
                    " · ".join(f"<code>{used}/{maximum}</code> ({periods.get(period, str(period) + ' с')})"
                               for period, used, maximum in sorted(windows)) or "<i>нет данных</i>"
                ))
                quota = "\n".join(rows)
        stock = ""
        if drive and hasattr(drive, "stock"):
            inventory = drive.stock(ident, store.reserved_photos(ident))
            names = {"photo": "Фото", "animation": "GIF", "video": "Видео"}
            stock = "\n\n<b>В архиве аккаунта</b>\n" + "\n".join(
                f"{names[kind]}  <code>{used} использовано · {free} доступно</code>" +
                (f" · {reserved} в черновиках" if reserved else "")
                for kind, (used, reserved, free) in inventory.items()
            )
        await screen(
            message,
            f"<b>@{escape(handle)}</b>{display_name}\n\n"
            f"<b>Публикация</b>\nBuffer{buffer_name} · <code>{escape(connection)}</code>\n{quota}\n\n"
            f"<b>Генерация текста</b>\n{escape(profile.provider)} · <code>{escape(profile.model)}</code>\n\n"
            f"<b>Предпросмотр</b>\n<i>{themes[profile.theme]}</i>{stock}",
            markup,
            inline=inline,
        )

    async def generation_screen(message, profile, *, inline=True):
        ident = profile.id
        topic = topics.get((message.chat.id, ident))
        pending[message.chat.id] = ("topic", ident)
        if profile.post_format == "photo":
            pending.pop(message.chat.id, None)
            prompt = "Бот возьмёт одну фотографию из источника, выбранного в профиле."
        elif topic:
            prompt = (f"<b>Тема</b>\n<blockquote>{escape(topic)}</blockquote>\n"
                      "Тема необязательна. Отправь другой текст, чтобы сменить её, или нажми «Без темы».")
        elif profile.instructions:
            prompt = ("Тема необязательна: нажми «Сгенерировать», и ИИ напишет пост по инструкции профиля. "
                      "Отправь тему сообщением, если нужен конкретный повод.")
        else:
            prompt = ("Инструкция профиля пуста. Отправь тему следующим сообщением. "
                      "Например, <i>три идеи для зимней прогулки</i>.")
        rows = [("📷 Собрать фото" if profile.post_format == "photo" else "Сгенерировать", f"ui:generate:{ident}")]
        if profile.post_format != "photo" and profile.instructions and topic:
            rows.append(("🎲 Без темы", f"ui:generate_none:{ident}"))
        await screen(
            message, f"<b>Новый черновик · @{escape(profile.name)}</b>\n\n{prompt}",
            keys(rows, [("Параметры ИИ", f"ui:ai:{ident}"), ("‹ Профиль", f"ui:view:{ident}")]),
            inline=inline,
        )

    async def ai_screen(message, profile, *, inline=True):
        ident = profile.id
        await screen(
            message, f"<b>Параметры ИИ · @{escape(profile.name)}</b>\n\n"
            f"<b>Провайдер</b>  {escape(profile.provider)}\n"
            f"<b>Модель</b>  <code>{escape(profile.model)}</code>\n\n"
            + "\n".join(f"{label}  <code>{setting_value(profile, key)}</code>"
                        for key, (label, *_) in PARAMETERS.items()) + "\n\n"
            "<blockquote>Для каждого параметра можно указать одно число или диапазон. "
            "Бот выбирает значение заново для каждой генерации. Для символов 0 отключает лимит.</blockquote>\n\n"
            f"<b>Инструкция</b>\n<blockquote>{escape(profile.instructions or 'Не задана')}</blockquote>",
            keys([("Провайдер", f"ui:providers:{ident}"), ("Изменить модель", f"ui:model:{ident}")],
                 [("Изменить инструкцию", f"ui:instructions:{ident}")],
                 [("Символы", f"ui:param:{ident}:characters"), ("Токены", f"ui:param:{ident}:max_tokens")],
                 [("Температура", f"ui:param:{ident}:temperature"), ("Top P", f"ui:param:{ident}:top_p")],
                 [("Штраф за частоту", f"ui:param:{ident}:frequency_penalty")],
                 [("Штраф за повтор темы", f"ui:param:{ident}:presence_penalty")],
                 [("Создать черновик", f"ui:topic:{ident}"), ("‹ Профиль", f"ui:view:{ident}")]),
            inline=inline,
        )

    def setting_value(profile, key):
        value = getattr(profile, key)
        if key == "characters" and value == 0:
            return "0 · отключено"
        return "авто" if value is None else value

    async def photo_screen(message, profile, *, inline=True):
        ident = profile.id
        folder = (f'<a href="https://drive.google.com/drive/folders/{escape(profile.drive_folder)}">Открыть папку</a>'
                  if profile.drive_folder else "Папка не задана")
        source = "Архивы на сервере" if profile.media_source == "archive" else f"Google Drive · {folder}"
        await screen(message, f"<b>Фото · @{escape(profile.name)}</b>\n"
                     f"Источник  {source}\n"
                     f"Режим  <code>{photo_modes[profile.photo_mode]}</code>\n\n"
                     f"<blockquote>{FORMAT_HELP}</blockquote>\n\n"
                     "<blockquote>Отправь ZIP до 20 МБ. Фото, GIF и MP4 попадут в папку выбранного аккаунта. "
                     "После публикации файл получает суффикс _done.</blockquote>",
                     keys([("📦 Загрузить ZIP", f"ui:zip:{ident}")],
                          [("📁 Использовать Google Drive", f"ui:drive_folder:{ident}")],
                          *[[(label, f"ui:photo_mode:{ident}:{mode}")] for mode, label in photo_modes.items()],
                          [("‹ Профиль", f"ui:view:{ident}")]), inline=inline)

    async def posting_screen(message, profile, *, inline=True):
        ident = profile.id
        next_time = "Выключено"
        if profile.next_build:
            now = datetime.fromtimestamp(profile.next_build, timezone(timedelta(hours=3)))
            next_time = "ожидает сборки" if profile.next_build <= time() else now.strftime("%d.%m %H:%M МСК")
        frequency = profile.frequency if profile.frequency != "0" else "выключено"
        await screen(message, f"<b>Постинг · @{escape(profile.name)}</b>\n\n"
                     f"<b>Формат</b>  {POST_FORMATS[profile.post_format]}\n"
                     f"<b>Интервал, мин</b>  <code>{frequency}</code>\n"
                     f"<b>Следующая сборка</b>  {next_time}\n\n"
                     f"<blockquote>{INTERVAL_HELP}</blockquote>\n\n<blockquote>{FORMAT_HELP}</blockquote>",
                     keys([("⏱ Изменить интервал", f"ui:frequency:{ident}")],
                          *[[(("✓ " if value == profile.post_format else "• ") + label,
                               f"ui:format:{ident}:{value}")] for value, label in POST_FORMATS.items()],
                          [("‹ Профиль", f"ui:view:{ident}")]), inline=inline)

    async def admin_screen(message, *, inline=True):
        rows = [f"<code>{uid}</code>" + (" · основной" if uid == owner_id else "") for uid in sorted(admin_ids())]
        await screen(message, "<b>Администраторы</b>\n\n" + "\n".join(rows) +
                     "\n\nНовый администратор должен открыть чат с ботом и отправить /start, чтобы получать черновики.",
                     keys([("➕ Добавить", "ui:adminadd"), ("➖ Удалить", "ui:admindel")], [back_home]), inline=inline)

    @router.message(Command("start", "menu", "help"))
    async def start(message):
        pending.pop(message.chat.id, None)
        key_candidates.pop(message.chat.id, None)
        await screen(message, "<b>Публикации в X</b>\nВыбери аккаунт для работы с черновиками.", home, inline=False)

    @router.callback_query(F.data.startswith("ui:"))
    async def navigate(callback):
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer("Открой меню командой /start.")
            return
        await callback.answer()
        pending.pop(message.chat.id, None)
        _, action, *args = callback.data.split(":")
        ident = args[0] if args else ""
        accounts = profiles.all()
        profile = accounts.get(ident)
        if action == "home":
            await screen(message, "<b>Публикации в X</b>\nВыбери аккаунт для работы с черновиками.", home)
        elif action == "list":
            rows = [[("@" + p.name, f"ui:view:{p.id}")] for p in accounts.values()]
            summary = "Выбери профиль, чтобы создать черновик или изменить настройки." if rows else "Добавь первый профиль X через Buffer."
            await screen(message, f"<b>Мои аккаунты</b>\n{summary}",
                         keys(*rows, [("Добавить аккаунт", "ui:add")], [back_home]))
        elif action == "admins":
            await admin_screen(message)
        elif action in {"adminadd", "admindel"}:
            pending[message.chat.id] = (action, None)
            await screen(message, "<b>Telegram ID администратора</b>\nОтправь числовой ID. Его можно узнать командой /id.",
                         keys([("Отмена", "ui:admins")]))
        elif action == "add":
            key_candidates.pop(message.chat.id, None)
            used = {p.connection for p in accounts.values()}
            rows = [[(name, f"ui:source:{name}")] for name in connections if name not in used]
            pending[message.chat.id] = ("buffer_key", None)
            await screen(message, "<b>Добавить аккаунт X</b>\nОтправь отдельный ключ Buffer следующим сообщением. "
                         "Я покажу доступные X-профили.", keys(*rows, [("‹ Аккаунты", "ui:list")]))
        elif action == "key":
            key_candidates.pop(message.chat.id, None)
            pending[message.chat.id] = ("buffer_key", None)
            await screen(message, "<b>Ключ Buffer</b>\nОтправь API-ключ следующим сообщением. "
                         "Я покажу доступные X-профили перед добавлением.", keys([("Отмена", "ui:add")]))
        elif action == "accept":
            candidate = key_candidates.get(message.chat.id)
            if not candidate or ident not in candidate[1] or ident in accounts:
                await message.answer("Подключение устарело. Открой «Добавить аккаунт X».")
                return
            buffer, channels = candidate
            name = "X" + token_hex(4).upper()
            variable = f"BUFFER_{name}_API_KEY"
            try:
                set_key(str(ROOT / ".env"), variable, buffer.key, quote_mode="always")
            except OSError:
                await message.answer("Не удалось сохранить ключ в локальный .env.")
                return
            os.environ[variable] = buffer.key
            connections[name] = buffer
            profiles.add(channels[ident], name)
            key_candidates.pop(message.chat.id, None)
            await detail(message, profiles.all()[ident])
        elif action in {"source", "connect"}:
            name = ident if action == "source" else (args[1] if len(args) == 2 else "")
            buffer = connections.get(name)
            if not buffer or any(p.connection == name for p in accounts.values()):
                await screen(message, "Это подключение уже занято или отсутствует.",
                             keys([("‹ Добавление", "ui:add")]))
                return
            try:
                available = {c["id"]: c async for c in buffer.channels() if c["id"] not in accounts}
            except ServiceError as error:
                await screen(message, escape(str(error)), keys([("‹ Добавление", "ui:add")]))
                return
            if action == "connect" and ident in available:
                profiles.add(available[ident], name)
                await detail(message, profiles.all()[ident])
                return
            rows = [[("@" + c["name"], f"ui:connect:{c['id']}:{name}")] for c in available.values()]
            markup = keys(*rows, [("Обновить", f"ui:source:{name}"), ("‹ Добавление", "ui:add")])
            markup.inline_keyboard.insert(0, [InlineKeyboardButton(
                text="Подключить профиль в Buffer", url="https://publish.buffer.com/settings/channels")])
            help_text = "Выбери профиль X." if rows else "У этого подключения нет доступных профилей X."
            await screen(message, f"<b>Buffer · {escape(name)}</b>\n{help_text}", markup)
        elif profile:
            if action == "topic":
                await generation_screen(message, profile)
            elif action in {"generate", "generate_none"}:
                if action == "generate_none":
                    topics.pop((message.chat.id, ident), None)
                if await generate(message, profile, topics.get((message.chat.id, ident)) or ""):
                    topics.pop((message.chat.id, ident), None)
                    pending.pop(message.chat.id, None)
                else:
                    await generation_screen(message, profile)
            elif action == "ai":
                await ai_screen(message, profile)
            elif action == "posting":
                await posting_screen(message, profile)
            elif action == "frequency":
                pending[message.chat.id] = ("frequency", ident)
                await screen(message, "<b>Интервал автосборки</b>\n"
                             "Отправь минуты, например <code>378</code> или <code>300–420</code>. "
                             f"\n\n<blockquote>{INTERVAL_HELP}</blockquote>", keys([("Отмена", f"ui:posting:{ident}")]))
            elif action == "format" and len(args) == 2 and args[1] in POST_FORMATS:
                profiles.update(ident, "post_format", args[1])
                if args[1] == "mixed" and profile.photo_mode == "off":
                    profiles.update(ident, "photo_mode", "manual")
                await posting_screen(message, profiles.all()[ident])
            elif action == "history" and len(args) == 3 and args[1] in {"draft", "sent"} and args[2].isdigit():
                group, offset = args[1], int(args[2])
                entries = store.list(ident, group, offset)
                rows = [[(f"№{draft.id} · {(draft.text or 'Фото')[:40].replace(chr(10), ' ')}",
                          f"ui:entry:{ident}:{draft.id}")] for draft in entries[:8]]
                page = []
                if offset:
                    page.append(("⬅️ Назад", f"ui:history:{ident}:{group}:{max(0, offset - 8)}"))
                if len(entries) > 8:
                    page.append(("➡️ Далее", f"ui:history:{ident}:{group}:{offset + 8}"))
                title = "Черновики" if group == "draft" else "Отправленные в Buffer"
                if page:
                    rows.append(page)
                await screen(message, f"<b>{title} · @{escape(profile.name)}</b>" + ("\nПока пусто." if not entries else ""),
                             keys(*rows, [("‹ Профиль", f"ui:view:{ident}")]))
            elif action == "entry" and len(args) == 2 and args[1].isdigit():
                draft = store.get(int(args[1]))
                if draft and draft.destination == ident:
                    await preview(message, draft)
            elif action == "limits":
                await detail(message, profile, refresh=True)
            elif action == "photos":
                await photo_screen(message, profile)
            elif action == "zip":
                pending[message.chat.id] = ("zip", ident)
                await screen(message, f"<b>ZIP для @{escape(profile.name)}</b>\n"
                             "Отправь ZIP как файл. Бот загрузит JPG, PNG, WebP, GIF и MP4.",
                             keys([("Отмена", f"ui:photos:{ident}")]))
            elif action == "photo_mode" and len(args) == 2 and args[1] in photo_modes:
                profiles.update(ident, "photo_mode", args[1])
                await photo_screen(message, profiles.all()[ident])
            elif action == "param" and len(args) == 2 and args[1] in PARAMETERS:
                field = args[1]
                label, _, minimum, maximum = PARAMETERS[field]
                reset = " Или отправь <code>авто</code>." if field not in {"characters", "max_tokens"} else ""
                pending[message.chat.id] = (field, ident)
                await screen(message, f"<b>{label}</b>\nОтправь число или диапазон от {minimum} до {maximum}. "
                             f"Для диапазона используй <code>мин..макс</code>.{reset}\n\n"
                             f"<blockquote>{PARAMETER_HELP[field]}</blockquote>",
                             keys([("Отмена", f"ui:ai:{ident}")]))
            elif action in labels:
                pending[message.chat.id] = (action, ident)
                tip = {
                    "instructions": "Опиши, на каком языке, в каком тоне и о чём писать. Чтобы очистить, отправь <code>—</code>.",
                    "model": "Отправь точный ID модели у выбранного провайдера.",
                    "drive_folder": "Отправь ссылку на папку Google Drive.",
                }[action]
                back = "photos" if action == "drive_folder" else "ai"
                await screen(message, f"<b>{labels[action]} · @{escape(profile.name)}</b>\n<blockquote>{tip}</blockquote>",
                             keys([("Отмена", f"ui:{back}:{ident}")]))
            elif action == "providers":
                rows = [[(name, f"ui:provider:{ident}:{name}")] for name in providers()
                        if len(f"ui:provider:{ident}:{name}".encode()) <= 64]
                await screen(message, "<b>Провайдер ИИ</b>\nВыбери подключение для этого профиля.",
                             keys(*rows, [("‹ Параметры ИИ", f"ui:ai:{ident}")]))
            elif action == "themes":
                await screen(message, "<b>Предпросмотр черновика</b>", keys(
                    *[[(label, f"ui:theme:{ident}:{value}")] for value, label in themes.items()],
                    [("‹ Профиль", f"ui:view:{ident}")],
                ))
            else:
                if action == "provider" and len(args) == 2 and args[1] in providers():
                    profiles.update(ident, "provider", args[1])
                    await ai_screen(message, profiles.all()[ident])
                    return
                if action == "theme" and len(args) == 2 and args[1] in {"dark", "light", "text"}:
                    profiles.update(ident, "theme", args[1])
                await detail(message, profiles.all()[ident])

    async def save(message, field, ident):
        value = message.text.strip()
        if field in {"adminadd", "admindel"}:
            if not re.fullmatch(r"[1-9][0-9]{0,15}", value):
                await message.answer("Отправь положительный числовой Telegram ID.")
                return
            uid = int(value)
            if field == "admindel" and uid == owner_id:
                await message.answer("Основной администратор задан в конфиге.")
                return
            (store.add_admin if field == "adminadd" else store.remove_admin)(uid)
            pending.pop(message.chat.id, None)
            await admin_screen(message, inline=False)
            return
        if field == "buffer_key":
            try:
                await message.delete()
            except TelegramAPIError:
                await message.answer("Telegram не удалил сообщение с ключом. Удали его из чата вручную.")
            if not re.fullmatch(r"[!-~]{12,512}", value):
                await message.answer("Ключ выглядит неверно. Отправь только ключ Buffer.")
                return
            if any(buffer.key == value for buffer in connections.values()):
                await message.answer("Этот ключ уже настроен. Для другого профиля нужен отдельный ключ.")
                return
            buffer = Buffer(connections["DEFAULT"].client, value)
            try:
                channels = {c["id"]: c async for c in buffer.channels() if c["id"] not in profiles.all()}
            except ServiceError:
                await message.answer("Buffer не подтвердил ключ. Проверь его и попробуй снова.")
                return
            if not channels:
                await message.answer("У ключа нет активных X-профилей, которые ещё можно добавить.")
                return
            pending.pop(message.chat.id, None)
            key_candidates[message.chat.id] = (buffer, channels)
            await screen(message, "<b>Найдены профили X</b>\nВыбери, какой именно профиль добавить.",
                         keys(*[[(f"@{c['name']}", f"ui:accept:{c['id']}")] for c in channels.values()],
                              [("Отмена", "ui:add")]), inline=False)
            return
        profile = profiles.all().get(ident)
        if not profile or not value or len(value) > (160 if field == "model" else 1800):
            await message.answer("Проверь значение и его длину.")
            return
        if field == "frequency":
            try:
                interval = 0 if value == "0" else parse_range(value, int, 1, 43200)
            except ValueError:
                await message.answer("Укажи минуты от 1 до 43200 или 0, чтобы выключить.")
                return
            profiles.set_frequency(ident, interval, int(time()) + 60 * pick(interval, int) if interval else 0)
            pending.pop(message.chat.id, None)
            await posting_screen(message, profiles.all()[ident], inline=False)
            return
        if field == "drive_folder":
            try:
                value = folder_id(value)
            except ValueError as error:
                await message.answer(str(error))
                return
        elif field in PARAMETERS:
            label, cast, minimum, maximum = PARAMETERS[field]
            try:
                if value.lower() == "авто" and field not in {"characters", "max_tokens"}:
                    value = None
                else:
                    value = parse_range(value, cast, minimum, maximum)
            except ValueError:
                await message.answer(f"{label}. Отправь число от {minimum} до {maximum}.")
                return
        elif field == "instructions" and value in {"—", "-"}:
            value = ""
        if pending.get(message.chat.id) == (field, ident):
            pending.pop(message.chat.id)
        if field == "topic":
            topics[message.chat.id, ident] = value
            await generation_screen(message, profile, inline=False)
        else:
            profiles.update(ident, field, value)
            if field == "drive_folder":
                profiles.update(ident, "media_source", "drive")
            updated = profiles.all()[ident]
            if field == "drive_folder":
                await photo_screen(message, updated, inline=False)
            else:
                await ai_screen(message, updated, inline=False)

    @router.message(F.reply_to_message.text.regexp(r"\[(model|instructions|topic):[\w-]+\]$"), F.text, ~F.text.startswith("/"))
    async def save_reply(message, bot):
        reply = message.reply_to_message
        if reply.from_user and reply.from_user.id == bot.id:
            await save(message, *re.search(r"\[(\w+):([\w-]+)\]$", reply.text).groups())

    @router.message(F.document, F.func(lambda message: pending.get(message.chat.id, (None,))[0] == "zip"))
    async def save_zip(message, bot):
        _, ident = pending[message.chat.id]
        profile = profiles.all().get(ident)
        document = message.document
        if not drive or not profile:
            await message.answer("Сначала выбери действующий профиль для загрузки ZIP.")
            return
        if not (document.file_name or "").lower().endswith(".zip") or (document.file_size or 0) > ZIP_LIMIT:
            await message.answer("Отправь ZIP до 20 МБ.")
            return
        try:
            payload = await bot.download(document, timeout=60)
            added, skipped = await drive.upload(ident, payload.getvalue())
        except ServiceError as error:
            await message.answer(str(error))
            return
        except TelegramAPIError:
            await message.answer("Telegram не загрузил архив. Попробуй отправить его ещё раз.")
            return
        if added:
            profiles.update(ident, "media_source", "archive")
        pending.pop(message.chat.id, None)
        await message.answer(f"@{profile.name}. Добавлено файлов — {added}. Пропущено — {skipped}.")
        await photo_screen(message, profiles.all()[ident], inline=False)

    @router.message(F.text, ~F.text.startswith("/"), F.func(lambda message: message.chat.id in pending))
    async def save_text(message):
        request = pending[message.chat.id]
        if request[0] == "zip":
            await message.answer("Отправь ZIP как файл.")
        else:
            await save(message, *request)


