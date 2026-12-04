"""Главное меню, ⚙️ Бот: бэкапы, обновление, перенос из vpn-master, куда слать."""
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .. import backup, config, db, selfupdate
from ..ui import Card, card_html, h, kb, say, show

router = Router(name="common")


async def main_card() -> Card:
    st = selfupdate.status()
    return Card("📣 Marketing", [
        ("📣 Профилей Telegram Ads", str(await db.count(db.AdsProfile))),
        ("🤖 Ботов Bedolaga", str(await db.count(db.Bedolaga))),
    ], footer=f"версия {st.get('commit', '?')}" if st else None)


async def main_text() -> str:
    return card_html(await main_card())


MAIN_KB = kb([("📣 Telegram Ads", "ads", "primary")],
             [("🤖 Bedolaga", "bd:list"), ("⚙️ Бот", "bot")],
             [("❓ Помощь", "help")])


@router.message(CommandStart())
@router.message(Command("menu"))
async def start(m: Message, state: FSMContext):
    await state.clear()
    await show(m, await main_text(), MAIN_KB, card=await main_card())


@router.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, await main_text(), MAIN_KB, card=await main_card())


@router.callback_query(F.data == "help")
async def help_(c: CallbackQuery):
    await show(c, "❓ <b>Marketing</b>\n\n"
                  "<b>📣 Telegram Ads</b> — профили (API-токены), объявления, бюджет, статистика, транзакции и "
                  "🤖 автопилот: волнами проверяет ваш список ботов с CPM от 0.10, сам подбирает цену, отсеивает "
                  "накрутку и собирает рабочих ботов в пачки по классам.\n\n"
                  "<b>🤖 Bedolaga</b> — подключение к вашему боту Bedolaga: у каждого объявления своя рекламная "
                  "кампания, видно регистрации, оплаты и окупаемость. Нужны домен вебхуков и токен Web API; "
                  "SSH к серверу — для тарифов, статистики и обхода бага с созданием кампаний.\n\n"
                  "<b>⚙️ Бот</b> — бэкап (дамп базы + ключ шифрования), автообновление из git, "
                  "перенос данных из vpn-master.\n\n"
                  "Команды: /menu — меню, /cancel — отменить ввод.",
               kb([("⬅️ Назад", "menu")]))


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=MAIN_KB)


# ------------------------------------------------------------------ ⚙️ Бот
@router.callback_query(F.data == "bot")
async def bot_menu(c: CallbackQuery):
    st = selfupdate.status()
    ver = f"<code>{h(st.get('commit', '?'))}</code> {h(st.get('subject', ''))}" if st else "updater не запущен"
    await show(c, f"⚙️ <b>Бот</b>\nВерсия: {ver}",
               kb([("💾 Бэкап бота", "bk"), ("🔄 Обновление", "su")],
                  [("📥 Перенос из vpn-master", "imp", "primary")],
                  [("⬅️ Меню", "menu")]))


# ------------------------------------------------------------------ 🔄 автообновление
RESULT = {"idle": "—", "up_to_date": "✅ актуальная", "available": "🆕 есть обновление", "updated": "✅ обновлён",
          "updating": "⏳ обновляется…", "error": "⚠️ ошибка"}


@router.callback_query(F.data == "su")
async def su_menu(c: CallbackQuery):
    st = selfupdate.status()
    minutes = int(await db.setting("autoupdate_interval", "60") or 0)
    if not st:
        text = ("🔄 <b>Автообновление бота</b>\n\n⚠️ Контейнер <code>marketing-updater</code> не отвечает.\n"
                "Обнови один раз вручную на сервере, дальше бот будет обновляться сам:\n"
                "<code>cd /opt/marketing && git pull && docker compose up -d --build</code>")
    else:
        checked = st.get("checked")
        when = datetime.fromtimestamp(float(checked), timezone.utc).strftime("%d.%m %H:%M UTC") if checked else "—"
        msg = st.get("message", "")
        if st.get("result") == "available":
            msg = "\n" + "\n".join("• " + x for x in msg.split(";") if x)
        text = (f"🔄 <b>Автообновление бота</b> (git → пересборка)\n\n"
                f"Версия: <code>{h(st.get('commit'))}</code> {h(st.get('subject', ''))}\n"
                f"Проверка: {h(when)} — {RESULT.get(st.get('result'), h(st.get('result')))} {h(msg)}\n"
                f"Ветка: <code>{h(await db.setting('autoupdate_branch', 'main'))}</code>")
    rows = [[("🔍 Проверить", "su:check"), ("⬆️ Обновить сейчас", "su:now")],
            [(("✅ " if minutes == m else "") + label, f"su:i:{m}") for label, m in selfupdate.INTERVALS[:3]],
            [(("✅ " if minutes == m else "") + label, f"su:i:{m}") for label, m in selfupdate.INTERVALS[3:]],
            [("📜 Лог", "su:log"), ("⬅️ Назад", "bot")]]
    auto = ("выкл" if not minutes else "⚡ сразу после коммита (проверка раз в минуту)" if minutes == 1
            else f"каждые {minutes} мин")
    await show(c, text + f"\n\nАвтоматически: {auto}", kb(*rows))


