import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def setting(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def required(name: str) -> str:
    value = setting(name)
    if not value:
        raise ValueError(f"Заполни {name} в .env.")
    return value


def load_config() -> None:
    load_dotenv(ROOT / ".env")

