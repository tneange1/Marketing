"""📦 Пресеты таргета Telegram Ads: загрузить список @ботов (xlsx/json/текст) → бот сам создаёт
кампании по 10 ботов с CPM своей группы и на каждую — кампанию в Bedolaga (start-параметр) для отслеживания."""
import asyncio
import json
import re
import secrets

import httpx
from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from .. import adpresets as ap
from .. import bedolaga_api as bd
from .. import db
from ..forms import Field, form, start_form
from ..tgads import AdsError, money
from ..ui import Card, h, kb, say, show
from .ads import client, prof

router = Router(name="adsbulk")


class AdsPresetUpload(StatesGroup):
    file = State()


class AdsPresetAdd(StatesGroup):
    file = State()


def _mau(g) -> str:
    v = [b["mau"] for b in g["bots"] if b.get("mau")]
    if not v:
        return ""
    k = lambda x: f"{x / 1000:.0f}k"  # noqa: E731
    return f" · {k(min(v))}–{k(max(v))}"


# ------------------------------------------------------------------ список
@router.callback_query(F.data.regexp(r"^ads:pr:\d+$"))
async def presets(c: CallbackQuery, state: FSMContext):
    await state.clear()
    pid = int(c.data.split(":")[2])
    allp = await ap.all_()
    rows = [[(f"📦 {p['name']} · {len(p['groups'])} кампаний" + (" · 🚀" if p.get("runs") else ""), f"ads:pv:{pid}:{k}")]
            for k, p in allp.items()]
    rows += [[("📥 Загрузить пресет", f"ads:pu:{pid}", "success"), ("✍️ Из списка @ботов", f"ads:pnl:{pid}")],
             [("📄 Пример JSON", f"ads:px:{pid}")],
             [("⬅️ К профилю", f"ads:p:{pid}")]]
    await show(c, "📦 <b>Пресеты таргета</b>\n\nСписок @ботов → бот сам режет его на кампании по 10 штук, у каждой свой "
                  "CPM (по группе: дешёвые / средние / дорогие) и своя ссылка с меткой Bedolaga — видно, какая "
                  "десятка ботов приводит людей.\n\nФорматы: <b>xlsx</b> (колонки «Юзернейм», «Группа», «Подгруппа», "
                  "«MAU», можно «CPM»; лист «Резерв» — запасные боты), <b>json</b> или просто текст с @ботами.",
               kb(*rows))


@router.callback_query(F.data.startswith("ads:px:"))
async def example(c: CallbackQuery):
    await c.answer()
    data = json.dumps(ap.EXAMPLE_JSON, ensure_ascii=False, indent=2).encode()
    await c.message.answer_document(BufferedInputFile(data, "preset-example.json"),
                                    caption="📄 Пример пресета. tier — группа (у неё один CPM), name — кампания, "
                                            "в кампании до 10 ботов; больше — разрежу сам.")


@router.callback_query(F.data.startswith("ads:pu:"))
async def upload(c: CallbackQuery, state: FSMContext):
    pid = int(c.data.split(":")[2])
    await state.set_state(AdsPresetUpload.file)
    await state.update_data(pid=pid)
    await show(c, "📥 Пришли файл пресета (<b>.xlsx</b>, <b>.json</b>, <b>.txt</b>) — или список ботов сообщением: "
                  "<code>@bot @bot1 @bot2 t.me/bot3</code> (через пробел, запятую или с новой строки).",
               kb([("✖️ Отмена", f"ads:pr:{pid}")]))


@router.message(AdsPresetUpload.file)
async def upload_got(m: Message, state: FSMContext, bot: Bot):
    pid = (await state.get_data())["pid"]
    await state.clear()
    try:
        if m.document:
            if (m.document.file_size or 0) > 5 * 1024 * 1024:
                raise ValueError("файл больше 5 МБ")
            data = (await bot.download(m.document)).read()
            preset = ap.parse(data, m.document.file_name or "preset")
        else:
            preset = ap.parse_text(m.text or "", "Пресет")
    except Exception as e:  # noqa: BLE001
        return await say(m, f"❌ Не разобрал пресет: <code>{h(e)}</code>", kb([("🔁 Ещё раз", f"ads:pu:{pid}")]))
    k = await ap.new_id()
    await ap.save(k, preset)
    sk = preset.pop("skipped", None)
    if sk:
        await ap.save(k, preset)
    await _view(m, pid, k, note=f"✅ Загружен: {sum(len(g['bots']) for g in preset['groups'])} ботов"
                                 + (f", в резерве {len(preset['reserve'])}" if preset["reserve"] else "")
                                 + (f"\n⏭ Пропустил с пометкой ({len(sk)}): " + h(", ".join(sk[:12])) if sk else ""))