@router.callback_query(F.data.startswith("su:i:"))
async def su_interval(c: CallbackQuery):
    await db.set_setting("autoupdate_interval", c.data.split(":")[2])
    await selfupdate.sync_files()
    await su_menu(c)


@router.callback_query(F.data.in_({"su:check", "su:now"}))
async def su_go(c: CallbackQuery):
    selfupdate.request("check" if c.data == "su:check" else "update")
    await c.answer("Запрос отправлен updater-у — через ~20 сек обнови экран" +
                   (". Если есть новое, бот перезапустится и напишет." if c.data == "su:now" else ""), show_alert=True)


@router.callback_query(F.data == "su:log")
async def su_log(c: CallbackQuery):
    await say(c, f"<pre>{h(selfupdate.log_tail()[-3500:]) or 'лог пуст'}</pre>", kb([("⬅️ Назад", "su")]))


async def notify_if_updated(bot: Bot) -> None:
    await selfupdate.sync_files()
    st = selfupdate.status()
    commit = st.get("commit")
    last = await db.setting("last_commit")
    if commit and commit != last:
        await db.set_setting("last_commit", commit)
        if last:
            try:
                await bot.send_message(config.OWNER_ID, f"🔄 Бот обновлён: <code>{h(last)}</code> → <code>{h(commit)}</code>\n"
                                                        f"{h(st.get('subject', ''))}")
            except Exception:  # noqa: BLE001
                pass


# ------------------------------------------------------------------ 💾 бэкап бота
class Restore(StatesGroup):
    waiting = State()
    confirm = State()


BACKUP_HOURS = ["0", "6", "12", "24", "72"]


@router.callback_query(F.data == "bk")
async def bk_menu(c: CallbackQuery):
    from .. import dest
    hours = await db.setting("backup_hours", "24")
    last = await db.setting("backup_last")
    await show(c, "💾 <b>Бэкап бота</b>\n\n"
                  "Архив: полный дамп базы (профили Ads, автопилоты, пресеты, подключения Bedolaga, настройки) "
                  "+ master.key.\n⚠️ В архиве ключ расшифровки — храни его как пароли.\n\n"
                  f"Автобэкап: {'выкл' if hours == '0' else f'каждые {hours} ч'}\n"
                  f"Последний: {h(last or '—')}\n"
                  f"Хранить на сервере бота: {backup.policy_text(await backup.keep_policy('bk_keep', 10))}",
               kb([("💾 Сделать сейчас", "bk:now"), ("♻️ Восстановить", "bk:res")],
                  [("🗂 Сколько хранить", "keep:bk")],
                  [("📬 Куда слать: " + dest.label(await dest.get("bot")), "dst:bot:bk")],
                  [(("✅ " if hours == x else "") + ("выкл" if x == "0" else f"{x}ч"), f"bk:h:{x}") for x in BACKUP_HOURS],
                  [("⬅️ Назад", "bot")]))


async def send_backup(bot: Bot) -> None:
    path = await backup.make()
    pol = await backup.keep_policy("bk_keep", 10)
    backup.prune(list(path.parent.glob("marketing-*.tar.gz")), pol["keep"], pol["days"])
    from .. import dest
    await dest.send_file(bot, "bot", path, caption=f"💾 Бэкап Marketing · {path.stat().st_size // 1024} КБ\n"
                                                    "Внутри ключ шифрования — не пересылай.")
    await db.set_setting("backup_last", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))


