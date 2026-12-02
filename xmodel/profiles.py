import os
import re
import sqlite3
import random
from contextlib import closing
from dataclasses import dataclass

from .config import setting

PARAMETERS = {
    "characters": ("Символы", int, 0, 1800),
    "max_tokens": ("Токены ответа", int, 16, 8192),
    "temperature": ("Температура", float, 0, 2),
    "top_p": ("Top P", float, 0, 1),
    "frequency_penalty": ("Штраф за частоту", float, -2, 2),
    "presence_penalty": ("Штраф за повтор темы", float, -2, 2),
}

PROFILE_COLUMNS = {
    "connection": "TEXT NOT NULL DEFAULT 'DEFAULT'",
    "characters": "INTEGER NOT NULL DEFAULT 280",
    "max_tokens": "INTEGER NOT NULL DEFAULT 256",
    "temperature": "REAL",
    "top_p": "REAL",
    "frequency_penalty": "REAL",
    "presence_penalty": "REAL",
    "drive_folder": "TEXT NOT NULL DEFAULT ''",
    "photo_mode": "TEXT NOT NULL DEFAULT 'off'",
    "post_format": "TEXT NOT NULL DEFAULT 'text'",
    "frequency": "TEXT NOT NULL DEFAULT '0'",
    "next_build": "INTEGER NOT NULL DEFAULT 0",
    "media_source": "TEXT NOT NULL DEFAULT 'archive'",
}

POST_FORMATS = {"text": "Только текст", "photo": "Только фото", "mixed": "Текст и фото"}


def parse_range(value, cast, minimum, maximum):
    value = value.strip().replace(",", ".")
    match = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(?:\.\.|[–—-])\s*(-?\d+(?:\.\d+)?)", value)
    if match:
        low, high = map(cast, match.groups())
        if minimum <= low <= high <= maximum:
            return f"{low}..{high}"
    else:
        number = cast(value)
        if minimum <= number <= maximum:
            return number
    raise ValueError("Недопустимый диапазон")


def pick(value, cast):
    if isinstance(value, str) and ".." in value:
        low, high = map(cast, value.split(".."))
        return random.randint(low, high) if cast is int else round(random.uniform(low, high), 4)
    return cast(value) if value is not None else None

def providers():
    names = {m[1] for key in os.environ if (m := re.fullmatch(r"AI_([A-Z0-9_]+)_URL", key))
             and setting(key).startswith("https://") and setting(f"AI_{m[1]}_KEY")}
    if setting("VENICE_API_KEY"):
        names.add("VENICE")
    return sorted(names)


@dataclass
class Profile:
    id: str
    name: str
    provider: str
    model: str
    instructions: str
    theme: str
    connection: str
    characters: int
    max_tokens: int
    temperature: float | None
    top_p: float | None
    frequency_penalty: float | None
    presence_penalty: float | None
    drive_folder: str
    photo_mode: str
    post_format: str
    frequency: str
    next_build: int
    media_source: str


class Profiles:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS profiles (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL,
                model TEXT NOT NULL, instructions TEXT NOT NULL, theme TEXT NOT NULL,
                connection TEXT NOT NULL DEFAULT 'DEFAULT')""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(profiles)")}
            for name, definition in PROFILE_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE profiles ADD COLUMN {name} {definition}")
            if "post_format" not in columns:
                db.execute("UPDATE profiles SET post_format='mixed' WHERE photo_mode IN ('auto','manual')")
            if "media_source" not in columns:
                db.execute("UPDATE profiles SET media_source='drive' WHERE drive_folder != ''")

    def add(self, channel, connection="DEFAULT"):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO profiles(id,name,provider,model,instructions,theme,connection)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name
                WHERE profiles.connection=excluded.connection""",
                (channel["id"], channel["name"], "VENICE",
                 setting("VENICE_MODEL") or "venice-uncensored-1-2", "", "dark", connection))

    def all(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            fields = ",".join(Profile.__dataclass_fields__)
            return {row["id"]: Profile(**row) for row in db.execute(f"SELECT {fields} FROM profiles ORDER BY name")}

    def update(self, channel, field, value):
        if field not in {"provider", "model", "instructions", "theme", *PROFILE_COLUMNS}:
            raise ValueError("Неизвестный параметр")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(f"UPDATE profiles SET {field}=? WHERE id=?", (value, channel))

    def set_frequency(self, channel, value, due):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE profiles SET frequency=?, next_build=? WHERE id=?", (value, due, channel))

    def advance(self, profile, due):
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(db.execute("""
                UPDATE profiles SET next_build=? WHERE id=? AND frequency=? AND next_build=?
            """, (due, profile.id, profile.frequency, profile.next_build)).rowcount)


