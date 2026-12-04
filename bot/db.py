"""PostgreSQL: модели и мелкие хелперы. Все секреты хранятся в полях *_enc (Fernet)."""
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, DateTime, Float, ForeignKey, Integer,
                        String, Text, func, select)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from . import config

engine = create_async_engine(config.DATABASE_URL, pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Stamp:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SshKey(Stamp, Base):
    __tablename__ = "ssh_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    private_enc: Mapped[str | None] = mapped_column(Text)
    public: Mapped[str] = mapped_column(Text)


class Server(Stamp, Base):
    """SSH-доступ к серверу бота Bedolaga (для статистики кампаний и тарифов изнутри контейнера)."""
    __tablename__ = "servers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=22)
    username: Mapped[str] = mapped_column(String(64), default="root")
    auth: Mapped[str] = mapped_column(String(16), default="password")  # password | key
    password_enc: Mapped[str | None] = mapped_column(Text)
    key_id: Mapped[int | None] = mapped_column(ForeignKey("ssh_keys.id", ondelete="SET NULL"))
    host_key: Mapped[str | None] = mapped_column(Text)
    proxy: Mapped[str | None] = mapped_column(String(16))
    notes: Mapped[str | None] = mapped_column(Text)


class Bedolaga(Stamp, Base):
    """Подключение к боту Bedolaga: Web API (домен + токен) и, по желанию, SSH к его серверу."""
    __tablename__ = "bedolaga"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    server_id: Mapped[int | None] = mapped_column(ForeignKey("servers.id", ondelete="SET NULL"))
    hooks_domain: Mapped[str | None] = mapped_column(String(255))
    web_api_token_enc: Mapped[str | None] = mapped_column(Text)
    bot_token_enc: Mapped[str | None] = mapped_column(Text)
    install_dir: Mapped[str] = mapped_column(String(255), default="/opt/remnawave-bedolaga-telegram-bot")


class AdsProfile(Stamp, Base):
    """Профиль Telegram Ads: свой API-токен (ads.telegram.org/account/api)."""
    __tablename__ = "ads_profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    token_enc: Mapped[str] = mapped_column(Text)
    account_id: Mapped[str | None] = mapped_column(String(64))


class AdsAuto(Stamp, Base):
    """Авто-CPM объявления Telegram Ads: по показам за интервал поднимает или снижает CPM."""
    __tablename__ = "ads_auto"
    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("ads_profiles.id", ondelete="CASCADE"))
    ad_id: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_min: Mapped[int] = mapped_column(Integer, default=15)
    low_views: Mapped[int] = mapped_column(Integer, default=0)
    high_views: Mapped[int] = mapped_column(Integer, default=0)
    pct: Mapped[bool] = mapped_column(Boolean, default=False)
    step_up: Mapped[float] = mapped_column(Float, default=0.1)
    step_down: Mapped[float] = mapped_column(Float, default=0.1)
    min_cpm: Mapped[float] = mapped_column(Float, default=0)
    max_cpm: Mapped[float] = mapped_column(Float, default=0)
    notify: Mapped[str] = mapped_column(String(10), default="all")
    last_check: Mapped[float | None] = mapped_column(Float)
    last_views: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str | None] = mapped_column(Text)
    history: Mapped[str | None] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


MIGRATIONS: list[str] = []


async def init() -> None:
    from sqlalchemy import text
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for sql in MIGRATIONS:
            await conn.execute(text(sql))


# ---------- хелперы ----------
async def get(model, id_):
    try:
        id_ = int(id_)
    except (TypeError, ValueError):
        return None
    async with Session() as s:
        return await s.get(model, id_)


async def all_(model, *where, order=None):
    async with Session() as s:
        q = select(model)
        for w in where:
            q = q.where(w)
        q = q.order_by(order if order is not None else model.id)
        return list((await s.scalars(q)).all())


async def save(obj):
    async with Session() as s:
        obj = await s.merge(obj)
        await s.commit()
        return obj


async def delete(obj) -> None:
    async with Session() as s:
        o = await s.get(type(obj), obj.id)
        if o:
            await s.delete(o)
            await s.commit()


async def count(model) -> int:
    async with Session() as s:
        return await s.scalar(select(func.count()).select_from(model)) or 0


async def setting(key: str, default: str | None = None) -> str | None:
    async with Session() as s:
        row = await s.get(Setting, key)
        return row.value if row else default


async def set_setting(key: str, value: str | None) -> None:
    await save(Setting(key=key, value=value))


async def fix_sequences() -> None:
    """После вставки строк с явными id (импорт) — сдвинуть счётчики, чтобы новые id не совпали."""
    from sqlalchemy import text
    async with engine.begin() as conn:
        for t in ("ssh_keys", "servers", "bedolaga", "ads_profiles", "ads_auto"):
            await conn.execute(text(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), "
                                    f"COALESCE((SELECT MAX(id) FROM {t}), 0) + 1, false)"))