# ------------------------------------------------------------------ карточка пресета
@router.callback_query(F.data.startswith("ads:pv:"))
async def view(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    await _view(c, int(pid), k)


async def _cur(pid: int) -> str | None:
    try:
        return (await client(await prof(pid)).me()).get("currency")
    except (AdsError, httpx.HTTPError):
        return None


async def _view(event, pid: int, k: str, note: str | None = None):
    """Пресет: сверху — пачки автопилота и их результат; ниже — автопилот, режим, «⋯ Ещё»."""
    from .. import adspilot as P
    from ..tonrate import roi
    p = await ap.get(k)
    if not p:
        return await say(event, "Пресета нет.", kb([("⬅️ Пресеты", f"ads:pr:{pid}")]))
    st = await P.load(k)
    n_bots = sum(len(g["bots"]) for g in p["groups"])
    lines = [f"📦 <b>{h(p['name'])}</b> · {n_bots} ботов" + (f", резерв {len(p['reserve'])}" if p.get("reserve") else "")]
    if st:
        cur = await _cur(pid)
        rate = (st.get("rate") or {}).get("rub")
        sm = P.summary(st)
        lines.append(f"🤖 🌊 волнами · {'▶️ работает' if st.get('on') else '⏸ пауза'} · "
                     f"разведка {sm['scouts']} · пачек {sm['packs']}")
        packs = [(aid, a) for aid, a in st["ads"].items() if a["kind"] == "pack" and a.get("state") in ("live", "retiring")]
        if packs:
            lines.append("\n<b>Пачки</b>")
            for aid, a in sorted(packs, key=lambda x: (x[1].get("cls") or "", x[1]["name"])):
                x = a["s"]
                r = roi(x.get("spent", 0), x.get("revenue", 0) or 0, rate)
                lines.append(
                    f"{h(a['name'])} · {len(a['bots'])} бот. · CPM {a['cpm']:g}\n"
                    f"   👁 {x.get('views', 0)} · 💸 {money(x.get('spent', 0), cur)} · 👤 {x.get('regs', 0)} · "
                    f"💳 {x.get('paid', 0)}" + (f" · {r['roi']:+.0f}%" if r["roi"] is not None else ""))
        else:
            lines.append("\nПачек пока нет — они собираются после разведки (от "
                         f"{P.cfg(st, 'pack_min'):g} ботов одного класса).")
    else:
        lines.append("\nАвтопилот ещё не запускали.")
    rows = [[("🤖 Автопилот", f"ap:v:{pid}:{k}", "primary")]]
    rows.append([(f"🤖 Боты пресета ({sum(len(g['bots']) for g in p['groups'])})", f"ads:pb:{pid}:{k}:0"),
                 ("✏️ Название", f"ap:rn:{pid}:{k}")])
    rows.append([("⋯ Ещё", f"ads:pm:{pid}:{k}")])
    rows.append([("⬅️ Пресеты", f"ads:pr:{pid}")])
    await show(event, (f"{note}\n\n" if note else "") + "\n".join(lines) +
               "\n\nРазведка по ботам — «🤖 Автопилот → 🔬 Разведка».", kb(*rows))


@router.callback_query(F.data.startswith("ads:pm:"))
async def more(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    await show(c, "⋯ <b>Ещё</b>", kb([("🔗 Слить с другим пресетом", f"ads:mg:{pid}:{k}")],
                                    [("🧹 Пустые кампании Bedolaga", f"ads:pcl:{pid}:{k}")],
                                    [("🗑 Удалить пресет", f"ads:pd:{pid}:{k}", "danger")],
                                    [("⬅️ К пресету", f"ads:pv:{pid}:{k}")]))


@router.callback_query(F.data.startswith("ads:pt:"))
async def tier_summary(c: CallbackQuery):
    """Сводка категории пресета: кампании автопилота и ручные, где боты этой категории. Без списка ботов."""
    from .. import adspilot as P
    _, _, pid, k, n = c.data.split(":")
    p = await ap.get(k)
    tier = list(p["tiers"])[int(n)]
    mine = {b["u"].lower() for g in p["groups"] if g["tier"] == tier for b in g["bots"]}
    st = await P.load(k) or {"ads": {}}
    cur = await _cur(int(pid))
    tot = {"ads": 0, "live": 0, "cpm": [], "views": 0, "clicks": 0, "spent": 0.0, "regs": 0, "paid": 0, "revenue": 0.0}
    cls = {}
    for a in st["ads"].values():
        ours = [u for u in a.get("bots") or [] if u.lower() in mine]
        if not ours or len(ours) * 2 < len(a["bots"]):
            continue  # объявление в основном из другой категории
        x = a.get("s") or {}
        tot["ads"] += 1
        tot["live"] += a.get("state") == "live"
        tot["cpm"].append(a.get("found") or a.get("cpm") or 0)
        for f in ("views", "clicks", "regs", "paid"):
            tot[f] += int(x.get(f) or 0)
        tot["spent"] += float(x.get("spent") or 0)
        tot["revenue"] += float(x.get("revenue") or 0)
    for u, b in (st.get("bots") or {}).items():
        if u.lower() in mine and b.get("cls"):
            cls[b["cls"]] = cls.get(b["cls"], 0) + 1
    regs, paid = tot["regs"], tot["paid"]
    rows = [("Ботов в категории", str(len(mine))),
            ("Объявлений", f"{tot['ads']} (работают {tot['live']})"),
            ("Средний CPM", f"{sum(tot['cpm']) / len(tot['cpm']):.2f}" if tot["cpm"] else "—"),
            ("Показы / клики", f"{tot['views']} / {tot['clicks']}"
             + (f" · CTR {tot['clicks'] / tot['views'] * 100:.2f}%" if tot["views"] else "")),
            ("Потрачено", money(tot["spent"], cur)),
            ("Регистрации", str(regs) + (f" · {money(tot['spent'] / regs, cur)}/рег" if regs else "")),
            ("Покупки", str(paid) + (f" · {money(tot['spent'] / paid, cur)}/покупку" if paid else "")),
            ("Доход (Bedolaga)", f"{tot['revenue']:,.0f} ₽".replace(",", " ")),
            ("Конверсия рег → покупка", f"{paid / regs * 100:.1f}%" if regs else "—")]
    rate = (st.get("rate") or {}).get("rub")
    if rate and tot["spent"]:
        from ..tonrate import roi
        r = roi(tot["spent"], tot["revenue"], rate)
        rows.append(("Окупаемость", f"траты {r['spent_rub']:,.0f} ₽ → {'+' if r['profit'] >= 0 else ''}"
                                    f"{r['profit']:,.0f} ₽ ({r['roi']:+.0f}%)".replace(",", " ")))
    if cls:
        rows.append(("Классы автопилота", ", ".join(f"{P.CLS[c_]}: {v}" for c_, v in cls.items())))
    await show(c, "", kb([("🔄 Обновить", c.data), ("⬅️ К пресету", f"ads:pv:{pid}:{k}")]),
               card=Card(f"📊 {tier}", rows, note="Регистрации, покупки и доход — из кампаний Bedolaga."))


@router.callback_query(F.data.startswith("ads:pk:"))
async def check_bots(c: CallbackQuery):
    """Каждого бота — через getTargetBot: существует ли и принимает ли его Telegram Ads.
    Непрошедших убираю, на их место — проверенные из резерва."""
    import time
    _, _, pid, k = c.data.split(":")
    p = await ap.get(k)
    cl = client(await prof(int(pid)))
    await c.answer("Проверяю ботов…")
    msg = await c.message.answer(f"🔍 Проверяю {sum(len(g['bots']) for g in p['groups'])} ботов в Telegram Ads…")

    async def ok(u: str) -> str | None:
        try:
            await cl.bot("@" + u)
            return None
        except AdsError as e:
            return str(e)
        except httpx.HTTPError as e:
            return f"сеть: {e}"
        finally:
            await asyncio.sleep(0.25)

    bad, swapped = [], []
    reserve = list(p.get("reserve") or [])
    for g in p["groups"]:
        keep = []
        for b in g["bots"]:
            why = await ok(b["u"])
            if why:
                bad.append(f"@{b['u']} — {why}")
                while reserve:
                    r = reserve.pop(0)
                    if not await ok(r["u"]):
                        keep.append(r)
                        swapped.append(f"@{b['u']} → @{r['u']} ({g['name']})")
                        break
            else:
                keep.append(b)
        g["bots"] = keep
    p["groups"] = [g for g in p["groups"] if g["bots"]]
    p["reserve"], p["checked"] = reserve, time.time()
    await ap.save(k, p)
    try:
        await msg.delete()
    except Exception:  # noqa: BLE001
        pass
    rep = (f"🔍 Проверка: не прошли {len(bad)}" + (":\n" + "\n".join(h(x) for x in bad[:30]) if bad else " — все боты в порядке ✅")
           + ("\n\n🔁 Заменил из резерва:\n" + "\n".join(h(x) for x in swapped) if swapped else ""))
    await _view(c, int(pid), k, note=rep)


@router.callback_query(F.data.startswith("ads:pcl:"))
async def clean_bd(c: CallbackQuery):
    """Кампании «Ads · …» в Bedolaga без регистраций, у которых нет живого объявления, — удалить."""
    from .. import adspilot as P
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    used = set()
    for kk in (await ap.all_()):
        st = await P.load(kk)
        for a in (st or {}).get("ads", {}).values():
            if a.get("state") in ("live", "retiring") and a.get("camp_id"):
                used.add(a["camp_id"])
        for r in (await ap.get(kk) or {}).get("runs") or []:
            if r.get("ad_id") and r.get("camp_id"):
                used.add(r["camp_id"])
    bots = [b for b in await db.all_(db.Bedolaga) if b.web_api_token_enc]
    found = []
    for b in bots:
        try:
            for cid, cm in (await bd.campaigns(b)).items():
                if str(cm.get("name", "")).startswith("Ads · ") and not cm.get("registrations_count") and cid not in used:
                    found.append((b, cid, cm))
        except bd.BdError as e:
            return await c.answer(f"Bedolaga {b.name}: {e}"[:190], show_alert=True)
    if len(parts) < 5:
        if not found:
            return await c.answer("Пустых кампаний нет ✅", show_alert=True)
        names = "\n".join(f"• {h(cm['name'])} <code>{h(cm['start_parameter'])}</code>" for _, _, cm in found[:30])
        return await show(c, f"🧹 <b>Пустые кампании в Bedolaga: {len(found)}</b>\nБез регистраций и без живого объявления "
                             f"в Ads (остались от неудачных запусков):\n\n{names}",
                          kb([("🗑 Удалить все", f"ads:pcl:{pid}:{k}:y", "danger")], [("✖️ Нет", f"ads:pv:{pid}:{k}")]))
    await c.answer("Удаляю…")
    ok = 0
    for b, cid, _ in found:
        try:
            await bd.delete_campaign(b, cid)
            ok += 1
        except bd.BdError:
            pass
    await _view(c, int(pid), k, note=f"🧹 Удалено пустых кампаний в Bedolaga: {ok} из {len(found)}")


@router.callback_query(F.data.startswith("ads:pd:"))
async def delete(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    await ap.remove(k)
    await c.answer("Удалён (объявления в Ads и кампании в Bedolaga остались)", show_alert=True)
    await show(c, "🗑 Пресет удалён.", kb([("⬅️ Пресеты", f"ads:pr:{pid}")]))


@router.callback_query(F.data.startswith("ads:pc:"))
async def tier_cpm(c: CallbackQuery, state: FSMContext):
    _, _, pid, k, n = c.data.split(":")
    p = await ap.get(k)
    tier = list(p["tiers"])[int(n)]
    await start_form(c, state, "adsb_cpm", ctx={"pid": int(pid), "k": k, "tier": tier})


@form("adsb_cpm", "💰 CPM группы", [Field("cpm", "CPM (цена за 1000 показов в валюте аккаунта) для всей группы, "
                                             "например <code>1</code> для дешёвых или <code>10</code> для дорогих:", "num")])
async def tier_cpm_done(event, values, ctx):
    p = await ap.get(ctx["k"])
    if float(values["cpm"]) < 0.1:
        return await say(event, "❌ CPM в Telegram Ads — от 0.10.", kb([("⬅️ К пресету", f"ads:pv:{ctx['pid']}:{ctx['k']}")]))
    p["tiers"][ctx["tier"]] = float(values["cpm"])
    await ap.save(ctx["k"], p)
    await say(event, f"✅ CPM «{h(ctx['tier'])}» для ручных кампаний: {values['cpm']}",
              kb([("⋯ Ещё", f"ads:pm:{ctx['pid']}:{ctx['k']}")]))


# ------------------------------------------------------------------ запуск
async def _bd_choices(values, ctx):
    out = [(f"🤖 {b.name}", str(b.id)) for b in await db.all_(db.Bedolaga) if b.web_api_token_enc]
    return out + [("🔗 Своя ссылка (без отслеживания)", "url")]


@router.callback_query(F.data.startswith("ads:pl:"))
async def launch(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "adsb_launch", ctx={"pid": int(pid), "k": k})


@form("adsb_launch", "🚀 Кампании из пресета", [
    Field("text", "Текст объявления — до 160 символов (одинаковый во всех кампаниях):", "raw"),
    Field("bd", "Куда ведёт кнопка? Бот Bedolaga — на каждую кампанию создам там свою кампанию "
                "(ссылка <code>?start=…</code>), чтобы видеть регистрации:", "choice", choices=_bd_choices),
    Field("url", "Ссылка (t.me/… или сайт):", when=lambda v: v.get("bd") == "url"),
    Field("budget", "Сколько положить на <b>каждую</b> кампанию с баланса (0 — не класть, пополнишь сам):", "num",
          optional=True, default=0),
    Field("daily", "Лимит трат в день на кампанию (0 — без лимита):", "num", optional=True, default=0),
    Field("start", "Запуск после модерации:", "choice", choices=[("▶️ Сразу", "run"), ("⏸ На паузе", "pause")]),
])
async def launch_done(event, values, ctx):
    pid, k = ctx["pid"], ctx["k"]
    p = await ap.get(k)
    text = (values.get("text") or "").strip()
    if not 1 <= len(text) <= 160:
        return await say(event, f"❌ Текст: {len(text)} символов, нужно 1–160.", kb([("🔁 Заново", f"ads:pl:{pid}:{k}")]))
    if 0 < float(values.get("budget") or 0) < 1:
        return await say(event, "❌ Бюджет объявления — 0 или от 1 (меньше Telegram не даёт положить).",
                         kb([("🔁 Заново", f"ads:pl:{pid}:{k}")]))
    p["launch"] = {"text": text, "bd": values["bd"], "url": (values.get("url") or "").strip(),
                   "budget": float(values.get("budget") or 0), "daily": float(values.get("daily") or 0),
                   "paused": values.get("start") == "pause"}
    await ap.save(k, p)
    cur = await _cur(pid)
    L = p["launch"]
    b = await db.get(db.Bedolaga, int(L["bd"])) if L["bd"] != "url" else None
    total = L["budget"] * len(p["groups"])
    card = Card(f"🚀 {p['name']}", [
        ("Кампаний в Ads", f"{len(p['groups'])} (по ≤10 ботов)"),
        ("CPM", ", ".join(f"{t.split('—')[-1].strip()[:18]}: {money(v or 0.1, cur)}" for t, v in p["tiers"].items())),
        ("Ссылка", f"бот {b.name}: своя метка на каждую кампанию" if b else L["url"]),
        ("Бюджет", f"{money(L['budget'], cur)} × {len(p['groups'])} = {money(total, cur)}" if L["budget"] else "не кладу"),
        ("Лимит в день", money(L["daily"], cur) if L["daily"] else "нет"),
        ("Запуск", "⏸ на паузе" if L["paused"] else "▶️ сразу после модерации"),
    ], note=f"Текст: {text}\nБотов, которых Ads не принимает, заменю из резерва или уберу.")
    await show(event, "", kb([("✅ Создать всё", f"ads:pgo:{pid}:{k}", "success")], [("✖️ Отмена", f"ads:pv:{pid}:{k}")]),
               card=card)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())[:8] or "g"


@router.callback_query(F.data.startswith("ads:pgo:"))
async def launch_go(c: CallbackQuery, bot: Bot):
    _, _, pid, k = c.data.split(":")
    pid = int(pid)
    pr, p = await prof(pid), await ap.get(k)
    L = p.get("launch") or {}
    cl = client(pr)
    await c.answer("Создаю…")
    msg = await c.message.answer("⏳ Проверяю ботов в Telegram Ads…")
    log: list[str] = []

    async def step(line: str):
        log.append(line)
        try:
            await msg.edit_text("🚀 <b>Создаю кампании</b>\n" + "\n".join(log[-25:]))
        except Exception:  # noqa: BLE001
            pass

    b = await db.get(db.Bedolaga, int(L["bd"])) if L.get("bd") not in (None, "url") else None
    need = (L.get("budget") or 0) * len(p["groups"])
    if need:
        try:
            have = float((await cl.me()).get("remaining_budget") or 0)
            if have < need:
                return await step(f"⛔️ На аккаунте Ads свободно {have:g}, нужно {need:g}. Пополни аккаунт "
                                  "или создай с бюджетом 0.")
        except (AdsError, httpx.HTTPError):
            pass
    uname = None
    if b:
        try:
            uname = await bd.bot_username(b)
        except bd.BdError as e:
            return await step(f"❌ Bedolaga: {h(e)}")
    ok_cache: dict[str, bool] = {}

    async def accepted(u: str) -> bool:
        if u not in ok_cache:
            try:
                await cl.bot("@" + u)
                ok_cache[u] = True
            except AdsError:
                ok_cache[u] = False
            await asyncio.sleep(0.2)
        return ok_cache[u]

    reserve = [r["u"] for r in p.get("reserve") or []]
    done_groups = {r["group"] for r in p.get("runs") or [] if r.get("ad_id")}
    tag = secrets.token_hex(2)
    for gi, g in enumerate(p["groups"]):
        if g["name"] in done_groups:
            await step(f"⏭ {h(g['name'])}: уже создана")
            continue
        bots, dropped = [], []
        for x in g["bots"]:
            (bots if await accepted(x["u"]) else dropped).append(x["u"])
        while dropped and len(bots) < len(g["bots"]) and reserve:
            r = reserve.pop(0)
            if await accepted(r):
                bots.append(r)
        if not bots:
            await step(f"❌ {h(g['name'])}: ни один бот не принят Ads")
            continue
        cpm = p["tiers"].get(g["tier"]) or 0.1
        param, camp_id = None, None
        url = L.get("url")
        if b:
            param = f"ads_{k}_{_slug(g['name'])}_{tag}{gi}"
            try:
                camp = await bd.create_campaign(b, f"Ads · {p['name']} · {g['name']}", param)
                camp_id = camp.get("id")
            except bd.BdError as e:
                await step(f"❌ {h(g['name'])}: кампания Bedolaga — {h(e)}")
                continue
            url = f"https://t.me/{uname}?start={param}"
        params = {"title": f"{p['name'][:80]} · {g['name']}"[:128], "promote_url": url, "cpm": cpm,
                  "placement": "bot_banner", "target": {"type": "bots", "bot_ids": ["@" + x for x in bots]},
                  "text": L["text"], "initial_budget": L.get("budget") or None,
                  "daily_budget_limit": L.get("daily") or None, "is_paused": True if L.get("paused") else None}
        try:
            ad = await cl.create_ad(**params)
        except (AdsError, httpx.HTTPError) as e:
            await step(f"❌ {h(g['name'])}: Ads — {h(e)}")
            if camp_id:  # не оставлять пустую кампанию в Bedolaga
                try:
                    await bd.delete_campaign(b, camp_id)
                except bd.BdError:
                    pass
            if "WORDS_NOT_ALLOWED" in str(e):
                await step("⛔️ Telegram Ads не пропускает слова в тексте — поменяй текст и запусти снова.")
                break
            if "BUDGET_NOT_ENOUGH" in str(e):
                await step("⛔️ На аккаунте Ads не хватает денег — пополни или поставь бюджет 0.")
                break
            continue
        p.setdefault("runs", []).append({"group": g["name"], "ad_id": ad["ad_id"], "camp_id": camp_id, "param": param,
                                         "cpm": cpm, "bots": bots})
        await ap.save(k, p)
        await step(f"✅ {h(g['name'])}: {len(bots)} ботов, CPM {cpm}" +
                   (f", убрал {', '.join('@' + d for d in dropped)}" if dropped else ""))
    p["reserve"] = [r for r in p.get("reserve") or [] if r["u"] in reserve]
    await ap.save(k, p)
    await step("\nГотово. Модерация начнётся сама, если на объявлении есть бюджет.")
    await msg.edit_reply_markup(reply_markup=kb([("📊 Результаты", f"ads:prs:{pid}:{k}", "primary")],
                                                [("📦 К пресету", f"ads:pv:{pid}:{k}")]))


# ------------------------------------------------------------------ результаты
@router.callback_query(F.data.startswith("ads:prs:"))
async def results(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    pid = int(pid)
    pr, p = await prof(pid), await ap.get(k)
    cl = client(pr)
    await c.answer("Собираю…")
    L = p.get("launch") or {}
    regs: dict = {}
    b = await db.get(db.Bedolaga, int(L["bd"])) if L.get("bd") not in (None, "url") else None
    berr = ""
    if b:
        try:
            regs = await bd.campaigns(b)
        except bd.BdError as e:
            berr = f"\n⚠️ Bedolaga: {h(e)}"
    lines, cur = [], None
    tot = {"spent": 0.0, "views": 0, "clicks": 0, "regs": 0}
    btns = []
    for r in p.get("runs") or []:
        if not r.get("ad_id"):
            continue
        try:
            a = await cl.ad(r["ad_id"])
        except (AdsError, httpx.HTTPError):
            lines.append(f"• {h(r['group'])}: объявление не найдено")
            continue
        cur = a.get("currency")
        spent, views, clicks = float(a.get("spent_budget") or 0), a.get("views") or 0, a.get("clicks") or 0
        n = (regs.get(r.get("camp_id")) or {}).get("registrations_count")
        tot["spent"] += spent
        tot["views"] += views
        tot["clicks"] += clicks
        tot["regs"] += n or 0
        per = f" · {money(spent / n, cur)}/рег" if n else ""
        lines.append(f"• <b>{h(r['group'])}</b> (CPM {r.get('cpm')}): 👁 {views} · 👆 {clicks} · 💸 {money(spent, cur)}"
                     + (f" · 👤 {n}{per}" if n is not None else ""))
        btns.append((f"📢 {r['group']}", f"ads:a:{pid}:{r['ad_id']}"))
    head = (f"📊 <b>{h(p['name'])}</b>\nВсего: 👁 {tot['views']} · 👆 {tot['clicks']} · 💸 {money(tot['spent'], cur)}"
            + (f" · 👤 {tot['regs']} регистраций · {money(tot['spent'] / tot['regs'], cur)}/рег" if tot["regs"] else ""))
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows += [[("🔄 Обновить", f"ads:prs:{pid}:{k}"), ("📦 К пресету", f"ads:pv:{pid}:{k}")]]
    await show(c, head + berr + "\n\n" + ("\n".join(lines) or "Кампаний ещё нет.") +
               "\n\n<i>👤 — пришли в бота по метке кампании (Bedolaga). Дорогая регистрация — снижай CPM или выключай "
               "эту десятку; дешёвая — поднимай CPM, чтобы забрать больше показов.</i>", kb(*rows))


# ---------- правка списка ботов пресета ----------
_ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


async def _bots_screen(event, pid: str, k: str, page: int, note: str | None = None):
    p = await ap.get(k)
    us = [b["u"] for g in p["groups"] for b in g["bots"]]
    per = 30
    page = max(0, min(page, (len(us) - 1) // per if us else 0))
    chunk = us[page * per:(page + 1) * per]
    rows = [[(f"@{u}"[:32], f"ads:pbc:{pid}:{k}:{page}:{u}") for u in chunk[j:j + 2]] for j in range(0, len(chunk), 2)]
    nav = ([("◀️", f"ads:pb:{pid}:{k}:{page - 1}")] if page else []) + \
          ([("▶️", f"ads:pb:{pid}:{k}:{page + 1}")] if len(us) > (page + 1) * per else [])
    if nav:
        rows.append(nav)
    rows.append([("➕ Добавить ботов", f"ads:pba:{pid}:{k}"), ("📄 Из файла", f"ads:pbf:{pid}:{k}")])
    rows.append([("🔍 Найти бота", f"ads:pbs:{pid}:{k}"), ("🔤 Найти арабских", f"ads:pbr:{pid}:{k}")])
    rows.append([("⬅️ К пресету", f"ads:pv:{pid}:{k}")])
    txt = (f"{note}\n\n" if note else "") + f"✏️ <b>Боты пресета «{h(p['name'])}»</b> — {len(us)}\n" \
          "Нажми на бота — откроется его карточка: статистика автопилота и кнопка «Убрать»."
    await show(event, txt, kb(*rows))


@router.callback_query(F.data.startswith("ads:pb:"))
async def preset_bots(c: CallbackQuery):
    _, _, pid, k, page = c.data.split(":")
    await _bots_screen(c, pid, k, int(page))


async def _drop_everywhere(pid: str, k: str, names: list[str]) -> str:
    from .. import adspilot as P
    p = await ap.get(k)
    n = sum(ap.remove_bot(p, u) for u in names)
    await ap.save(k, p)
    s = await P.load(k)
    extra = ""
    if s:
        cl = client(await prof(int(pid)))
        for u in names:
            try:
                await P.drop_bot(s, cl, u)
            except Exception as e:  # noqa: BLE001
                extra += f"\n⚠️ @{u}: {h(e)}"
        await P.save(k, s)
    return f"🗑 Убрал из пресета: {n} — " + ", ".join("@" + u for u in names[:20]) + extra


@router.callback_query(F.data.startswith("ads:pbc:"))
async def preset_bot_card(c: CallbackQuery):
    from .. import adspilot as P
    _, _, pid, k, page, u = c.data.split(":", 5)
    p, s = await ap.get(k), await P.load(k)
    title = next((b.get("title") for g in p["groups"] for b in g["bots"] if b["u"] == u), None)
    mau = next((b.get("mau") for g in p["groups"] for b in g["bots"] if b["u"] == u), None)
    lines = [f"🤖 <b>@{h(u)}</b>" + (f" — {h(title)}" if title else ""), f"https://t.me/{h(u)}"]
    if mau:
        lines.append(f"MAU: {mau:,.0f}".replace(",", " "))
    if s:
        b = s["bots"].get(u, {})
        st_ = ("🧊 холд" if b.get("cool_until") else "🚫 выбыл" if b.get("bad", 0) >= 2 else
               f"📦 в пачке {s['ads'].get(b['pack'], {}).get('name', '')}" if b.get("pack") else
               P.CLS.get(b.get("cls"), "") + " — ждёт пачку" if b.get("cls") else
               "🔬 в разведке" if b.get("scout") else "⏳ в очереди" if u in (s.get("queue") or []) else "ещё не проверялся")
        lines.append(f"\nСтатус: {h(st_)}")
        if b.get("found"):
            lines.append(f"Цена, при которой пошли показы: CPM {b['found']:g}")
        tot = {"views": 0, "clicks": 0, "spent": 0.0, "regs": 0, "paid": 0}
        for a in s["ads"].values():
            if a["kind"] == "scout" and a["bots"] == [u]:
                for f in tot:
                    tot[f] += a["s"].get(f, 0) or 0
        if any(tot.values()):
            lines.append(f"Разведка: 👁 {tot['views']} · 👆 {tot['clicks']} · 💸 {tot['spent']:.2f} · "
                         f"👤 {tot['regs']} · 💳 {tot['paid']}")
    await show(c, "\n".join(lines), kb([("🗑 Убрать из пресета", f"ads:pbx:{pid}:{k}:{page}:{u}", "danger")],
                                        [("⬅️ Боты пресета", f"ads:pb:{pid}:{k}:{page}")]))


@router.callback_query(F.data.startswith("ads:pbx:"))
async def preset_bot_del(c: CallbackQuery):
    _, _, pid, k, page, u = c.data.split(":", 5)
    await c.answer("Убираю…")
    msg = await _drop_everywhere(pid, k, [u])
    await _bots_screen(c, pid, k, int(page), note=msg)


@router.callback_query(F.data.startswith("ads:pba:"))
async def preset_bot_add(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "ads_pbadd", ctx={"pid": pid, "k": k})


@form("ads_pbadd", "➕ Боты в пресет", [Field("names", "Пришли ботов через пробел, запятую или с новой строки "
                                                   "(<code>@bot1 @bot2</code> или ссылки t.me/…):")])
async def preset_bot_add_done(event, values, ctx):
    p = await ap.get(ctx["k"])
    names = [x for x in re.split(r"[,\s]+", values["names"]) if x]
    cl = client(await prof(int(ctx["pid"])))
    ok, bad = [], []
    for x in names:
        u = ap.norm(x)
        if not u:
            continue
        try:
            await cl.bot("@" + u)
            ok.append(u)
        except AdsError as e:
            bad.append(f"@{u} ({e})")
        await asyncio.sleep(0.1)
    new = ap.add_bots(p, ok)
    await ap.save(ctx["k"], p)
    msg = f"➕ Добавил: {len(new)}" + (" — " + ", ".join("@" + u for u in new[:20]) if new else "")
    if len(ok) > len(new):
        msg += f"\nУже были в пресете: {len(ok) - len(new)}"
    if bad:
        msg += "\n❌ Telegram Ads не знает: " + ", ".join(bad[:10])
    if new:
        msg += "\nАвтопилот возьмёт их в следующие волны."
    await _bots_screen(event, ctx["pid"], ctx["k"], 10**6, note=h(msg))


@router.callback_query(F.data.startswith("ads:pbr:"))
async def preset_arabic(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) > 4:  # подтверждено: убрать найденных
        found = json.loads(await db.setting(f"ads_arabic:{k}") or "[]")
        await c.answer("Убираю…")
        msg = await _drop_everywhere(pid, k, found)
        return await _bots_screen(c, pid, k, 0, note=msg)
    p = await ap.get(k)
    us = [b["u"] for g in p["groups"] for b in g["bots"]]
    await c.answer()
    await show(c, f"🔤 Проверяю названия {len(us)} ботов…", None)
    cl = client(await prof(int(pid)))
    found = []
    titles = {b["u"]: b.get("title") or "" for g in p["groups"] for b in g["bots"]}
    for u in us:
        if _ARABIC.search(titles.get(u, "")):  # название уже есть из файла — без запроса
            found.append(u)
            continue
        try:
            info = await cl.bot("@" + u)
        except Exception:  # noqa: BLE001
            continue
        if _ARABIC.search(json.dumps(info, ensure_ascii=False)):
            found.append(u)
        await asyncio.sleep(0.1)
    if not found:
        return await _bots_screen(c, pid, k, 0, note="🔤 Ботов с арабским в названии не нашёл.")
    await db.set_setting(f"ads_arabic:{k}", json.dumps(found))
    await show(c, f"🔤 <b>С арабским в названии/описании: {len(found)}</b>\n" + ", ".join("@" + h(u) for u in found)
               + "\n\nУбрать их из пресета? Их реклама автопилота встанет в hold и удалится.",
               kb([("🗑 Убрать всех", f"ads:pbr:{pid}:{k}:y", "danger")], [("✖️ Нет", f"ads:pb:{pid}:{k}:0")]))


@router.callback_query(F.data.startswith("ads:pbf:"))
async def preset_add_file(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await state.set_state(AdsPresetAdd.file)
    await state.update_data(pid=pid, k=k)
    await show(c, "📄 <b>Добавить ботов из файла</b>\nПришли xlsx / json / txt — как при загрузке пресета. "
                  "Строки с пометкой («иранская аудитория», «не VPN») пропущу, кто уже есть — не задвою.",
               kb([("✖️ Отмена", f"ads:pb:{pid}:{k}:0")]))


@router.message(AdsPresetAdd.file)
async def preset_add_file_got(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    pid, k = d["pid"], d["k"]
    try:
        if m.document:
            if (m.document.file_size or 0) > 5 * 1024 * 1024:
                raise ValueError("файл больше 5 МБ")
            src = ap.parse((await bot.download(m.document)).read(), m.document.file_name or "file")
        else:
            src = ap.parse_text(m.text or "", "x")
    except Exception as e:  # noqa: BLE001
        return await _bots_screen(m, pid, k, 0, note=f"❌ Не разобрал файл: <code>{h(e)}</code>")
    p = await ap.get(k)
    names = [b["u"] for g in src["groups"] for b in g["bots"]]
    banned = {x.lower() for x in p.get("banned") or []}
    new = ap.add_bots(p, [u for u in names if u.lower() not in banned])
    await ap.save(k, p)
    sk = src.get("skipped") or []
    msg = (f"📄 В файле {len(names)} ботов: добавил {len(new)}, уже были {len(names) - len(new) - sum(1 for u in names if u.lower() in banned)}"
           + (f", раньше убраны тобой — {sum(1 for u in names if u.lower() in banned)}" if banned & {u.lower() for u in names} else "")
           + (f"\n⏭ С пометкой пропустил ({len(sk)}): " + ", ".join(sk[:10]) if sk else "")
           + ("\nАвтопилот возьмёт новых в следующие волны." if new else ""))
    await _bots_screen(m, pid, k, 10**6, note=h(msg))


# ---------- ✍️ пресет из списка @ботов
@router.callback_query(F.data.startswith("ads:pnl:"))
async def new_from_list(c: CallbackQuery, state: FSMContext):
    await start_form(c, state, "ads_pnl", ctx={"pid": int(c.data.split(":")[2])})


@form("ads_pnl", "✍️ Пресет из списка", [
    Field("name", "Название пресета:"),
    Field("bots", "Боты через пробел, запятую или с новой строки — <code>@bot @bot1 @bot2 t.me/bot3</code>:", "raw"),
])
async def new_from_list_done(event, values, ctx):
    try:
        p = ap.parse_text(values["bots"], values["name"].strip()[:80] or "Пресет")
    except ValueError as e:
        return await say(event, f"❌ {h(e)}", kb([("🔁 Ещё раз", f"ads:pnl:{ctx['pid']}")]))
    k = await ap.new_id()
    await ap.save(k, p)
    await _view(event, ctx["pid"], k, note=f"✅ Пресет «{h(p['name'])}»: {sum(len(g['bots']) for g in p['groups'])} ботов")


# ---------- 🔗 слияние пресетов (и их автопилотов)
@router.callback_query(F.data.startswith("ads:mg:"))
async def merge_pick(c: CallbackQuery):
    from .. import adspilot as P
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    allp = await ap.all_()
    if len(parts) == 4:
        others = [(x, p) for x, p in allp.items() if x != k]
        if not others:
            return await show(c, "Других пресетов нет — сливать не с чем.", kb([("⬅️ Ещё", f"ads:pm:{pid}:{k}")]))
        rows = [[(f"🔗 {p['name']} · {sum(len(g['bots']) for g in p['groups'])} ботов"[:60], f"ads:mg:{pid}:{k}:{x}")]
                for x, p in others]
        rows.append([("⬅️ Ещё", f"ads:pm:{pid}:{k}")])
        return await show(c, f"🔗 <b>Слить с «{h(allp[k]['name'])}»</b>\nКакой пресет влить в этот?", kb(*rows))
    k2 = parts[4]
    a_, b_ = allp.get(k), allp.get(k2)
    if not a_ or not b_:
        return await show(c, "Пресета нет.", kb([("⬅️ Ещё", f"ads:pm:{pid}:{k}")]))
    if len(parts) == 5:
        ua = {x["u"].lower() for g in a_["groups"] for x in g["bots"]}
        ub = {x["u"].lower() for g in b_["groups"] for x in g["bots"]}
        sb = await P.load(k2)
        live = sum(1 for a in (sb or {}).get("ads", {}).values() if a.get("state") in ("live", "parked"))
        return await show(c, f"🔗 <b>«{h(b_['name'])}» → «{h(a_['name'])}»</b>\n\n"
                             f"Новых ботов добавится: <b>{len(ub - ua)}</b>\nОбщих: <b>{len(ub & ua)}</b> — у них оставлю то, "
                             "где больше узнали (пачка, класс, найденная цена).\n"
                             f"Объявлений и пачек автопилота перенесу: <b>{live}</b> — со статистикой, текстами, очередью "
                             "и логом. Ничего в Ads не пересоздаётся.\n\n"
                             f"Пресет «{h(b_['name'])}» после слияния исчезнет. Если на общего бота шли две разведки — "
                             "лишнюю бот уберёт сам (hold и удаление).",
                          kb([("🔗 Слить", f"ads:mg:{pid}:{k}:{k2}:y", "primary")], [("✖️ Нет", f"ads:mg:{pid}:{k}")]))
    await c.answer("Сливаю…")
    async with P.lock(k), P.lock(k2):
        try:
            msg = await P.merge(k, k2)
        except Exception as e:  # noqa: BLE001
            return await show(c, f"❌ {h(e)}", kb([("⬅️ Ещё", f"ads:pm:{pid}:{k}")]))
    await _view(c, int(pid), k, note=h(msg))


# ---------- 🔍 поиск бота в пресете
@router.callback_query(F.data.startswith("ads:pbs:"))
async def preset_bot_search(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "ads_pbs", ctx={"pid": pid, "k": k})


@form("ads_pbs", "🔍 Найти бота", [Field("q", "Часть @юзернейма или названия (можно ссылку t.me/…):")])
async def preset_bot_search_done(event, values, ctx):
    pid, k = ctx["pid"], ctx["k"]
    p = await ap.get(k)
    q = (ap.norm(values["q"]) or values["q"]).strip().lstrip("@").lower()
    hits = [b for g in p["groups"] for b in g["bots"]
            if q and (q in b["u"].lower() or q in (b.get("title") or "").lower())]
    rows = [[(f"@{b['u']}" + (f" · {b['title']}" if b.get("title") else ""))[:60], f"ads:pbc:{pid}:{k}:0:{b['u']}"]
            for b in hits[:30]]
    rows = [[tuple(r)] for r in rows]
    rows.append([("🔍 Искать ещё", f"ads:pbs:{pid}:{k}"), ("⬅️ Боты пресета", f"ads:pb:{pid}:{k}:0")])
    await say(event, (f"🔍 «{h(values['q'])}»: найдено {len(hits)}" + (" (показаны первые 30)" if len(hits) > 30 else "")
                      + ("\nНажми на бота — откроется карточка с кнопкой «Убрать»." if hits else "")), kb(*rows))
