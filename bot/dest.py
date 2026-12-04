"""Куда слать бэкапы: в личку владельцу или в группу (с топиком). Отдельно для каждого вида бэкапа."""
import json

from aiogram import Bot
from aiogram.types import FSInputFile

from . import config, db

KINDS = {
    "bot": "💾 Бэкап бота Marketing",
    "ads": "🤖 Решения автопилота Telegram Ads",
}


async def get(kind: str) -> dict:
    raw = await db.setting(f"dest:{kind}")
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    return {"chat": int(d.get("chat") or config.OWNER_ID), "thread": int(d["thread"]) if d.get("thread") else None}


async def set_(kind: str, chat: int | None, thread: int | None) -> None:
    await db.set_setting(f"dest:{kind}", json.dumps({"chat": chat, "thread": thread}) if chat else None)


def label(d: dict) -> str:
    if d["chat"] == config.OWNER_ID:
        return "мне в личку"
    return f"чат {d['chat']}" + (f", топик {d['thread']}" if d.get("thread") else "")


async def send_file(bot: Bot, kind: str, path, caption: str, **kw):
    d = await get(kind)
    try:
        return await bot.send_document(d["chat"], FSInputFile(path), caption=caption,
                                       message_thread_id=d["thread"], **kw)
    except Exception:
        if d["chat"] == config.OWNER_ID:
            raise
        # группа недоступна (бота выгнали, топик удалён) — не теряем бэкап
        return await bot.send_document(config.OWNER_ID, FSInputFile(path),
                                       caption=caption + "\n\n⚠️ В заданный чат не ушло — прислал сюда.", **kw)
