import asyncio
import hashlib
import hmac
import re
import secrets
import stat
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import httpx
from aiohttp import web
from PIL import Image, UnidentifiedImageError

from .config import ROOT, load_config, setting
from .drive import Drive
from .services import ServiceError

ZIP_LIMIT = 20_000_000
IMAGE_LIMIT = 5_000_000
FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}
CHANNEL = r"[A-Za-z0-9_-]{1,64}"
REFERENCE = re.compile(rf"zip:({CHANNEL}):([a-f0-9]{{64}})")


def media_kind(name):
    extension = Path(name).suffix.lower()
    return {".mp4": "video", ".gif": "animation"}.get(extension, "photo")


class ArchiveDrive(Drive):
    def __init__(self, client, root=None):
        super().__init__(client)
        self.root = root or ROOT / "data" / "media"
        self.base = setting("MEDIA_PUBLIC_URL").rstrip("/")
        self.tunnel_file = setting("MEDIA_TUNNEL_URL_FILE")
        if self.base:
            parsed = urlsplit(self.base)
            if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment or parsed.username:
                raise ValueError("MEDIA_PUBLIC_URL должен быть публичным HTTPS-адресом.")
        if self.base or self.tunnel_file:
            self.secret = setting("MEDIA_SIGNING_KEY").encode()
            if len(self.secret) < 32:
                raise ValueError("MEDIA_SIGNING_KEY должен содержать не менее 32 символов.")

    def folder(self, channel):
        if not re.fullmatch(CHANNEL, channel):
            raise ServiceError("Неверный ID канала для папки фото.")
        return self.root / channel

    async def upload(self, channel, content):
        return await asyncio.to_thread(self.extract, channel, content)

    def extract(self, channel, content):
        if not content or len(content) > ZIP_LIMIT:
            raise ServiceError("Отправь ZIP до 20 МБ.")
        folder = self.folder(channel)
        folder.mkdir(parents=True, exist_ok=True)
        used = sum(p.stat().st_size for p in folder.glob("*/*") if p.is_file())
        added = skipped = 0
        try:
            with ZipFile(BytesIO(content)) as archive:
                files = archive.infolist()
                if len(files) > 400 or sum(entry.file_size for entry in files) > 100_000_000:
                    raise ServiceError("Архив слишком большой после распаковки. Раздели его на несколько ZIP.")
                for entry in files:
                    name = Path(entry.filename.replace("\\", "/").rsplit("/", 1)[-1])
                    suffix = name.suffix.lower()
                    maximum = {".mp4": ZIP_LIMIT, ".gif": 15_000_000}.get(suffix, IMAGE_LIMIT)
                    if (entry.is_dir() or stat.S_ISLNK(entry.external_attr >> 16)
                            or suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4"}
                            or entry.file_size > maximum or name.stem.lower().endswith("_done")):
                        skipped += 1
                        continue
                    with archive.open(entry) as stream:
                        image = stream.read(maximum + 1)
                    if len(image) > maximum:
                        skipped += 1
                        continue
                    extension = self.valid_format(image, suffix)
                    if not extension:
                        skipped += 1
                        continue
                    digest = hashlib.sha256(image).hexdigest()
                    destination = folder / digest
                    if destination.exists() or used + len(image) > 250_000_000:
                        skipped += 1
                        continue
                    label = re.sub(r"[^\w .-]", "_", name.stem).strip(" .")[:80] or "photo"
                    staging = folder / (".upload-" + secrets.token_hex(8))
                    staging.mkdir()
                    staged_file = staging / (label + extension)
                    try:
                        staged_file.write_bytes(image)
                        staging.rename(destination)
                    except OSError:
                        staged_file.unlink(missing_ok=True)
                        staging.rmdir()
                        if not destination.exists():
                            raise
                        skipped += 1
                        continue
                    used += len(image)
                    added += 1
        except (BadZipFile, RuntimeError, NotImplementedError, OSError):
            if added == 0:
                raise ServiceError("Не удалось распаковать ZIP. Проверь архив и свободное место.") from None
        return added, skipped

    @staticmethod
    def valid_format(image, suffix):
        if suffix == ".mp4":
            # MP4 starts with an ISO Base Media File Type box.
            return ".mp4" if len(image) >= 16 and image[4:8] == b"ftyp" else None
        try:
            with Image.open(BytesIO(image)) as decoded:
                extension = FORMATS.get(decoded.format)
                maximum = 15_000_000 if decoded.format == "GIF" else IMAGE_LIMIT
                if extension and decoded.width * decoded.height <= 24_000_000 and len(image) <= maximum:
                    decoded.verify()
                    return extension
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            pass
        return None

    def stock(self, channel, reserved):
        result = {kind: [0, 0, 0] for kind in ("photo", "animation", "video")}
        for path in self.folder(channel).glob("*/*"):
            if not path.is_file() or not re.fullmatch(r"[a-f0-9]{64}", path.parent.name):
                continue
            ref = f"zip:{channel}:{path.parent.name}"
            index = 0 if path.stem.lower().endswith("_done") else 1 if ref in reserved else 2
            result[media_kind(path.name)][index] += 1
        return result

    def find(self, ref, *, completed=False):
        match = REFERENCE.fullmatch(ref)
        if not match:
            return None
        folder = self.folder(match[1]) / match[2]
        return next((p for p in folder.glob("*") if p.is_file()
                     and (completed or not p.stem.lower().endswith("_done"))), None)

    async def archive_photos(self, channel):
        for folder in sorted(self.folder(channel).glob("*")):
            ref = f"zip:{channel}:{folder.name}"
            photo = self.find(ref)
            if photo:
                yield {"id": ref, "name": photo.name, "webContentLink": ref}

    async def public_image(self, url):
        if url.startswith("zip:"):
            path = self.find(url, completed=True)
            return await asyncio.to_thread(path.read_bytes) if path else None
        return await super().public_image(url)

    async def mark_done(self, file_id):
        if file_id.startswith("zip:"):
            path = self.find(file_id)
            if path:
                path.rename(path.with_stem(path.stem + "_done"))
        else:
            await super().mark_done(file_id)

    def signature(self, channel, digest):
        return hmac.new(self.secret, f"{channel}/{digest}".encode(), hashlib.sha256).hexdigest()

    def share(self, url):
        match = REFERENCE.fullmatch(url)
        if not match:
            return url
        base = self.base
        if not base and self.tunnel_file:
            try:
                candidate = (ROOT / self.tunnel_file).read_text(encoding="utf-8").strip()
                if re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", candidate):
                    base = candidate
            except FileNotFoundError:
                pass
        if not base:
            raise ServiceError("Фото готово, но серверу нужен публичный HTTPS для передачи файла в Buffer.")
        signature = self.signature(match[1], match[2])
        return f"{base}/xmodel-media/{match[1]}/{match[2]}/{signature}"

    async def delivery_url(self, url):
        link = self.share(url)
        try:
            response = await self.client.head(link, timeout=10)
            if response.is_success and response.headers.get("content-type", "").startswith(("image/", "video/")):
                return link
        except httpx.RequestError:
            pass
        raise ServiceError("Публичная ссылка на фото недоступна. Настрой HTTPS для выдачи файлов.")

    async def serve(self, request):
        channel, digest, signature = (request.match_info[key] for key in ("channel", "digest", "signature"))
        if not re.fullmatch(r"[a-f0-9]{64}", signature) or not hmac.compare_digest(self.signature(channel, digest), signature):
            raise web.HTTPNotFound()
        path = self.find(f"zip:{channel}:{digest}")
        if not path:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "private, no-store"})

    async def start_media(self):
        if not (self.base or self.tunnel_file):
            return None
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", int(setting("MEDIA_PORT", "8769"))).start()
        return runner

    def app(self):
        app = web.Application()
        app.router.add_get("/xmodel-media/{channel}/{digest}/{signature}", self.serve)
        return app


if __name__ == "__main__":
    load_config()
    media = ArchiveDrive(None)
    if not (media.base or media.tunnel_file):
        raise SystemExit("Настрой MEDIA_PUBLIC_URL или MEDIA_TUNNEL_URL_FILE.")
    web.run_app(media.app(), host="127.0.0.1", port=int(setting("MEDIA_PORT", "8769")), access_log=None)


