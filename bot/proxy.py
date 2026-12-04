"""Имена контейнеров на сервере Bedolaga (задаются в карточке подключения)."""
import json

from . import db


async def containers(server: db.Server) -> dict:
    raw = await db.setting(f"ct:{server.id}")
    return json.loads(raw) if raw else {}