@router.callback_query(F.data == "bk:now")
async def bk_now(c: CallbackQuery, bot: Bot):
    await c.answer("Делаю бэкап…")
    try:
        await send_backup(bot)
    except Exception as e:  # noqa: BLE001
        await say(c, f"❌ {h(e)}")


@router.callback_query(F.data.startswith("bk:h:"))
async def bk_hours(c: CallbackQuery):
    await db.set_setting("backup_hours", c.data.split(":")[2])
    await bk_menu(c)


@router.callback_query(F.data == "bk:res")
async def bk_restore(c: CallbackQuery, state: FSMContext):
    await state.set_state(Restore.waiting)
    await show(c, "♻️ Пришли файл бэкапа <code>marketing-*.tar.gz</code> одним сообщением.",
               kb([("✖️ Отмена", "f:x")]))


@router.message(Restore.waiting, F.document)
async def bk_got_file(m: Message, state: FSMContext, bot: Bot):
    path = config.DATA_DIR / "restore-upload.tar.gz"
    await bot.download(m.document, destination=path)
    await state.set_state(Restore.confirm)
    await m.answer("⚠️ Текущие данные бота будут <b>заменены</b> данными из бэкапа. Продолжить?",
                   reply_markup=kb([("♻️ Да, восстановить", "bk:resok"), ("✖️ Отмена", "f:x")]))


