"""📣 Telegram Ads: несколько профилей (у каждого свой API-токен), объявления, бюджеты, статистика,
связанные аккаунты, аудитории. API: https://ads.telegram.org/docs/api"""
import asyncio
import functools
import re
import time
from datetime import datetime, timezone

import httpx
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from .. import crypto, db
from ..forms import Field, form, start_form
from ..tgads import (BUTTONS, DEVICES, PLACEMENT, STATUS, Ads, AdsError, money)
from ..ui import Card, h, kb, say, show

router = Router(name="ads")
PAGE = 8
_CURSORS: dict[tuple, str | None] = {}  # (profile, page) → offset getAdsList
_PENDING: dict[int, dict] = {}  # chat → подготовленное действие (новое объявление и т.п.)
TME = re.compile(r"^(https?://)?(t\.me|telegram\.me)/", re.I)


def client(p: db.AdsProfile) -> Ads:
    return Ads(crypto.dec(p.token_enc), p.account_id)


async def prof(pid) -> db.AdsProfile:
    p = await db.get(db.AdsProfile, int(pid))
    if not p:
        raise AdsError("Профиль не найден")
    return p


HINTS = {
    "RETARGETING_DISABLED": "🎯 Аудитории (ретаргетинг по номерам телефонов) для этого аккаунта Ads выключены — "
                            "это ограничение самого Telegram Ads, бот его не снимет. Остальное работает как обычно.",
    "ACCOUNT_BUDGET_NOT_ENOUGH": "💸 На аккаунте Ads не хватает TON — пополни бюджет в кабинете.",
}


