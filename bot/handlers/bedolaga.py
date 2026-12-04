"""🤖 Подключения к ботам Bedolaga: Web API (домен вебхуков + токен) и, по желанию, SSH к серверу бота."""
import json

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from .. import bedolaga_api as bd
from .. import crypto, db, ssh
from ..forms import Field, form, start_form
from ..ui import h, kb, say, show

router = Router(name="bedolaga")


@router.callback_query(F.data == "bd:list")
async def bd_list(c: CallbackQuery):
    items = await db.all_(db.Bedolaga)
    rows = [[(f"🤖 {b.name}", f"bd:v:{b.id}")] for b in items]
    rows += [[("➕ Подключить бота Bedolaga", "bd:add")], [("⬅️ Меню", "menu")]]
    await show(c, "🤖 <b>Боты Bedolaga</b>\n\nДля автопилота: у каждого объявления своя рекламная кампания в Bedolaga — "
                  "видно регистрации, оплаты и окупаемость.\n\n" + ("" if items else "Пока ничего не подключено."),
               kb(*rows))


async def _card(b: db.Bedolaga) -> str:
    s = await db.get(db.Server, b.server_id) if b.server_id else None
    ct = json.loads(await db.setting(f"ct:{s.id}") or "{}").get("bot") if s else None
    return (f"🤖 <b>{h(b.name)}</b>\n\n"
            f"Web API: <code>https://{h(b.hooks_domain or '—')}</code> · токен {'✅' if b.web_api_token_enc else '—'}\n"
            f"Токен бота: {'✅' if b.bot_token_enc else '—'} (нужен для ссылок t.me/бот?start=…)\n"
            f"SSH: {h(f'{s.username}@{s.host}:{s.port}') if s else '— (тарифы и статистика кампаний недоступны)'}"
            + (f"\nКонтейнер бота: <code>{h(ct or 'remnawave_bot')}</code>" if s else ""))


@router.callback_query(F.data.startswith("bd:v:"))
async def bd_view(c: CallbackQuery):
    b = await db.get(db.Bedolaga, c.data.split(":")[2])
    if not b:
        return await bd_list(c)
    await show(c, await _card(b), kb([("🔍 Проверить", f"bd:t:{b.id}"), ("✏️ Изменить", f"bd:e:{b.id}")],
                                     [("🗑 Удалить", f"bd:d:{b.id}", "danger")], [("⬅️ Боты Bedolaga", "bd:list")]))


@router.callback_query(F.data.startswith("bd:t:"))
async def bd_test(c: CallbackQuery):
    b = await db.get(db.Bedolaga, c.data.split(":")[2])
    await c.answer("Проверяю…")
    lines = []
    try:
        lines.append(f"✅ Web API: кампаний {len(await bd.campaigns(b))}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"❌ Web API: {h(str(e)[:200])}")
    if b.bot_token_enc:
        try:
            lines.append(f"✅ Бот: @{h(await bd.bot_username(b))}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"❌ Бот: {h(str(e)[:200])}")
    if b.server_id:
        try:
            o = await bd.offer(b)
            lines.append(f"✅ SSH: тарифов {len(o.get('tariffs') or [])}, режим {h(o.get('mode'))}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"❌ SSH / контейнер: {h(str(e)[:200])}")
    await show(c, await _card(b) + "\n\n" + "\n".join(lines), kb([("⬅️ Назад", f"bd:v:{b.id}")]))


FIELDS = [
    Field("name", "Название (для себя):"),
    Field("hooks_domain", "Домен вебхуков бота Bedolaga (WEBHOOK_URL без https://), например <code>bot.example.com</code>:",
          "domain"),
    Field("token", "Токен Web API (<code>WEB_API_DEFAULT_TOKEN</code> из .env бота):", secret=True),
    Field("bot_token", "Токен самого бота Bedolaga (от @BotFather) — нужен, чтобы знать его @username для ссылок. "
                       "«-» — пропустить:", secret=True, optional=True),
    Field("ssh", "SSH к серверу бота? Нужен для тарифов (тексты объявлений), статистики кампаний и обхода бага "
                 "Bedolaga с созданием кампаний.", "choice", choices=[("✅ Да", "1"), ("⏭ Без SSH", "0")]),
    Field("host", "IP сервера бота:", when=lambda v: v.get("ssh") == "1"),
    Field("port", "SSH-порт:", "int", optional=True, default=22, when=lambda v: v.get("ssh") == "1"),
    Field("user", "Пользователь SSH:", optional=True, default="root", when=lambda v: v.get("ssh") == "1"),
    Field("password", "Пароль SSH:", secret=True, when=lambda v: v.get("ssh") == "1"),
    Field("ct", "Имя контейнера бота (обычно <code>remnawave_bot</code>):", optional=True, default="remnawave_bot",
          when=lambda v: v.get("ssh") == "1"),
]


@router.callback_query(F.data == "bd:add")
async def bd_add(c: CallbackQuery, state: FSMContext):
    await start_form(c, state, "bd_add")


@router.callback_query(F.data.startswith("bd:e:"))
async def bd_edit(c: CallbackQuery, state: FSMContext):
    await start_form(c, state, "bd_add", ctx={"id": int(c.data.split(":")[2])})


@form("bd_add", "🤖 Bedolaga", FIELDS)
async def bd_done(event, values, ctx):
    b = await db.get(db.Bedolaga, ctx.get("id")) if ctx.get("id") else db.Bedolaga()
    b.name = values["name"].strip()[:100]
    b.hooks_domain = values["hooks_domain"].strip().removeprefix("https://").strip("/")
    b.web_api_token_enc = crypto.enc(values["token"].strip())
    bt = (values.get("bot_token") or "").strip()
    if bt and bt != "-":
        b.bot_token_enc = crypto.enc(bt)
    if values.get("ssh") == "1":
        s = (await db.get(db.Server, b.server_id) if b.server_id else None) or db.Server()
        s.name, s.host = b.name, values["host"].strip()
        s.port, s.username = int(values.get("port") or 22), (values.get("user") or "root").strip()
        s.auth, s.password_enc = "password", crypto.enc(values["password"])
        s.host_key = None
        s = await db.save(s)
        b.server_id = s.id
        await db.set_setting(f"ct:{s.id}", json.dumps({"bot": (values.get("ct") or "remnawave_bot").strip()}))
        ok, msg = await ssh.check(s)
        note = "✅ SSH подключился" if ok else f"⚠️ SSH: {h(msg[:200])}"
    else:
        b.server_id, note = None, "SSH не задан"
    b = await db.save(b)
    await say(event, await _card(b) + f"\n\n{note}",
              kb([("🔍 Проверить", f"bd:t:{b.id}"), ("⬅️ Боты Bedolaga", "bd:list")]))


@router.callback_query(F.data.startswith("bd:d:"))
async def bd_del(c: CallbackQuery):
    parts = c.data.split(":")
    b = await db.get(db.Bedolaga, parts[2])
    if len(parts) < 4:
        return await show(c, f"🗑 Удалить подключение «{h(b.name)}»? Кампании в самом Bedolaga не трогаю.",
                          kb([("🗑 Удалить", f"bd:d:{b.id}:y", "danger"), ("✖️ Нет", f"bd:v:{b.id}")]))
    await db.delete(b)
    await bd_list(c)