@router.callback_query(Restore.confirm, F.data == "bk:resok")
async def bk_restore_ok(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer("Восстанавливаю…")
    try:
        await backup.restore(config.DATA_DIR / "restore-upload.tar.gz")
    except Exception as e:  # noqa: BLE001
        return await say(c, f"❌ Не вышло: <code>{h(e)}</code>")
    finally:
        (config.DATA_DIR / "restore-upload.tar.gz").unlink(missing_ok=True)
    await say(c, "✅ Бэкап восстановлен.", MAIN_KB)


async def autobackup_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(600)
        try:
            hours = int(await db.setting("backup_hours", "24") or 0)
            if hours <= 0:
                continue
            last = await db.setting("backup_ts")
            now = datetime.now(timezone.utc).timestamp()
            if last and now - float(last) < hours * 3600:
                continue
            await db.set_setting("backup_ts", str(now))
            await send_backup(bot)
        except Exception as e:  # noqa: BLE001
            try:
                await bot.send_message(config.OWNER_ID, f"⚠️ Автобэкап не удался: <code>{h(e)}</code>")
            except Exception:  # noqa: BLE001
                pass


# ------------------------------------------------------------------ 📥 перенос из vpn-master
class Import(StatesGroup):
    waiting = State()


@router.callback_query(F.data == "imp")
async def imp_menu(c: CallbackQuery, state: FSMContext):
    await state.set_state(Import.waiting)
    await show(c, "📥 <b>Перенос из vpn-master</b>\n\n"
                  "1. В vpn-master: 📣 Telegram Ads → <b>📦 Перенос в Marketing</b> — бот пришлёт файл "
                  "<code>ads-export-*.json</code>.\n"
                  "2. Перешли этот файл сюда одним сообщением.\n\n"
                  "Перенесу профили Ads, автопилоты (с разведкой, пачками и очередью), пресеты ботов, тексты, "
                  "подключения Bedolaga (с SSH к их серверу), курс TON и ключ Wallet. Что уже есть здесь с теми же "
                  "номерами — заменю.\n\n⚠️ После переноса выключи автопилоты в vpn-master, чтобы два бота не "
                  "управляли одними объявлениями.", kb([("✖️ Отмена", "f:x")]))


@router.message(Import.waiting, F.document)
async def imp_file(m: Message, state: FSMContext, bot: Bot):
    from .. import transfer
    await state.clear()
    try:
        data = json.loads((await bot.download(m.document)).read().decode("utf-8-sig"))
        res = await transfer.import_(data)
    except Exception as e:  # noqa: BLE001
        return await say(m, f"❌ Не перенёс: <code>{h(e)}</code>", kb([("🔁 Ещё раз", "imp"), ("⬅️ Назад", "bot")]))
    try:
        await m.delete()  # в файле токены и пароли — не оставляем в чате
    except Exception:  # noqa: BLE001
        pass
    await say(m, "✅ <b>Перенесено</b>\n" + "\n".join(f"• {h(x)}" for x in res) +
              "\n\nФайл из чата удалил — в нём были токены. Удали его и в vpn-master.",
              kb([("📣 Telegram Ads", "ads"), ("⬅️ Меню", "menu")]))


# ------------------------------------------------------------------ 📬 куда слать
class Dest(StatesGroup):
    chat = State()


_BACKS = {"bk": "bk", "ap": "ads"}


@router.callback_query(F.data.startswith("dst:"))
async def dst_menu(c: CallbackQuery, state: FSMContext):
    from .. import dest
    _, kind, back, *rest = c.data.split(":")
    if rest and rest[0] == "me":
        await dest.set_(kind, None, None)
    elif rest and rest[0] == "set":
        await state.set_state(Dest.chat)
        await state.update_data(kind=kind, back=back)
        return await show(c, "📬 Пришли <b>ID чата</b> (группа — <code>-100…</code>) и, если нужен топик, его ID через пробел.\n"
                             "Например: <code>-1001234567890 24393</code>\n\n"
                             "Бот должен быть в группе и иметь право писать.", kb([("✖️ Отмена", f"dst:{kind}:{back}")]))
    d = await dest.get(kind)
    await show(c, f"📬 <b>{h(dest.KINDS.get(kind, kind))}</b>\nСейчас: {h(dest.label(d))}",
               kb([("👤 Мне в личку", f"dst:{kind}:{back}:me"), ("👥 В группу / топик", f"dst:{kind}:{back}:set")],
                  [("⬅️ Назад", _BACKS.get(back, "bot"))]))


@router.message(Dest.chat)
async def dst_got(m: Message, state: FSMContext, bot: Bot):
    from .. import dest
    data = await state.get_data()
    await state.clear()
    chat = thread = None
    if m.forward_origin is not None and getattr(m.forward_origin, "chat", None):
        chat = m.forward_origin.chat.id
    else:
        parts = (m.text or "").split()
        if parts and parts[0].lstrip("-").isdigit():
            chat = int(parts[0])
            thread = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    back = f"dst:{data['kind']}:{data['back']}"
    if not chat:
        return await say(m, "❌ Не понял ID чата.", kb([("🔁 Ещё раз", back + ":set")]))
    try:
        await bot.send_message(chat, "✅ Marketing: сюда будут приходить — " + h(dest.KINDS.get(data["kind"], "")),
                               message_thread_id=thread, disable_notification=True)
    except Exception as e:  # noqa: BLE001
        return await say(m, f"❌ Не могу написать в этот чат: <code>{h(e)}</code>", kb([("🔁 Ещё раз", back + ":set")]))
    await dest.set_(data["kind"], chat, thread)
    await say(m, f"✅ Будут приходить: {h(dest.label(await dest.get(data['kind'])))}", kb([("⬅️ Назад", back)]))


# ------------------------------------------------------------------ 🗂 сколько хранить бэкапов
KEEP_COUNTS = [3, 5, 10, 20, 50, 0]
KEEP_DAYS = [0, 7, 14, 30, 90]


@router.callback_query(F.data.startswith("keep:"))
async def keep_menu(c: CallbackQuery):
    rest = c.data.split(":")[2:]
    key = "bk_keep"
    if rest:
        if rest[0] == "k":
            await backup.set_keep_policy(key, keep=int(rest[1]))
        elif rest[0] == "d":
            await backup.set_keep_policy(key, days=float(rest[1]))
        pol = await backup.keep_policy(key, 10)
        backup.prune(list(Path(config.DATA_DIR).glob("**/marketing-*.tar.gz")), pol["keep"], pol["days"])
    pol = await backup.keep_policy(key, 10)
    rows = [[((("✅ " if pol["keep"] == n else "") + (f"{n}" if n else "все")), f"keep:bk:k:{n}") for n in KEEP_COUNTS],
            [((("✅ " if pol["days"] == d else "") + (f"{d} дн." if d else "без срока")), f"keep:bk:d:{d}") for d in KEEP_DAYS],
            [("⬅️ Назад", "bk")]]
    await show(c, f"🗂 <b>Бэкапы бота: сколько хранить на сервере</b>\n\nСейчас: {backup.policy_text(pol)}.\n"
                  "Самый свежий бэкап не удаляется никогда.\n\nСколько штук:\n\nНе старше:", kb(*rows))
