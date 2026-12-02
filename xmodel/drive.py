import asyncio
import logging
import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from time import time

import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials

from .config import ROOT, setting
from .services import ServiceError

DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
logger = logging.getLogger(__name__)


def folder_id(value):
    parsed = urlsplit(value)
    if parsed.scheme == "https" and parsed.netloc == "drive.google.com":
        match = re.search(r"/folders/([A-Za-z0-9_-]+)(?:/|$)", parsed.path)
        if match:
            return match[1]
    if re.fullmatch(r"[A-Za-z0-9_-]{10,150}", value):
        return value
    raise ValueError("Отправь ссылку на папку Google Drive или её ID.")


class Drive:
    def __init__(self, client):
        self.client = client
        self.credentials = None

    async def request(self, method, path="", **kwargs):
        try:
            if self.credentials is None:
                path_to_key = ROOT / Path(setting("DRIVE_SERVICE_ACCOUNT_FILE", "data/drive-service-account.json"))
                self.credentials = Credentials.from_service_account_file(
                    str(path_to_key), scopes=["https://www.googleapis.com/auth/drive"]
                )
            if not self.credentials.valid:
                await asyncio.to_thread(self.credentials.refresh, Request())
            response = await self.client.request(
                method, DRIVE_FILES + path,
                headers={"Authorization": f"Bearer {self.credentials.token}"}, timeout=20, **kwargs,
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as error:
            raise ServiceError(f"Google Drive вернул HTTP {error.response.status_code}. Проверь доступ к папке.") from None
        except (OSError, ValueError, httpx.RequestError, GoogleAuthError):
            raise ServiceError("Google Drive недоступен. Проверь JSON сервисного аккаунта и доступ редактора.") from None

    async def photos(self, folder):
        params = {
            "q": f"'{folder_id(folder)}' in parents and trashed=false",
            "fields": "nextPageToken,files(id,name,mimeType,size,webContentLink,capabilities(canEdit))",
            "pageSize": 100,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "orderBy": "name",
        }
        while True:
            page = await self.request("GET", params=params)
            for item in page["files"]:
                if (item["mimeType"] in IMAGE_TYPES and item.get("webContentLink")
                        and int(item.get("size", 0)) <= 5_000_000
                        and item.get("capabilities", {}).get("canEdit")
                        and not PurePosixPath(item["name"]).stem.lower().endswith("_done")):
                    yield item
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

    async def public_image(self, url):
        if not url.startswith(("https://drive.google.com/", "https://drive.usercontent.google.com/")):
            return None
        try:
            async with self.client.stream("GET", url, follow_redirects=True, timeout=15) as result:
                if not result.is_success or result.headers.get("content-type", "").split(";")[0] not in IMAGE_TYPES:
                    return None
                data = bytearray()
                async for chunk in result.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 5_000_000:
                        return None
                return bytes(data)
        except httpx.RequestError:
            return None

    async def mark_done(self, file_id):
        # Read the current name so retries are idempotent and preserve external renames.
        item = await self.request("GET", f"/{file_id}", params={"fields": "name", "supportsAllDrives": "true"})
        path = PurePosixPath(item["name"])
        if not path.stem.lower().endswith("_done"):
            await self.request("PATCH", f"/{file_id}", params={"supportsAllDrives": "true"},
                               json={"name": path.stem + "_done" + path.suffix})


async def finish_photo(store, drive, draft_id, post):
    photo = store.photo(draft_id)
    if not photo or photo.marked or str(post.get("status", "")).lower() != "sent":
        return
    try:
        await drive.mark_done(photo.file_id)
    except ServiceError:
        store.defer_photo(draft_id, int(time()) + 900)
        logger.warning("Drive rename pending for draft %s", draft_id)
    else:
        store.mark_photo(draft_id)


async def watch_photos(store, profiles, connections, drive):
    while True:
        now = int(time())
        for draft in store.due_photos(now):
            profile = profiles.all().get(draft.destination)
            buffer = connections.get(profile.connection) if profile else None
            store.defer_photo(draft.id, now + 900)
            if buffer:
                try:
                    post = await buffer.status(draft.post_id)
                    await finish_photo(store, drive, draft.id, post)
                except ServiceError:
                    logger.warning("Could not check photo post %s", draft.id)
        await asyncio.sleep(45)


