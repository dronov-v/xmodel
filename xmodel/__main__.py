import argparse
import asyncio
import logging
from contextlib import suppress

import httpx
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError

from .bot import build_router
from .config import ROOT, load_config, required, setting
from .archive import ArchiveDrive
from .drive import watch_photos
from .profiles import Profiles
from .services import Buffer, ServiceError, TextGenerator
from .store import DraftStore


async def run(command: str, topic: str):
    load_config()
    async with httpx.AsyncClient() as client:
        if command == "channels":
            channels = [channel async for channel in Buffer(client).channels()]
            if not channels:
                print("Подключи профиль X в Buffer, затем повтори команду.")
            for channel in channels:
                print(f"{channel['name']}  {channel['id']}")
            return
        generator = TextGenerator(client)
        if command == "generate":
            print(await generator.generate(topic))
            return
        token = required("TELEGRAM_BOT_TOKEN")
        owner = setting("TELEGRAM_OWNER_ID")
        if owner and (not owner.isdecimal() or int(owner) < 1):
            raise ValueError("TELEGRAM_OWNER_ID должен быть положительным числом.")
        required("TELEGRAM_OWNER_ID")
        channel_id = required("BUFFER_CHANNEL_ID")
        connections = Buffer.connections(client)
        buffer = connections["DEFAULT"]
        channels = {c["id"]: c async for c in buffer.channels()}
        if channel_id not in channels:
            raise ValueError("Укажи ID активного профиля X из команды channels.")
        channel_name = channels[channel_id]["name"]
        async with Bot(token) as bot:
            account = await bot.get_me()
            print(f"Бот @{account.username} запущен. Режим — {channel_name}.", flush=True)
            if not owner:
                print("Доступна команда /id. Сохрани ID в .env и перезапусти бота.", flush=True)
            store = DraftStore(ROOT / "data" / "drafts.sqlite3")
            drive = ArchiveDrive(client)
            media_runner = None if setting("MEDIA_STANDALONE") == "1" else await drive.start_media()
            dispatcher = Dispatcher()
            dispatcher.include_router(build_router(
                int(owner), store, generator, connections, channel_id, channel_name, drive
            ))
            photo_task = asyncio.create_task(watch_photos(store, Profiles(store.path), connections, drive))
            try:
                await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False)
            finally:
                photo_task.cancel()
                with suppress(asyncio.CancelledError):
                    await photo_task
                if media_runner:
                    await media_runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Локальный редактор постов для X")
    parser.add_argument("command", nargs="?", choices=["bot", "generate", "channels"], default="bot")
    parser.add_argument("topic", nargs="?", default="Первая прогулка после снегопада")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        asyncio.run(run(args.command, args.topic))
    except (ValueError, ServiceError, TokenValidationError) as error:
        parser.exit(1, f"{error}\n")
    except TelegramAPIError as error:
        parser.exit(1, f"Telegram не запустился ({type(error).__name__}). Проверь токен и подключение.\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