def guard(back=lambda c: "ads"):
    """Ошибки API → экран с текстом ошибки и «Назад», а не тишина."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrap(c: CallbackQuery, *a, **kw):
            try:
                return await fn(c, *a, **kw)
            except (AdsError, httpx.HTTPError) as e:
                msg = str(e) or type(e).__name__
                hint = next((v for key_, v in HINTS.items() if key_ in msg.upper()), "")
                await show(c, f"❌ <b>Telegram Ads</b>: <code>{h(msg)}</code>" + (f"\n\n{hint}" if hint else ""),
                           kb([("⬅️ Назад", back(c))]))
        return wrap
    return deco


def _back_profile(c: CallbackQuery) -> str:
    parts = c.data.split(":")
    return f"ads:p:{parts[2]}" if len(parts) > 2 and parts[2].isdigit() else "ads"


def _d(ts) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%d.%m.%Y %H:%M") if ts else "—"


def _ctr(views, clicks) -> str:
    return f"{clicks / views * 100:.2f}%" if views else "—"


# ------------------------------------------------------------------ профили
@router.callback_query(F.data == "ads")
async def ads_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    profiles = await db.all_(db.AdsProfile)

    async def bal(p):
        try:
            a = await asyncio.wait_for(client(p).me(), 10)
            return f"{money(a.get('remaining_budget'), a.get('currency'))} · {a.get('title', '')}"
        except Exception as e:  # noqa: BLE001
            m = re.search(r"FLOOD_WAIT_(\d+)", str(e))
            if m:
                return f"⏳ пауза Telegram ещё {int(m.group(1)) // 60 + 1} мин"
            return f"❌ {str(e)[:40]}"
    bals = await asyncio.gather(*(bal(p) for p in profiles))
    rows = [(p.name, b) for p, b in zip(profiles, bals)]
    card = Card("📣 Telegram Ads", rows or [("Профилей", "нет")],
                note=None if profiles else "Добавь профиль: API-токен берётся на ads.telegram.org → меню аккаунта → "
                                          "Ads API → Copy Token. Для каждого Telegram-аккаунта / организации — свой профиль.")
    btns = [[(f"👤 {p.name}", f"ads:p:{p.id}")] for p in profiles]
    from .. import tgads as _t
    await load_gap()
    btns.append([("➕ Добавить профиль", "ads:new", "success"), (f"⏱ Пауза API: {_t.MIN_GAP:g} с", "ads:gap")])
    btns.append([("⬅️ Меню", "menu")])
    await show(c, "", kb(*btns), card=card)


GAPS = [0.5, 1, 2, 3, 5]


async def load_gap() -> None:
    """Пауза между запросами к Telegram Ads (сек) — из настроек; общая для всех профилей."""
    from .. import tgads as _t
    try:
        _t.MIN_GAP = float(await db.setting("ads_gap") or _t.MIN_GAP)
    except ValueError:
        pass


@router.callback_query(F.data.startswith("ads:gap"))
async def ads_gap(c: CallbackQuery):
    from .. import tgads as _t
    if c.data.startswith("ads:gap:"):
        await db.set_setting("ads_gap", c.data.split(":")[2])
    await load_gap()
    await show(c, "⏱ <b>Пауза между запросами к Telegram Ads</b>\n\n"
                  "Если Telegram отвечает <code>FLOOD_WAIT</code> — запросов слишком много, увеличь паузу. "
                  "Больше пауза — бот медленнее (подбор цены у сотни разведок растягивается), но без банов.\n"
                  f"Сейчас: <b>{_t.MIN_GAP:g} с</b> (≈ {int(60 / _t.MIN_GAP)} запросов в минуту).",
               kb([((("✅ " if abs(_t.MIN_GAP - x) < 1e-9 else "") + f"{x:g} с"), f"ads:gap:{x}") for x in GAPS],
                  [("⬅️ Telegram Ads", "ads")]))


@router.callback_query(F.data == "ads:new")
async def ads_new(c: CallbackQuery, state: FSMContext):
    await start_form(c, state, "ads_profile")


@form("ads_profile", "➕ Профиль Telegram Ads", [
    Field("name", "Название профиля (например, имя аккаунта или проекта):"),
    Field("token", "API-токен: ads.telegram.org → меню аккаунта → <b>Ads API</b> → <b>Copy Token</b>.\n"
                   "Сообщение с токеном удалю.", secret=True),
])
async def ads_profile_done(event, values, ctx):
    token = values["token"].strip()
    try:
        acc = await Ads(token).main_account()
    except (AdsError, httpx.HTTPError) as e:
        return await say(event, f"❌ Токен не подошёл: <code>{h(e)}</code>", kb([("🔁 Ещё раз", "ads:new"), ("⬅️ Назад", "ads")]))
    p = await db.save(db.AdsProfile(name=values["name"][:100], token_enc=crypto.enc(token)))
    await say(event, f"✅ Профиль <b>{h(p.name)}</b>: аккаунт «{h(acc.get('title'))}», "
                     f"баланс {money(acc.get('remaining_budget'), acc.get('currency'))}.",
              kb([("👤 Открыть", f"ads:p:{p.id}")], [("⬅️ Профили", "ads")]))


@router.callback_query(F.data.startswith("ads:p:"))
async def ads_profile(c: CallbackQuery):
    p = await prof(c.data.split(":")[2])
    i = p.id
    try:
        a = await asyncio.wait_for(client(p).me(), 15)
    except Exception as e:  # noqa: BLE001 — токен перевыпущен/сбой Telegram: профиль всё равно открываем
        m = re.search(r"FLOOD_WAIT_(\d+)", str(e))
        if m:  # токен в порядке — Telegram временно ограничил частоту запросов
            sec = int(m.group(1))
            return await show(c, f"👤 <b>{h(p.name)}</b>\n\n⏳ Telegram Ads попросил подождать "
                                 f"<b>{sec // 60} мин {sec % 60} сек</b> — слишком много запросов к API.\n\n"
                                 "Токен в порядке, менять его не нужно. Пока ждём, бот к Ads не обращается "
                                 "(иначе Telegram продлевает ожидание); всё отложенное автопилот доделает сам.",
                              kb([("🔄 Ещё раз", f"ads:p:{i}"), ("⬅️ Профили", "ads")]))
        return await show(c, f"👤 <b>{h(p.name)}</b>\n\n❌ Telegram Ads не отвечает на этот токен:\n<code>{h(str(e)[:300])}</code>\n\n"
                             "Если токен перевыпущен — замени его. Если профиль больше не нужен — удали.",
                          kb([("🔑 Заменить токен", f"ads:tok:{i}"), ("🗑 Удалить профиль", f"ads:pdel:{i}", "danger")],
                             [("🔄 Ещё раз", f"ads:p:{i}"), ("⬅️ Профили", "ads")]))
    cur = a.get("currency")
    card = Card(f"👤 {p.name}", [
        ("Аккаунт", a.get("title")),
        ("ID", a.get("account_id"), "code"),
        ("Валюта", cur),
        ("—",),
        ("💰 Свободно", money(a.get("remaining_budget"), cur)),
        ("📢 На объявлениях", money(a.get("ads_budget"), cur)),
        ("💸 Потрачено всего", money(a.get("spent_budget"), cur)),
    ])
    await show(c, "", kb(
        [("📋 Объявления", f"ads:l:{i}:0"), ("➕ Новое объявление", f"ads:c:{i}", "success")],
        [("📊 Статистика", f"ads:st:{i}:7"), ("💸 Транзакции", f"ads:tx:{i}")],
        [("💱 Курс TON", f"ap:fx:{i}:-")],
        [("🤖 Автопилот", f"ads:pr:{i}", "primary")],
        [("🔑 Заменить токен", f"ads:tok:{i}"), ("🗑 Удалить профиль", f"ads:pdel:{i}", "danger")],
        [("⬅️ Профили", "ads")]), card=card)


@router.callback_query(F.data.startswith("ads:set:"))
async def ads_settings(c: CallbackQuery):
    p = await prof(c.data.split(":")[2])
    await show(c, f"⚙️ <b>Профиль {h(p.name)}</b>\nДобавлен: {p.created_at:%d.%m.%Y}",
               kb([("✏️ Переименовать", f"ads:ren:{p.id}"), ("🔑 Новый токен", f"ads:tok:{p.id}")],
                  [("🗑 Удалить профиль", f"ads:pdel:{p.id}", "danger")],
                  [("⬅️ Назад", f"ads:p:{p.id}")]))


@router.callback_query(F.data.startswith(("ads:ren:", "ads:tok:")))
async def ads_ren(c: CallbackQuery, state: FSMContext):
    act, pid = c.data.split(":")[1], int(c.data.split(":")[2])
    await start_form(c, state, "ads_ren" if act == "ren" else "ads_tok", ctx={"id": pid})


@form("ads_ren", "✏️ Название профиля", [Field("name", "Новое название:")])
async def ads_ren_done(event, values, ctx):
    p = await prof(ctx["id"])
    p.name = values["name"][:100]
    await db.save(p)
    await say(event, "✅ Переименовал.", kb([("👤 К профилю", f"ads:p:{p.id}")]))


@form("ads_tok", "🔑 Новый API-токен", [Field("token", "Пришли новый токен (сообщение удалю):", secret=True)])
async def ads_tok_done(event, values, ctx):
    p = await prof(ctx["id"])
    token = values["token"].strip()
    try:
        await Ads(token).main_account()
    except (AdsError, httpx.HTTPError) as e:
        return await say(event, f"❌ Токен не подошёл: <code>{h(e)}</code>", kb([("🔁 Ещё раз", f"ads:tok:{p.id}")], [("⬅️ К профилю", f"ads:p:{p.id}")]))
    p.token_enc, p.account_id = crypto.enc(token), None
    await db.save(p)
    await say(event, "✅ Токен обновлён.", kb([("👤 К профилю", f"ads:p:{p.id}")]))


@router.callback_query(F.data.startswith("ads:pdel:"))
async def ads_pdel(c: CallbackQuery):
    p = await prof(c.data.split(":")[2])
    await show(c, f"🗑 Удалить профиль <b>{h(p.name)}</b> из бота?\nВ самом Telegram Ads ничего не удалится.",
               kb([("🗑 Удалить", f"ads:pdel!:{p.id}", "danger"), ("✖️ Нет", f"ads:p:{p.id}")]))


@router.callback_query(F.data.startswith("ads:pdel!:"))
async def ads_pdel_go(c: CallbackQuery, state: FSMContext):
    await db.delete(await prof(c.data.split(":")[2]))
    await c.answer("Удалено")
    await ads_home(c, state)


# ------------------------------------------------------------------ объявления
def _ad_line(ad: dict) -> str:
    st = STATUS.get(ad.get("status"), ad.get("status", "?")).split(" ")[0]
    return f"{st} {ad.get('title', '')[:26]} · {money(ad.get('remaining_budget'), ad.get('currency'))}"


@router.callback_query(F.data.startswith("ads:l:"))
@guard(_back_profile)
async def ads_list(c: CallbackQuery):
    _, _, pid, page = c.data.split(":")
    p, page = await prof(pid), int(page)
    if page and (p.id, page) not in _CURSORS:
        page = 0
    res = await client(p).ads(offset=_CURSORS.get((p.id, page)), limit=PAGE)
    ads = res.get("ads") or []
    if res.get("next_offset"):
        _CURSORS[(p.id, page + 1)] = res["next_offset"]
    rows = [[(_ad_line(a), f"ads:a:{p.id}:{a['ad_id']}")] for a in ads]
    nav = []
    if page:
        nav.append(("◀️", f"ads:l:{p.id}:{page - 1}"))
    if res.get("next_offset") and ads:
        nav.append(("▶️", f"ads:l:{p.id}:{page + 1}"))
    rows.append(nav)
    rows.append([("➕ Новое объявление", f"ads:c:{p.id}", "success")])
    rows.append([("⬅️ К профилю", f"ads:p:{p.id}")])
    total = res.get("total_count", len(ads))
    await show(c, f"📋 <b>Объявления · {h(p.name)}</b>\nВсего: {total} · страница {page + 1}\n\n"
                  "🟢 активно · ⏸ пауза · 🔎 модерация · ⛔️ отклонено · 📨 ждёт отправки на модерацию"
               + ("" if ads else "\n\nОбъявлений пока нет."), kb(*rows))


def _target_text(t: dict | None) -> str:
    if not t:
        return "—"
    tp = t.get("type")
    if tp == "channels":
        if t.get("channels"):
            return "каналы: " + ", ".join("@" + x["username"] if x.get("username") else (x.get("title") or str(x.get("channel_id")))
                                          for x in t["channels"][:10]) + (" …" if len(t["channels"]) > 10 else "")
        parts = []
        if t.get("languages"):
            parts.append("языки " + ", ".join(x["language_code"] for x in t["languages"]))
        if t.get("topics"):
            parts.append("темы " + ", ".join(x["name"] for x in t["topics"][:6]))
        return "каналы: " + ("; ".join(parts) or "все")
    if tp == "users":
        parts = ["страны " + ", ".join(x["country_code"] for x in t.get("countries") or [])]
        if t.get("languages"):
            parts.append("языки " + ", ".join(x["language_code"] for x in t["languages"]))
        if t.get("topics"):
            parts.append("интересы " + ", ".join(x["name"] for x in t["topics"][:6]))
        if t.get("channels"):
            parts.append(f"аудитории {len(t['channels'])} каналов")
        if t.get("audiences"):
            parts.append("ретаргет " + ", ".join(x["title"] for x in t["audiences"]))
        if t.get("device"):
            parts.append(DEVICES.get(t["device"], t["device"]))
        return "пользователи: " + "; ".join(parts)
    if tp == "bots":
        return "боты: " + ", ".join("@" + x["username"] if x.get("username") else str(x.get("bot_id")) for x in t.get("bots") or [])
    if tp == "search":
        return "поиск: " + ", ".join(t.get("search_queries") or [])
    return str(tp)


@router.callback_query(F.data.startswith("ads:a:"))
@guard(_back_profile)
async def ads_ad(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    await _ad_screen(c, await prof(pid), int(aid))


async def _ad_screen(event, p: db.AdsProfile, aid: int, note: str | None = None):
    a = await client(p).ad(aid)
    cur = a.get("currency")
    views, clicks = a.get("views") or 0, a.get("clicks") or 0
    daily = (f"{money(a.get('daily_spent_budget'), cur)} из {money(a.get('daily_budget_limit'), cur)}"
             if a.get("daily_budget_limit") else "без лимита")
    rows = [
        ("Статус", STATUS.get(a.get("status"), a.get("status"))),
        ("Где", PLACEMENT.get(a.get("placement"), a.get("placement"))),
        ("Таргет", _target_text(a.get("target"))),
        ("Ссылка", a.get("promote_url")),
        ("—",),
        ("CPM", money(a.get("cpm"), cur) + await _auto_badge(p.id, aid)),
        ("💰 Остаток бюджета", money(a.get("remaining_budget"), cur)),
        ("💸 Потрачено", money(a.get("spent_budget"), cur)),
        ("📅 За день", daily),
        ("—",),
        ("👁 Показы", f"{views:,}".replace(",", " ")),
        ("👆 Клики", f"{clicks:,} · CTR {_ctr(views, clicks)}".replace(",", " ")),
        ("🎯 Действия", str(a.get("actions") or 0) + (f" ({a['action_type']})" if a.get("action_type") else "")),
        ("Частота", f"{a.get('impression_frequency') or 1} в день"),
        ("Создано", _d(a.get("created_date"))),
    ]
    if a.get("activate_date"):
        rows.append(("Старт", _d(a["activate_date"])))
    if a.get("deactivate_date"):
        rows.append(("Стоп", _d(a["deactivate_date"])))
    if a.get("photo") or a.get("video"):
        rows.append(("Медиа", "🖼 фото" if a.get("photo") else "🎬 видео"))
    if a.get("decline_reason"):
        rows.append(("⛔️ Отказ", a["decline_reason"].get("text")))
    text_note = f"Текст: {a.get('text') or '—'}"
    card = Card(f"📢 {a.get('title', '')}", rows, note=(note + "\n" if note else "") + text_note)
    i = p.id
    btns = ([[("▶️ Запустить", f"ads:pz:{i}:{aid}:0", "success")]] if a.get("is_paused")
            else [[("⏸ Пауза", f"ads:pz:{i}:{aid}:1")]])
    if a.get("status") == "ready_for_review":
        btns.append([("📨 Отправить на модерацию", f"ads:sb:{i}:{aid}", "primary")])
    btns += [[("💰 Пополнить", f"ads:bu:{i}:{aid}:u", "success"), ("➖ Снять", f"ads:bu:{i}:{aid}:d")],
             [("✏️ Изменить", f"ads:e:{i}:{aid}"), ("📊 Статистика", f"ads:as:{i}:{aid}:7")],
             [("🤖 Автоматизация CPM", f"ads:ax:{i}:{aid}", "primary")],
             [("📄 Копировать", f"ads:cp:{i}:{aid}"), ("🧾 Списания", f"ads:at:{i}:{aid}")],
             [("🔄 Обновить", f"ads:a:{i}:{aid}"), ("🗑 Удалить", f"ads:del:{i}:{aid}", "danger")],
             [("⬅️ К объявлениям", f"ads:l:{i}:0")]]
    await show(event, "", kb(*btns), card=card)


@router.callback_query(F.data.startswith("ads:pz:"))
@guard(_back_profile)
async def ads_pause(c: CallbackQuery):
    _, _, pid, aid, pause = c.data.split(":")
    p = await prof(pid)
    await client(p).edit_ad(int(aid), is_paused=pause == "1")
    await c.answer("⏸ На паузе" if pause == "1" else "▶️ Запущено")
    await _ad_screen(c, p, int(aid))


@router.callback_query(F.data.startswith("ads:sb:"))
@guard(_back_profile)
async def ads_submit(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    p = await prof(pid)
    await client(p).submit(int(aid))
    await _ad_screen(c, p, int(aid), note="📨 Отправлено на модерацию.")


@router.callback_query(F.data.startswith("ads:del:"))
async def ads_del(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    await show(c, f"🗑 Удалить объявление #{aid}?\nTelegram разрешает удаление, только если объявление неактивно "
                  "не меньше 10 минут. Остаток бюджета сначала лучше снять.",
               kb([("🗑 Удалить", f"ads:del!:{pid}:{aid}", "danger"), ("✖️ Нет", f"ads:a:{pid}:{aid}")]))


@router.callback_query(F.data.startswith("ads:del!:"))
@guard(_back_profile)
async def ads_del_go(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    await client(await prof(pid)).delete_ad(int(aid))
    from .. import adspilot
    await adspilot.on_manual_delete(int(pid), int(aid))
    await show(c, f"✅ Объявление #{aid} удалено (и его кампания в Bedolaga, если была; статистика осталась в автопилоте).",
               kb([("⬅️ К объявлениям", f"ads:l:{pid}:0")]))


# ---- бюджет объявления
@router.callback_query(F.data.startswith("ads:bu:"))
async def ads_budget(c: CallbackQuery, state: FSMContext):
    _, _, pid, aid, d = c.data.split(":")
    await start_form(c, state, "ads_budget", ctx={"pid": int(pid), "aid": int(aid), "up": d == "u"})


@form("ads_budget", "💰 Бюджет объявления", [
    Field("amount", "Сумма в валюте аккаунта (например <code>10</code> или <code>2.5</code>):", "num")])
async def ads_budget_done(event, values, ctx):
    p = await prof(ctx["pid"])
    a = await client(p).me()
    amt, up = values["amount"], ctx["up"]
    _PENDING[event.from_user.id] = {"op": "adbudget", "pid": p.id, "aid": ctx["aid"], "amount": amt, "up": up}
    await say(event, (f"💰 Перевести {money(amt, a.get('currency'))} с баланса аккаунта на объявление #{ctx['aid']}?\n"
                      f"Свободно на аккаунте: {money(a.get('remaining_budget'), a.get('currency'))}" if up else
                      f"➖ Вернуть {money(amt, a.get('currency'))} с объявления #{ctx['aid']} на баланс аккаунта?\n"
                      "Снять можно, только если объявление неактивно не меньше 10 минут."),
              kb([("✅ Подтвердить", "ads:ok", "success"), ("✖️ Отмена", f"ads:a:{p.id}:{ctx['aid']}")]))


# ---- общее подтверждение
@router.callback_query(F.data == "ads:ok")
async def ads_ok(c: CallbackQuery):
    job = _PENDING.pop(c.from_user.id, None)
    if not job:
        return await c.answer("Устарело — начни заново", show_alert=True)
    p = await prof(job["pid"])
    cl = client(p)
    back = f"ads:p:{p.id}"
    try:
        if job["op"] == "adbudget":
            back = f"ads:a:{p.id}:{job['aid']}"
            await cl.ad_budget(job["aid"], job["amount"], job["up"])
            await c.answer("Готово")
            return await _ad_screen(c, p, job["aid"], note="✅ Бюджет изменён.")
        if job["op"] == "accbudget":
            back = f"ads:ac:{p.id}"
            r = await Ads(cl.token).move_budget(job["account_id"], job["amount"], job["up"])
            st = {"completed": "✅ выполнено", "in_progress": "⏳ в процессе", "failed": "❌ не прошло"}.get(r.get("status"), r.get("status"))
            return await show(c, f"Перевод: {st}" + (f"\n<code>{h(r.get('error'))}</code>" if r.get("error") else ""),
                              kb([("⬅️ К аккаунтам", back)]))
        if job["op"] == "create":
            back = f"ads:c:{p.id}"
            await show(c, "⏳ Создаю объявление…", None)
            params = dict(job["params"])
            media = job.get("media")
            if media:
                data = await c.bot.download(media["file_id"])
                if media["type"] == "photo":
                    up = await cl.upload("uploadAdPhoto", data.read(), media.get("name", "photo.jpg"), media.get("mime", "image/jpeg"))
                    params["photo_id"] = up["photo_id"]
                else:
                    up = await cl.upload("uploadAdVideo", data.read(), media.get("name", "video.mp4"), media.get("mime", "video/mp4"))
                    params["video_id"] = up["video_id"]
            ad = await cl.create_ad(**params)
            return await _ad_screen(c, p, ad["ad_id"],
                                    note="✅ Объявление создано. Модерация начнётся автоматически, если на нём есть бюджет.")
    except (AdsError, httpx.HTTPError) as e:
        return await show(c, f"❌ <code>{h(e)}</code>", kb([("⬅️ Назад", back)]))


# ---- изменение полей
EDITS = {
    "text": ("Текст", Field("v", "Новый текст объявления (до 160 символов):", "raw"), "text"),
    "url": ("Ссылка", Field("v", "Новая ссылка (канал, пост, бот или сайт):"), "promote_url"),
    "cpm": ("CPM", Field("v", "Новая цена за 1000 показов:", "num"), "cpm"),
    "title": ("Название", Field("v", "Новое название (видно только в кабинете):"), "title"),
    "daily": ("Дневной лимит", Field("v", "Лимит трат в день (0 — без лимита):", "num"), "daily_budget_limit"),
    "freq": ("Частота", Field("v", "Показов одному человеку в день, 1–4:", "choice",
                             choices=[("1", 1), ("2", 2), ("3", 3), ("4", 4)]), "impression_frequency"),
    "btn": ("Кнопка сайта", Field("v", "Кнопка под объявлением (только для внешних сайтов):", "choice",
                                  choices=[(b, b) for b in BUTTONS]), "button"),
    "media": ("Картинка/видео", Field("v", "Пришли фото 16:9 (JPEG/PNG до 5 МБ, ширина от 640) или видео MP4 16:9 "
                                           "3–60 сек до 20 МБ. Лучше файлом. Поддерживается для таргета на каналы/пользователей.",
                                      "media"), None),
    "stop": ("Дата остановки", Field("v", "Когда остановить: <code>ДД.ММ.ГГГГ ЧЧ:ММ</code> (UTC):"), "deactivate_date"),
}
for _k, (_label, _field, _api) in EDITS.items():
    def _mk(k=_k, label=_label, field=_field, api=_api):
        @form(f"ads_e_{k}", f"✏️ {label}", [field])
        async def _done(event, values, ctx):
            p = await prof(ctx["pid"])
            cl = client(p)
            v = values["v"]
            try:
                if k == "text" and len(v) > 160:
                    raise AdsError(f"текст {len(v)} символов, максимум 160")
                if k == "stop":
                    try:
                        v = int(datetime.strptime(v.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=timezone.utc).timestamp())
                    except ValueError:
                        raise AdsError("формат даты: ДД.ММ.ГГГГ ЧЧ:ММ") from None
                if k == "media":
                    data = await event.bot.download(v["file_id"])
                    if v["type"] == "photo":
                        up = await cl.upload("uploadAdPhoto", data.read(), v.get("name", "photo.jpg"), v.get("mime", "image/jpeg"))
                        await cl.edit_ad(ctx["aid"], photo_id=up["photo_id"])
                    else:
                        up = await cl.upload("uploadAdVideo", data.read(), v.get("name", "video.mp4"), v.get("mime", "video/mp4"))
                        await cl.edit_ad(ctx["aid"], video_id=up["video_id"])
                else:
                    await cl.edit_ad(ctx["aid"], **{api: v})
            except (AdsError, httpx.HTTPError) as e:
                return await say(event, f"❌ <code>{h(e)}</code>", kb([("⬅️ К объявлению", f"ads:a:{p.id}:{ctx['aid']}")]))
            await say(event, f"✅ {label}: изменено. Если объявление было активно, оно снова уйдёт на модерацию.",
                      kb([("📢 К объявлению", f"ads:a:{p.id}:{ctx['aid']}")]))
        return _done
    _mk()


@router.callback_query(F.data.startswith("ads:e:"))
async def ads_edit(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    labels = [(f"✏️ {lbl}", f"ads:ef:{pid}:{aid}:{k}") for k, (lbl, _, _) in EDITS.items()]
    rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
    rows.append([("⬅️ К объявлению", f"ads:a:{pid}:{aid}")])
    await show(c, f"✏️ <b>Изменить объявление #{aid}</b>\nЧто меняем?", kb(*rows))


@router.callback_query(F.data.startswith("ads:ef:"))
async def ads_edit_field(c: CallbackQuery, state: FSMContext):
    _, _, pid, aid, k = c.data.split(":")
    await start_form(c, state, f"ads_e_{k}", ctx={"pid": int(pid), "aid": int(aid)})


# ---- статистика объявления
def _stat_rows(items: list, cur: str | None, fmt: str = "%d.%m") -> tuple[list, dict]:
    tot = {"views": 0, "clicks": 0, "actions": 0, "spent": 0.0}
    rows = []
    for s in items:
        v, cl, sp = s.get("views") or 0, s.get("clicks") or 0, s.get("spent_budget") or 0
        tot["views"] += v
        tot["clicks"] += cl
        tot["actions"] += s.get("actions") or 0
        tot["spent"] += sp
        if v or cl or sp:
            rows.append((datetime.fromtimestamp(s["from_time"], timezone.utc).strftime(fmt),
                         f"👁 {v} · 👆 {cl} · {money(sp, cur)}"))
    return rows, tot


def _totals(tot: dict, cur) -> list:
    return [("—",), ("Итого показов", str(tot["views"])), ("Итого кликов", f"{tot['clicks']} · CTR {_ctr(tot['views'], tot['clicks'])}"),
            ("Действий", str(tot["actions"])), ("Потрачено", money(tot["spent"], cur)),
            ("Цена клика", money(tot["spent"] / tot["clicks"], cur) if tot["clicks"] else "—")]


@router.callback_query(F.data.startswith("ads:as:"))
@guard(_back_profile)
async def ads_ad_stats(c: CallbackQuery):
    _, _, pid, aid, days = c.data.split(":")
    p, days = await prof(pid), int(days)
    now = int(time.time())
    if days == 1:
        items = await client(p).ad_stats(int(aid), now - 86400, now + 300, 300)
        items = [s for s in items if s.get("views") or s.get("clicks")]
        fmt = "%H:%M"
    else:
        items = await client(p).ad_stats(int(aid), now - days * 86400, now + 86400, 86400)
        fmt = "%d.%m"
    cur = (items[0].get("currency") if items else None)
    rows, tot = _stat_rows(items[-40:], cur, fmt)
    card = Card(f"📊 Объявление #{aid} · {'сутки (5 мин)' if days == 1 else f'{days} дн.'}",
                (rows or [("Данных", "нет")]) + _totals(tot, cur))
    await show(c, "", kb([("24 ч", f"ads:as:{pid}:{aid}:1"), ("7 дн.", f"ads:as:{pid}:{aid}:7"),
                          ("30 дн.", f"ads:as:{pid}:{aid}:30")],
                         [("⬅️ К объявлению", f"ads:a:{pid}:{aid}")]), card=card)


@router.callback_query(F.data.startswith("ads:at:"))
@guard(_back_profile)
async def ads_ad_tx(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    res = await client(await prof(pid)).ad_transactions(int(aid), 25)
    rows = []
    for t in res.get("transactions") or []:
        peer = t.get("peer") or {}
        what = f"показы {peer.get('views')}" if peer.get("type") == "views" else "аккаунт"
        rows.append((_d(t.get("date")), f"{money(t.get('amount'), t.get('currency'))} · {what}"))
    await show(c, "", kb([("⬅️ К объявлению", f"ads:a:{pid}:{aid}")]),
               card=Card(f"🧾 Движения бюджета #{aid}", rows or [("Операций", "нет")]))


# ------------------------------------------------------------------ новое объявление
KINDS = [("📢 Каналы — конкретные @каналы", "channels"), ("🌐 Каналы — по языку", "chan_lang"),
         ("👤 Пользователи — по странам", "users"), ("🤖 Боты — конкретные @боты", "bots"),
         ("🔍 Поиск — по запросам", "search")]


def _is_media_ok(v):
    return v.get("kind") in ("channels", "chan_lang", "users")


@router.callback_query(F.data.startswith("ads:c:"))
async def ads_create(c: CallbackQuery, state: FSMContext):
    pid = int(c.data.split(":")[2])
    await start_form(c, state, "ads_new", ctx={"pid": pid})


@form("ads_new", "➕ Новое объявление", [
    Field("title", "Название (видно только тебе в кабинете):"),
    Field("kind", "Где показывать?", "choice", choices=KINDS),
    Field("channels", "Каналы через пробел или запятую: <code>@channel1 @channel2</code> (до 100):",
          when=lambda v: v.get("kind") == "channels"),
    Field("langs", "Языки каналов через запятую (IETF), например <code>ru</code> или <code>ru, uk</code> (до 8):",
          when=lambda v: v.get("kind") == "chan_lang"),
    Field("countries", "Страны (ISO-коды) через запятую, например <code>RU, KZ, BY</code> (до 8):",
          when=lambda v: v.get("kind") == "users"),
    Field("ulangs", "Языки пользователей через запятую (например <code>ru</code>) — или пропусти:",
          optional=True, default="", when=lambda v: v.get("kind") == "users"),
    Field("device", "Устройства:", "choice", choices=[("Все", ""), ("iOS", "ios"), ("Android", "android"),
                                                     ("Мобильные", "mobile"), ("Десктоп", "desktop")],
          when=lambda v: v.get("kind") == "users"),
    Field("bots", "Боты через пробел: <code>@bot1 @bot2</code> (до 100):", when=lambda v: v.get("kind") == "bots"),
    Field("queries", "Поисковые запросы через запятую (до 10):", when=lambda v: v.get("kind") == "search"),
    Field("text", "Текст объявления — до 160 символов (это увидят люди):", "raw",
          when=lambda v: v.get("kind") != "search"),
    Field("url", "Ссылка, которую открывает кнопка: канал, пост, бот (<code>https://t.me/…</code>) или сайт:"),
    Field("site", "Название сайта (1–40 символов) — нужно для внешних ссылок:",
          when=lambda v: v.get("url") and not TME.match(v["url"])),
    Field("cpm", "CPM — цена за 1000 показов в валюте аккаунта (например <code>0.5</code>):", "num"),
    Field("budget", "Сколько сразу положить на объявление с баланса (0 — не класть):", "num",
          optional=True, default=0),
    Field("daily", "Лимит трат в день (0 — без лимита):", "num", optional=True, default=0),
    Field("media", "Картинка или видео 16:9 (фото до 5 МБ, видео MP4 3–60 с до 20 МБ) — пришли файлом или пропусти. "
                   "С медиа нужен CPM выше.", "media", optional=True, default=None, when=_is_media_ok),
    Field("start", "Запуск после модерации:", "choice", choices=[("▶️ Сразу", "run"), ("⏸ На паузе", "pause")]),
])
async def ads_new_done(event, values, ctx):
    p = await prof(ctx["pid"])
    kind = values["kind"]
    split = lambda s: [x for x in re.split(r"[,\s]+", s or "") if x]  # noqa: E731
    at = lambda xs: ["@" + x.lstrip("@") if not x.lstrip("-").isdigit() else int(x) for x in xs]  # noqa: E731
    if kind == "channels":
        target, placement = {"type": "channels", "channel_ids": at(split(values["channels"]))}, "channel_post"
    elif kind == "chan_lang":
        target, placement = {"type": "channels", "language_codes": [x.lower() for x in split(values["langs"])]}, "channel_post"
    elif kind == "users":
        target = {"type": "users", "country_codes": [x.upper() for x in split(values["countries"])]}
        if split(values.get("ulangs")):
            target["language_codes"] = [x.lower() for x in split(values["ulangs"])]
        if values.get("device"):
            target["device"] = values["device"]
        placement = "channel_post"
    elif kind == "bots":
        target, placement = {"type": "bots", "bot_ids": at(split(values["bots"]))}, "bot_banner"
    else:
        target, placement = {"type": "search", "search_queries": [x.strip() for x in values["queries"].split(",") if x.strip()]}, "search_result"
    text = (values.get("text") or "").strip()
    if kind != "search" and not 1 <= len(text) <= 160:
        return await say(event, f"❌ Текст: {len(text)} символов, нужно 1–160.", kb([("🔁 Заново", f"ads:c:{p.id}")]))
    url = values["url"].strip()
    if TME.match(url) and not url.lower().startswith("http"):
        url = "https://" + url
    params = {"title": values["title"][:128], "promote_url": url, "cpm": values["cpm"], "placement": placement,
              "target": target, "text": text or None, "website_name": values.get("site") or None,
              "initial_budget": values.get("budget") or None, "daily_budget_limit": values.get("daily") or None,
              "is_paused": True if values.get("start") == "pause" else None}
    _PENDING[event.from_user.id] = {"op": "create", "pid": p.id, "params": params, "media": values.get("media")}
    try:
        acc = await client(p).me()
        cur = acc.get("currency")
    except (AdsError, httpx.HTTPError):
        acc, cur = {}, None
    card = Card(f"➕ {params['title']}", [
        ("Где", PLACEMENT.get(placement)),
        ("Таргет", _target_text({**target, "channels": [{"username": str(x).lstrip("@")} for x in target.get("channel_ids", [])],
                                 "bots": [{"username": str(x).lstrip("@")} for x in target.get("bot_ids", [])],
                                 "countries": [{"country_code": x} for x in target.get("country_codes", [])],
                                 "languages": [{"language_code": x} for x in target.get("language_codes", [])]})),
        ("Ссылка", url),
        ("CPM", money(params["cpm"], cur)),
        ("Бюджет сразу", money(params["initial_budget"] or 0, cur)),
        ("Лимит в день", money(params["daily_budget_limit"], cur) if params["daily_budget_limit"] else "нет"),
        ("Медиа", {"photo": "🖼 фото", "video": "🎬 видео"}.get((values.get("media") or {}).get("type"), "нет")),
        ("Запуск", "⏸ на паузе" if params["is_paused"] else "▶️ сразу после модерации"),
        ("Свободно на аккаунте", money(acc.get("remaining_budget"), cur)),
    ], note=f"Текст: {text}" if text else None)
    await show(event, "", kb([("✅ Создать", "ads:ok", "success")], [("✖️ Отмена", f"ads:p:{p.id}")]), card=card)


# ---- копия объявления (в этот же или другой профиль)
def input_target(t: dict | None, same_account: bool) -> dict | None:
    """AdTarget (из ответа) → InputAdTarget. Каналы/боты — по @username, аудитории только в своём аккаунте."""
    if not t:
        return None
    tp = t.get("type")

    def refs(items, key):
        return ["@" + x["username"] if x.get("username") else x[key] for x in items or []]
    out = {"type": tp}
    if tp in ("channels", "users"):
        if t.get("languages"):
            out["language_codes"] = [x["language_code"] for x in t["languages"]]
        if t.get("topics"):
            out["topic_ids"] = [x["topic_id"] for x in t["topics"]]
        if t.get("exclude_topics"):
            out["exclude_topic_ids"] = [x["topic_id"] for x in t["exclude_topics"]]
        if t.get("channels"):
            out["channel_ids"] = refs(t["channels"], "channel_id")
        if t.get("exclude_channels"):
            out["exclude_channel_ids"] = refs(t["exclude_channels"], "channel_id")
    if tp == "users":
        out["country_codes"] = [x["country_code"] for x in t.get("countries") or []]
        if t.get("locations"):
            out["location_ids"] = [x["location_id"] for x in t["locations"]]
        for k in ("intersect_topics", "device", "exclude_political_channels", "political_channels_only"):
            if t.get(k):
                out[k] = t[k]
        if same_account and t.get("audiences"):
            out["audience_ids"] = [x["audience_id"] for x in t["audiences"]]
        if same_account and t.get("exclude_audiences"):
            out["exclude_audience_ids"] = [x["audience_id"] for x in t["exclude_audiences"]]
    if tp == "bots":
        out["bot_ids"] = refs(t.get("bots"), "bot_id")
    if tp == "search":
        out["search_queries"] = t.get("search_queries") or []
    return out


@router.callback_query(F.data.startswith("ads:cp:"))
async def ads_copy(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    profiles = await db.all_(db.AdsProfile)
    rows = [[(("✅ " if p.id == int(pid) else "👤 ") + p.name, f"ads:cp!:{pid}:{aid}:{p.id}")] for p in profiles]
    rows.append([("⬅️ К объявлению", f"ads:a:{pid}:{aid}")])
    await show(c, f"📄 <b>Копия объявления #{aid}</b>\nВ какой профиль? (✅ — этот же)\n"
                  "Копия создаётся <b>на паузе и без бюджета</b>; картинку/видео загрузи заново (они привязаны к аккаунту).",
               kb(*rows))


@router.callback_query(F.data.startswith("ads:cp!:"))
@guard(_back_profile)
async def ads_copy_go(c: CallbackQuery):
    _, _, pid, aid, to = c.data.split(":")
    src, dst = await prof(pid), await prof(to)
    a = await client(src).ad(int(aid))
    same = src.id == dst.id or (crypto.dec(src.token_enc) == crypto.dec(dst.token_enc) and src.account_id == dst.account_id)
    params = {k: a.get(k) for k in ("text", "promote_url", "cpm", "placement", "impression_frequency", "website_name",
                                    "button", "show_userpic") if a.get(k) is not None}
    params["title"] = (a.get("title", "") + " (копия)")[:128]
    params["target"] = input_target(a.get("target"), same)
    params["is_paused"] = True
    if a.get("daily_budget_limit"):
        params["daily_budget_limit"] = a["daily_budget_limit"]
    if same and a.get("website_photo"):
        params["website_photo_id"] = a["website_photo"].get("photo_id")
    ad = await client(dst).create_ad(**params)
    await _ad_screen(c, dst, ad["ad_id"], note=f"✅ Копия #{aid} создана в профиле «{dst.name}» (на паузе, без бюджета).")


# ------------------------------------------------------------------ статистика и отчёты аккаунта
@router.callback_query(F.data.startswith("ads:st:"))
@guard(_back_profile)
async def ads_stats(c: CallbackQuery):
    _, _, pid, days = c.data.split(":")
    p, days = await prof(pid), int(days)
    now = int(time.time())
    items = await client(p).account_stats(now - days * 86400, now + 86400)
    cur = items[0].get("currency") if items else None
    rows, tot = _stat_rows(items, cur)
    n = datetime.now(timezone.utc)
    await show(c, "", kb([("7 дн.", f"ads:st:{pid}:7"), ("30 дн.", f"ads:st:{pid}:30"), ("90 дн.", f"ads:st:{pid}:90")],
                         [("🗓 Отчёт за месяц", f"ads:rp:{pid}:{n.year}:{n.month}")],
                         [("⬅️ К профилю", f"ads:p:{pid}")]),
               card=Card(f"📊 {p.name} · {days} дн.", (rows[-31:] or [("Данных", "нет")]) + _totals(tot, cur)))


@router.callback_query(F.data.startswith("ads:rp:"))
@guard(_back_profile)
async def ads_report(c: CallbackQuery):
    _, _, pid, y, m = c.data.split(":")
    y, m = int(y), int(m)
    items = await client(await prof(pid)).report(y, m)
    items = sorted(items, key=lambda x: -(x.get("spent_budget") or 0))
    rows = [(f"{'🗑 ' if x.get('ad_is_deleted') else ''}{x.get('ad_title', '')[:24]}",
             f"👁 {x.get('views', 0)} · 👆 {x.get('clicks', 0)} · 🎯 {x.get('actions', 0)} · {money(x.get('spent_budget'), x.get('currency'))}")
            for x in items[:30]]
    total = sum(x.get("spent_budget") or 0 for x in items)
    cur = items[0].get("currency") if items else None
    pm, py = (m - 1, y) if m > 1 else (12, y - 1)
    nm, ny = (m + 1, y) if m < 12 else (1, y + 1)
    await show(c, "", kb([("◀️", f"ads:rp:{pid}:{py}:{pm}"), ("▶️", f"ads:rp:{pid}:{ny}:{nm}")],
                         [("⬅️ Статистика", f"ads:st:{pid}:7")]),
               card=Card(f"🗓 Отчёт {m:02d}.{y}", (rows or [("Объявлений", "нет")]) + [("—",), ("Итого потрачено", money(total, cur))]))


@router.callback_query(F.data.startswith("ads:tx:"))
@guard(_back_profile)
async def ads_tx(c: CallbackQuery):
    pid = c.data.split(":")[2]
    res = await client(await prof(pid)).transactions(25)
    rows = []
    for t in res.get("transactions") or []:
        peer = t.get("peer") or {}
        tp = peer.get("type")
        what = {"external": "пополнение" + (f" ({peer.get('comment')})" if peer.get("comment") else ""),
                "main_account": "основной аккаунт",
                "related_account": f"аккаунт {peer.get('account_title', '')}",
                "ad": f"объявление «{peer.get('ad_title', '')}»"}.get(tp, tp)
        rows.append((_d(t.get("date")), f"{money(t.get('amount'), t.get('currency'))} · {what}"))
    await show(c, "", kb([("⬅️ К профилю", f"ads:p:{pid}")]),
               card=Card("💸 Транзакции", rows or [("Операций", "нет")]))


# ------------------------------------------------------------------ связанные аккаунты
async def _related(p: db.AdsProfile) -> tuple[dict, list]:
    cl = Ads(crypto.dec(p.token_enc))
    main = await cl.main_account()
    try:
        rel = (await cl.related()).get("accounts") or []
    except AdsError:
        rel = []
    return main, rel


@router.callback_query(F.data.startswith("ads:ac:"))
@guard(_back_profile)
async def ads_accounts(c: CallbackQuery):
    p = await prof(c.data.split(":")[2])
    main, rel = await _related(p)
    mark = lambda acc_id: "✅ " if (p.account_id or main.get("account_id")) == acc_id else ""  # noqa: E731
    rows = [(f"{mark(main.get('account_id'))}⭐️ {main.get('title')}", money(main.get("remaining_budget"), main.get("currency")))]
    rows += [(f"{mark(a.get('account_id'))}{a.get('title')}", money(a.get("remaining_budget"), a.get("currency"))) for a in rel]
    btns = [[(f"⭐️ {main.get('title')} (основной)", f"ads:ra:{p.id}:m")]]
    btns += [[(f"👥 {a.get('title')}"[:40], f"ads:ra:{p.id}:{i}")] for i, a in enumerate(rel)]
    btns.append([("⬅️ К профилю", f"ads:p:{p.id}")])
    await show(c, "", kb(*btns), card=Card("👥 Аккаунты профиля", rows,
                                           note="✅ — с каким аккаунтом сейчас работает профиль. Связанные аккаунты "
                                                "пополняются с баланса основного."))


@router.callback_query(F.data.startswith("ads:ra:"))
@guard(_back_profile)
async def ads_account(c: CallbackQuery):
    _, _, pid, idx = c.data.split(":")
    p = await prof(pid)
    main, rel = await _related(p)
    a = main if idx == "m" else rel[int(idx)]
    cur = a.get("currency")
    card = Card(a.get("title", ""), [("ID", a.get("account_id"), "code"), ("Валюта", cur),
                                     ("Свободно", money(a.get("remaining_budget"), cur)),
                                     ("На объявлениях", money(a.get("ads_budget"), cur)),
                                     ("Потрачено", money(a.get("spent_budget"), cur))])
    btns = []
    active = (p.account_id or main.get("account_id")) == a.get("account_id")
    if not active:
        btns.append([("✅ Работать с этим аккаунтом", f"ads:use:{pid}:{idx}", "success")])
    if idx != "m":
        btns.append([("➕ Перевести с основного", f"ads:mv:{pid}:{idx}:u"), ("➖ Вернуть на основной", f"ads:mv:{pid}:{idx}:d")])
    btns.append([("⬅️ Аккаунты", f"ads:ac:{pid}")])
    await show(c, "", kb(*btns), card=card)


@router.callback_query(F.data.startswith("ads:use:"))
@guard(_back_profile)
async def ads_use(c: CallbackQuery):
    _, _, pid, idx = c.data.split(":")
    p = await prof(pid)
    main, rel = await _related(p)
    p.account_id = None if idx == "m" else rel[int(idx)]["account_id"]
    await db.save(p)
    _CURSORS.clear()
    await c.answer("Переключено")
    c2 = c.model_copy(update={"data": f"ads:p:{pid}"})
    await ads_profile(c2)


@router.callback_query(F.data.startswith("ads:mv:"))
async def ads_move(c: CallbackQuery, state: FSMContext):
    _, _, pid, idx, d = c.data.split(":")
    await start_form(c, state, "ads_move", ctx={"pid": int(pid), "idx": int(idx), "up": d == "u"})


@form("ads_move", "💸 Перевод между аккаунтами", [Field("amount", "Сумма:", "num")])
async def ads_move_done(event, values, ctx):
    p = await prof(ctx["pid"])
    main, rel = await _related(p)
    a = rel[ctx["idx"]]
    cur = a.get("currency")
    amt = values["amount"]
    _PENDING[event.from_user.id] = {"op": "accbudget", "pid": p.id, "account_id": a["account_id"], "amount": amt, "up": ctx["up"]}
    await say(event, (f"➕ Перевести {money(amt, cur)} с «{h(main.get('title'))}» на «{h(a.get('title'))}»?" if ctx["up"] else
                      f"➖ Вернуть {money(amt, cur)} с «{h(a.get('title'))}» на «{h(main.get('title'))}»?"),
              kb([("✅ Подтвердить", "ads:ok", "success"), ("✖️ Отмена", f"ads:ac:{p.id}")]))


# ------------------------------------------------------------------ аудитории (ретаргетинг по телефонам)
@router.callback_query(F.data.startswith("ads:au:"))
@guard(_back_profile)
async def ads_audiences(c: CallbackQuery):
    pid = c.data.split(":")[2]
    res = await client(await prof(pid)).audiences()
    auds = res.get("audiences") or []
    rows = [(x.get("title"), f"~{x.get('size', 0)} номеров · в {x.get('ads_count', 0)} объявл.") for x in auds]
    btns = [[(f"🎯 {x.get('title')}"[:40], f"ads:aud:{pid}:{x['audience_id']}")] for x in auds]
    btns.append([("➕ Новая аудитория", f"ads:aun:{pid}", "success")])
    btns.append([("⬅️ К профилю", f"ads:p:{pid}")])
    await show(c, "", kb(*btns), card=Card("🎯 Аудитории", rows or [("Аудиторий", "нет")],
                                           note="Номера телефонов или их SHA256 — для таргета «Пользователи»."))


@router.callback_query(F.data.startswith("ads:aud:"))
async def ads_audience(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    await show(c, f"🎯 <b>Аудитория #{aid}</b>",
               kb([("➕ Добавить номера", f"ads:aua:{pid}:{aid}"), ("🧹 Очистить", f"ads:auc:{pid}:{aid}")],
                  [("🗑 Удалить", f"ads:aux:{pid}:{aid}", "danger")], [("⬅️ Аудитории", f"ads:au:{pid}")]))


def _phones(s: str) -> list[str]:
    return [x for x in re.split(r"[,;\s]+", s or "") if x][:10000]


@router.callback_query(F.data.startswith(("ads:aun:", "ads:aua:")))
async def ads_aud_form(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    if parts[1] == "aun":
        await start_form(c, state, "ads_aud_new", ctx={"pid": int(parts[2])})
    else:
        await start_form(c, state, "ads_aud_add", ctx={"pid": int(parts[2]), "aid": int(parts[3])})


@form("ads_aud_new", "➕ Новая аудитория", [
    Field("title", "Название аудитории:"),
    Field("phones", "Номера (+7…) или SHA256 через пробел/строку — текстом или файлом .txt/.csv (до 10 000). "
                    "Можно пропустить и добавить позже:", "raw", optional=True, default=""),
])
async def ads_aud_new_done(event, values, ctx):
    p = await prof(ctx["pid"])
    try:
        a = await client(p).create_audience(values["title"][:64], _phones(values.get("phones")))
    except (AdsError, httpx.HTTPError) as e:
        return await say(event, f"❌ <code>{h(e)}</code>", kb([("⬅️ Аудитории", f"ads:au:{p.id}")]))
    await say(event, f"✅ Аудитория «{h(a.get('title'))}» создана.", kb([("⬅️ Аудитории", f"ads:au:{p.id}")]))


@form("ads_aud_add", "➕ Номера в аудиторию", [
    Field("phones", "Номера или SHA256 — текстом или файлом (до 10 000):", "raw")])
async def ads_aud_add_done(event, values, ctx):
    p = await prof(ctx["pid"])
    try:
        await client(p).edit_audience(ctx["aid"], add_phones=_phones(values["phones"]))
    except (AdsError, httpx.HTTPError) as e:
        return await say(event, f"❌ <code>{h(e)}</code>", kb([("⬅️ Аудитории", f"ads:au:{p.id}")]))
    await say(event, "✅ Номера добавлены.", kb([("⬅️ Аудитории", f"ads:au:{p.id}")]))


@router.callback_query(F.data.startswith(("ads:auc:", "ads:aux:")))
@guard(_back_profile)
async def ads_aud_act(c: CallbackQuery):
    _, act, pid, aid = c.data.split(":")
    cl = client(await prof(pid))
    if act == "auc":
        await cl.edit_audience(int(aid), reset_phones=True)
        msg = "🧹 Аудитория очищена."
    else:
        await cl.delete_audience(int(aid))
        msg = "🗑 Аудитория удалена."
    await show(c, msg, kb([("⬅️ Аудитории", f"ads:au:{pid}")]))


# ------------------------------------------------------------------ 🤖 автоматизация CPM
async def _rule(pid: int, aid: int) -> db.AdsAuto | None:
    r = await db.all_(db.AdsAuto, db.AdsAuto.profile_id == int(pid), db.AdsAuto.ad_id == int(aid))
    return r[0] if r else None


async def _auto_badge(pid: int, aid: int) -> str:
    r = await _rule(pid, aid)
    return " · 🤖 авто" if r and r.enabled else ""


def _step(v: float, pct: bool, cur: str | None) -> str:
    return f"{v:g}%" if pct else money(v, cur)


def _rule_rows(r: db.AdsAuto, cur: str | None) -> list:
    low = "нет показов" if r.low_views == 0 else f"≤ {r.low_views} показов"
    return [
        ("⏱ Проверка", f"раз в {r.interval_min} мин"),
        ("📈 Поднимать", f"{low} → +{_step(r.step_up, r.pct, cur)}"),
        ("📉 Снижать", f"≥ {r.high_views} показов → −{_step(r.step_down, r.pct, cur)}" if r.high_views else "выкл"),
        ("↕️ Границы", f"{money(r.min_cpm, cur)} … " + (money(r.max_cpm, cur) if r.max_cpm else "без потолка")),
        ("🔔 Уведомления", {"all": "каждое изменение", "limits": "только упор в границу", "off": "выкл"}.get(r.notify, r.notify)),
    ]


@router.callback_query(F.data.startswith("ads:ax:"))
@guard(_back_profile)
async def ads_auto(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    await _auto_screen(c, await prof(pid), int(aid))


async def _auto_screen(event, p: db.AdsProfile, aid: int, note: str | None = None):
    from .. import adsauto
    r = await _rule(p.id, aid)
    try:
        a = await client(p).ad(aid, target=False)
    except AdsError as e:
        if "NOT_FOUND" not in str(e):
            raise
        if r:  # объявление удалено в Ads — правило больше не нужно
            await db.delete(r)
        return await show(event, f"🗑 Объявления #{aid} в Telegram Ads больше нет — "
                                 + ("правило авто-CPM для него удалил." if r else "настраивать нечего."),
                          kb([("🤖 Автоматизация", f"ads:axl:{p.id}"), ("👤 К профилю", f"ads:p:{p.id}")]))
    cur = a.get("currency")
    rows = [("Объявление", a.get("title")), ("Сейчас CPM", money(a.get("cpm"), cur)),
            ("Статус", STATUS.get(a.get("status"), a.get("status"))), ("—",)]
    if r:
        rows.append(("Автоматизация", "🟢 работает" if r.enabled else "⏸ выключена"))
        rows += _rule_rows(r, cur)
        rows.append(("Последняя проверка", _d(r.last_check) if r.last_check else "ещё не было"))
        if r.state:
            rows.append(("Итог", r.state))
        ev = [e for e in adsauto.hist(r) if e.get("new") is not None][-8:]
        if ev:
            rows.append(("Изменения CPM",))
            rows += [(datetime.fromtimestamp(e["t"], timezone.utc).strftime("%d.%m %H:%M"),
                      f"{money(e['cpm'], cur)} → {money(e['new'], cur)} · {e['views']} показов") for e in reversed(ev)]
    else:
        rows.append(("Автоматизация", "не настроена"))
    card = Card(f"🤖 Авто-CPM #{aid}", rows, note=note or (
        "Раз в интервал бот смотрит, сколько было показов: мало — поднимает CPM, много — снижает, "
        "не выходя за границы. Пауза, модерация, нет бюджета или дневной лимит — не трогает."))
    i = p.id
    btns = []
    if r:
        btns.append([("⏸ Выключить", f"ads:axo:{i}:{aid}:0")] if r.enabled
                    else [("▶️ Включить", f"ads:axo:{i}:{aid}:1", "success")])
        f = lambda k, lbl: (lbl, f"ads:axf:{i}:{aid}:{k}")  # noqa: E731
        btns += [[f("interval", "⏱ Проверка"), f("notify", "🔔 Уведомления")],
                 [f("low", "📈 Когда поднимать"), f("up", "➕ Шаг вверх")],
                 [f("high", "📉 Когда снижать"), f("down", "➖ Шаг вниз")],
                 [f("min", "⬇️ Мин. CPM"), f("max", "⬆️ Макс. CPM")],
                 [("🔀 Шаг в валюте" if r.pct else "🔀 Шаг в %", f"ads:axm:{i}:{aid}"),
                  ("🎛 Пресеты", f"ads:axp:{i}:{aid}")],
                 [("🔁 Проверить сейчас", f"ads:axr:{i}:{aid}"), ("🗑 Удалить", f"ads:axd:{i}:{aid}", "danger")]]
    else:
        btns.append([("🎛 Выбрать пресет", f"ads:axp:{i}:{aid}", "success")])
        btns.append([("✍️ Свои настройки", f"ads:axs:{i}:{aid}")])
    btns.append([("⬅️ К объявлению", f"ads:a:{i}:{aid}")])
    await show(event, "", kb(*btns), card=card)


@router.callback_query(F.data.startswith("ads:axs:"))
async def ads_auto_setup(c: CallbackQuery, state: FSMContext):
    _, _, pid, aid = c.data.split(":")
    await start_form(c, state, "ads_auto", ctx={"pid": int(pid), "aid": int(aid)})


@form("ads_auto", "🤖 Авто-CPM", [
    Field("interval", "Как часто проверять показы?", "choice",
          choices=[("5 мин", 5), ("10 мин", 10), ("15 мин", 15), ("30 мин", 30), ("1 час", 60), ("2 часа", 120),
                   ("6 часов", 360)]),
    Field("low", "<b>Поднимать CPM</b>, если за этот интервал показов не больше N. Например <code>0</code> — "
                 "поднимать, только когда показов нет совсем:", "int", optional=True, default=0),
    Field("high", "<b>Снижать CPM</b>, если показов за интервал не меньше N (показы идут быстро). "
                  "<code>0</code> — никогда не снижать:", "int", optional=True, default=0),
    Field("mode", "Шаг изменения CPM:", "choice", choices=[("В валюте аккаунта (0.10, 0.50…)", "abs"),
                                                            ("В процентах от текущего CPM", "pct")]),
    Field("up", "На сколько <b>поднимать</b> за раз (например <code>0.10</code>, <code>0.75</code> или <code>10</code> для %):", "num"),
    Field("down", "На сколько <b>снижать</b> за раз:", "num", optional=True, default=0.1,
          when=lambda v: int(v.get("high") or 0) > 0),
    Field("min", "Минимальный CPM — ниже не опускать (0 — без нижней границы):", "num", optional=True, default=0),
    Field("max", "Максимальный CPM — выше не поднимать (<b>обязательно</b> поставь потолок, чтобы не слить бюджет):", "num"),
    Field("notify", "Уведомления:", "choice", choices=[("О каждом изменении CPM", "all"),
                                                       ("Только когда упёрся в границу", "limits"), ("Не присылать", "off")]),
])
async def ads_auto_done(event, values, ctx):
    p = await prof(ctx["pid"])
    low, high = int(values.get("low") or 0), int(values.get("high") or 0)
    mn, mx = float(values.get("min") or 0), float(values["max"])
    back = kb([("🔁 Заново", f"ads:axs:{p.id}:{ctx['aid']}"), ("⬅️ Назад", f"ads:ax:{p.id}:{ctx['aid']}")])
    if mx <= 0 or mx < mn:
        return await say(event, "❌ Максимальный CPM должен быть больше нуля и не меньше минимального.", back)
    if high and high <= low:
        return await say(event, f"❌ Порог снижения ({high}) должен быть больше порога подъёма ({low}).", back)
    if values["up"] <= 0:
        return await say(event, "❌ Шаг подъёма должен быть больше нуля.", back)
    r = await _rule(p.id, ctx["aid"]) or db.AdsAuto(profile_id=p.id, ad_id=ctx["aid"])
    r.enabled, r.interval_min, r.low_views, r.high_views = True, int(values["interval"]), low, high
    r.pct, r.step_up, r.step_down = values["mode"] == "pct", float(values["up"]), float(values.get("down") or 0.1)
    r.min_cpm, r.max_cpm, r.notify = mn, mx, values["notify"]
    r.last_check = r.last_views = None  # новые правила — новый отсчёт
    r.state = "настроено — первая проверка в течение минуты"
    await db.save(r)
    await _auto_screen(event, p, ctx["aid"], note="✅ Автоматизация включена. Первая проверка запомнит счётчик показов, "
                                                  f"первое решение — через {r.interval_min} мин.")


@router.callback_query(F.data.startswith(("ads:axo:", "ads:axr:", "ads:axd:")))
@guard(_back_profile)
async def ads_auto_act(c: CallbackQuery):
    from .. import adsauto
    parts = c.data.split(":")
    act, pid, aid = parts[1], int(parts[2]), int(parts[3])
    p, r = await prof(pid), await _rule(pid, aid)
    if not r:
        return await c.answer("Автоматизация не настроена", show_alert=True)
    note = None
    if act == "axo":
        r.enabled = parts[4] == "1"
        if r.enabled:
            r.last_check = r.last_views = None
        await db.save(r)
        await c.answer("Включено" if r.enabled else "Выключено")
    elif act == "axr":
        await c.answer("Проверяю…")
        note = "🔁 " + await adsauto.run_rule(r, None)
    else:
        await db.delete(r)
        await c.answer("Удалено")
        return await show(c, "🗑 Правило авто-CPM удалено.",
                          kb([("🤖 Автоматизация", f"ads:axl:{pid}")]))
    await _auto_screen(c, p, aid, note=note)


@router.callback_query(F.data.startswith("ads:axl:"))
@guard(_back_profile)
async def ads_auto_list(c: CallbackQuery):
    p = await prof(c.data.split(":")[2])
    rules = await db.all_(db.AdsAuto, db.AdsAuto.profile_id == p.id)
    titles = {}
    if rules:
        try:
            res = await client(p).call("getAdsById", ad_ids=[r.ad_id for r in rules])
            titles = {x["ad_id"]: x for x in res or []}
        except AdsError:
            pass
    rows = [[(("🟢 " if r.enabled else "⏸ ") + (titles.get(r.ad_id, {}).get("title") or f"#{r.ad_id}")[:24]
              + (f" · {money(titles[r.ad_id].get('cpm'), titles[r.ad_id].get('currency'))}" if r.ad_id in titles else ""),
              f"ads:ax:{p.id}:{r.ad_id}")] for r in rules]
    rows.append([("📋 Объявления", f"ads:l:{p.id}:0"), ("⬅️ К профилю", f"ads:p:{p.id}")])
    await show(c, f"🤖 <b>Авто-CPM · {h(p.name)}</b>\n" + (
        f"Правил: {len(rules)}, работают: {sum(r.enabled for r in rules)}" if rules else
        "Пока ни одного. Открой объявление → «🤖 Автоматизация CPM»."), kb(*rows))


# ---- пресеты
PRESETS = {
    "safe": ("🐢 Бережный", 30, 5, 3, 0.85, 1.3, 2.0, "раз в 30 мин, +5% / −3%, CPM от −15% до +30% от текущего"),
    "mid": ("⚖️ Сбалансированный", 15, 8, 4, 0.8, 1.5, 1.7, "раз в 15 мин, +8% / −4%, CPM от −20% до +50%"),
    "fast": ("🚀 Агрессивный", 10, 12, 5, 0.8, 2.0, 1.5, "раз в 10 мин, +12% / −5%, CPM от −20% до ×2"),
}


async def _avg_per_hour(p: db.AdsProfile, aid: int) -> float:
    """Сколько показов в час объявление набирало за последние сутки (по часам, где показы были)."""
    now = int(time.time())
    try:
        items = await client(p).ad_stats(aid, now - 86400, now + 60, 3600)
    except AdsError:
        return 0
    hours = [x.get("views") or 0 for x in items if (x.get("views") or 0) > 0]
    return sum(hours) / len(hours) if hours else 0


def _preset_values(k: str, cpm: float, per_hour: float, cur: str | None) -> dict:
    name, iv, up, down, lo, hi, fast, _ = PRESETS[k]
    prec = 0 if cur == "XTR" else 2
    high = int(per_hour * iv / 60 * fast) if per_hour else 0
    return {"interval_min": iv, "low_views": 0, "high_views": max(high, 10) if high else 0, "pct": True,
            "step_up": float(up), "step_down": float(down), "min_cpm": round(cpm * lo, prec),
            "max_cpm": round(cpm * hi, prec), "notify": "limits"}


@router.callback_query(F.data.startswith("ads:axp:"))
@guard(_back_profile)
async def ads_auto_presets(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    p = await prof(pid)
    a = await client(p).ad(int(aid), target=False)
    cur, cpm = a.get("currency"), float(a.get("cpm") or 0)
    ph = await _avg_per_hour(p, int(aid))
    lines = []
    for k, (name, *_rest, desc) in PRESETS.items():
        v = _preset_values(k, cpm, ph, cur)
        low_txt = f"снижать, если ≥ {v['high_views']} показов" if v["high_views"] else "не снижать (нет данных о показах)"
        lines.append(f"<b>{name}</b> — {desc}\n   сейчас это {money(v['min_cpm'], cur)} … {money(v['max_cpm'], cur)}, "
                     f"поднимать при 0 показов, {low_txt}")
    await show(c, f"🎛 <b>Пресеты авто-CPM</b>\nТекущий CPM {money(cpm, cur)}, за сутки в среднем "
                  f"{int(ph)} показов в час.\n\n" + "\n\n".join(lines) +
                  "\n\nПосле выбора любую настройку можно поменять отдельно.",
               kb(*[[(PRESETS[k][0], f"ads:axpa:{pid}:{aid}:{k}")] for k in PRESETS],
                  [("✍️ Свои настройки", f"ads:axs:{pid}:{aid}"), ("⬅️ Назад", f"ads:ax:{pid}:{aid}")]))


@router.callback_query(F.data.startswith("ads:axpa:"))
@guard(_back_profile)
async def ads_auto_preset_apply(c: CallbackQuery):
    _, _, pid, aid, k = c.data.split(":")
    p, aid = await prof(pid), int(aid)
    a = await client(p).ad(aid, target=False)
    v = _preset_values(k, float(a.get("cpm") or 0), await _avg_per_hour(p, aid), a.get("currency"))
    r = await _rule(p.id, aid) or db.AdsAuto(profile_id=p.id, ad_id=aid)
    for f, val in v.items():
        setattr(r, f, val)
    r.enabled, r.last_check, r.last_views = True, None, None
    r.state = f"пресет {PRESETS[k][0]} — первая проверка в течение минуты"
    await db.save(r)
    await c.answer("Готово")
    await _auto_screen(c, p, aid, note=f"✅ Включён пресет {PRESETS[k][0]}. Любую настройку можно поменять кнопками ниже.")


# ---- правка одной настройки
AUTO_FIELDS = {
    "interval": ("interval_min", Field("v", "Как часто проверять показы?", "choice",
                                       choices=[("5 мин", 5), ("10 мин", 10), ("15 мин", 15), ("30 мин", 30),
                                                ("1 час", 60), ("2 часа", 120), ("6 часов", 360)])),
    "low": ("low_views", Field("v", "Поднимать CPM, если за интервал показов не больше… (0 — только когда показов нет):", "int")),
    "high": ("high_views", Field("v", "Снижать CPM, если за интервал показов не меньше… (0 — не снижать):", "int")),
    "up": ("step_up", Field("v", "На сколько поднимать за раз (в TON или % — как выбрано):", "num")),
    "down": ("step_down", Field("v", "На сколько снижать за раз:", "num")),
    "min": ("min_cpm", Field("v", "Минимальный CPM (ниже не опускать, 0 — без границы):", "num")),
    "max": ("max_cpm", Field("v", "Максимальный CPM (выше не поднимать):", "num")),
    "notify": ("notify", Field("v", "Уведомления:", "choice", choices=[
        ("Каждое изменение", "all"), ("Только упор в границу", "limits"), ("Не присылать", "off")])),
}
for _k, (_attr, _f) in AUTO_FIELDS.items():
    def _mk(k=_k, attr=_attr, f=_f):
        @form(f"ads_axf_{k}", "🤖 Авто-CPM", [f])
        async def _done(event, values, ctx):
            p = await prof(ctx["pid"])
            r = await _rule(p.id, ctx["aid"])
            v = values["v"]
            err = None
            if k == "max" and (v <= 0 or v < r.min_cpm):
                err = f"максимум должен быть больше нуля и не меньше минимума ({r.min_cpm:g})"
            elif k == "min" and r.max_cpm and v > r.max_cpm:
                err = f"минимум не может быть больше максимума ({r.max_cpm:g})"
            elif k == "high" and v and v <= r.low_views:
                err = f"порог снижения должен быть больше порога подъёма ({r.low_views})"
            elif k == "low" and r.high_views and v >= r.high_views:
                err = f"порог подъёма должен быть меньше порога снижения ({r.high_views})"
            elif k in ("up", "down") and v <= 0:
                err = "шаг должен быть больше нуля"
            if err:
                return await _auto_screen(event, p, ctx["aid"], note=f"❌ Не сохранил: {err}")
            setattr(r, attr, v)
            if k in ("interval", "low", "high"):
                r.last_check = r.last_views = None  # новый отсчёт показов
            await db.save(r)
            await _auto_screen(event, p, ctx["aid"], note="✅ Сохранено")
        return _done
    _mk()


@router.callback_query(F.data.startswith("ads:axf:"))
async def ads_auto_field(c: CallbackQuery, state: FSMContext):
    _, _, pid, aid, k = c.data.split(":")
    await start_form(c, state, f"ads_axf_{k}", ctx={"pid": int(pid), "aid": int(aid)})


@router.callback_query(F.data.startswith("ads:axm:"))
@guard(_back_profile)
async def ads_auto_mode(c: CallbackQuery):
    _, _, pid, aid = c.data.split(":")
    p, r = await prof(pid), await _rule(int(pid), int(aid))
    a = await client(p).ad(int(aid), target=False)
    cpm = float(a.get("cpm") or 0) or 1
    # пересчитываем шаги, чтобы по смыслу осталось то же самое
    if r.pct:
        r.step_up, r.step_down = round(cpm * r.step_up / 100, 2), round(cpm * r.step_down / 100, 2)
    else:
        r.step_up, r.step_down = round(r.step_up / cpm * 100, 1), round(r.step_down / cpm * 100, 1)
    r.pct = not r.pct
    await db.save(r)
    await _auto_screen(c, p, int(aid), note="🔀 Шаг теперь " + ("в процентах" if r.pct else "в валюте аккаунта")
                       + " — значения пересчитаны от текущего CPM.")
