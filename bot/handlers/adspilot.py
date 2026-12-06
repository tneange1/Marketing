"""Экраны 🤖 автопилота Telegram Ads (логика — bot/adspilot.py)."""
import time
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from .. import adpresets as ap
from .. import adspilot as P
from .. import db, dest
from ..forms import Field, form, start_form
from ..tgads import money
from ..ui import Card, h, kb, say, show
from .ads import client, prof
from .adsbulk import _bd_choices, _cur

router = Router(name="adspilot")


def locked(fn):
    """Нажатие кнопки автопилота ждёт, пока закончится предыдущее (и тик) — без гонок и дублей."""
    import functools

    @functools.wraps(fn)
    async def wrap(c, *a, **kw):
        k = c.data.split(":")[3]
        async with P.lock(k):
            return await fn(c, *a, **kw)
    return wrap


def _t(ts) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M") if ts else "—"


@router.callback_query(F.data.regexp(r"^ap:v:\d+:\w+$"))
async def view(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    await _view(c, int(pid), k)


async def _view(event, pid: int, k: str, note: str | None = None):
    p, s = await ap.get(k), await P.load(k)
    if not p:
        return await say(event, "Пресета нет.", kb([("⬅️ Пресеты", f"ads:pr:{pid}")]))
    if s and s.get("pid") != int(pid):  # открыт из другого (нового) профиля Ads — работаем через него
        s["pid"] = int(pid)
        if not s.get("on") and "Профиль Ads удалён" in (s.get("log") or [[0, ""]])[-1][1]:
            s["on"] = True
        await P.save(k, s)
    if s and not s["ads"] and s.get("mode") != "budget":  # ничего не создалось — можно начать заново
        last = "\n".join(h(x[1]) for x in s.get("log", [])[-6:])
        await db.set_setting(P.key(k), None)
        note = ((note + "\n\n") if note else "") + "Прошлый запуск не создал ни одного объявления:\n" + last
        s = None
    if not s:
        n = sum(len(g["bots"]) for g in p["groups"])
        return await show(event, (f"{note}\n\n" if note else "") +
                          f"🤖 <b>Автопилот · {h(p['name'])}</b>\n\n"
                          f"1. <b>Разведка</b>: каждый из {n} ботов — своё объявление и своя метка Bedolaga, маленький бюджет.\n"
                          "2. Цена: старт с CPM 0.10; нет показов на 1, 3, 5, 10, 15… минуте — +0.10, пока не пойдут.\n"
                          "Каждые 10 мин — показы, клики, траты, регистрации по каждому боту.\n"
                          "3. Через выбранное время (1–24 ч) бот раскладывает ботов: 💚 дешёвые (1000 показов ≤ 1), 💛 средние (≤ 3), "
                          "❤️ дорогие; невыгодных (потратил > 3 без регистраций или регистрация вдвое дороже средней) — убирает.\n"
                          "4. Хороших собирает в <b>пачки по 10</b> со своим CPM и одинаковым бюджетом, разведку выключает "
                          "(остаток денег возвращается на аккаунт).\n"
                          "5. Плохие пачки распускает и собирает заново, недостающих берёт из резерва.\n"
                          "6. 8 текстов объявлений: раз в сутки худшие объявления получают лучший текст.\n\n"
                          "Все цифры — в «⚙️ Правила», их можно поменять и до запуска.",
                          kb([("🔬 Запустить разведку", f"ap:go:{pid}:{k}", "success")],
                             [("⬅️ К пресету", f"ads:pv:{pid}:{k}")]))
    sm = P.summary(s)
    cur = await _cur(pid)
    rows = [("Состояние", ("▶️ работает" if s.get("on") else "⏸ на паузе") + f" · {P.MODES.get(s.get('mode', 'full'))}"
             + f" · этап: {sm['stage']}"),
            ("Разведка", f"{sm['scouts']} объявл."), ("Пачки", f"{sm['packs']} объявл."),
            ("Потрачено", money(sm["spent"], cur)), ("Показы / клики", f"{sm['views']} / {sm['clicks']}"),
            ("Регистрации", str(sm["regs"]) + (f" · {money(sm['cpr'], cur)}/рег" if sm["cpr"] else "")),
            ("Покупки (Bedolaga)", f"{sm['paid']}" + (f" · {money(sm['cpp'], cur)}/покупку" if sm["cpp"] else "")
             + (f" · доход {sm['revenue']:,.0f} ₽".replace(",", " ") if sm["revenue"] else "")),
            ("Разведка", f"с 0.10: нет показов +{P.cfg(s, 'cpm_step'):g} раз в {P.cfg(s, 'every_min'):g} мин; "
                         f"{P.cfg(s, 'scout_views'):g} пок. — цена найдена"),
            ("Пачки", f"по {P.cfg(s, 'pack_min'):g} ботов · цена раз в {_dur(P.cfg(s, 'pack_check_min'))}: "
                      f"нет показов +{P.cfg(s, 'cpm_step'):g}, есть −{P.cfg(s, 'pack_down'):g}"),
            ("Проверка", f"каждые {P.cfg(s, 'interval_min'):g} мин · последняя {_t(s.get('last_tick'))} UTC")]
    if True:
        w = P.wave_info(s)
        try:
            have = money((await client(await prof(pid)).me()).get("remaining_budget"), cur)
        except Exception:  # noqa: BLE001
            have = "?"
        rows.insert(1, ("Волны", f"волна {w['wave']} из ~{w['waves']} · проверено {w['checked']} из {w['total']} · "
                                 f"свободно {have}" + (" · ⏸ жду пополнения" if w["wait_money"] else "")
                                 + (f" · 💤 в АФК {w['afk']}" if w.get("afk") else "")))
    rt = s.get("rate") or {}
    if rt.get("rub"):
        rows.append(("Курс TON", f"{rt['rub']:.1f} ₽" + (f" · ${rt['usd']:.2f}" if rt.get("usd") else "")
                     + f" · {rt.get('src')} · {_t(rt.get('t'))}"))
        if sm.get("spent_rub"):
            from ..tonrate import roi as _roi
            r = _roi(sm["spent"], sm["revenue"], rt["rub"])
            rows.append(("Окупаемость", f"траты {r['spent_rub']:,.0f} ₽ · доход {sm['revenue']:,.0f} ₽ · "
                                        f"{'+' if r['profit'] >= 0 else ''}{r['profit']:,.0f} ₽ ({r['roi']:+.0f}%)".replace(",", " ")))
    classes = {}
    for b in s["bots"].values():
        if b.get("cls") and b.get("bad", 0) < 2:
            classes[b["cls"]] = classes.get(b["cls"], 0) + 1
    if classes:
        rows.append(("Классы", ", ".join(f"{P.CLS[c]}: {n}" for c, n in classes.items())))
    bad = sum(1 for b in s["bots"].values() if b.get("bad", 0) >= 2 and not b.get("cool_until") and not b.get("removed"))
    cool = sum(1 for b in s["bots"].values() if b.get("cool_until"))
    if bad or cool:
        rows.append(("Выбыли", f"{bad}" + (f" · 🧊 в холде {cool}" if cool else "")))
    i = f"{pid}:{k}"
    await show(event, "", kb(
        [("⏸ Выключить" if s.get("on") else "▶️ Включить", f"ap:on:{i}"),
         ((f"🌊 Волна: {P.cfg(s, 'wave_size'):g} ботов" if P.cfg(s, "wave_size") else "🌊 Волна: на все деньги"),
          f"ap:ws:{i}")],
        [("📊 Пачки", f"ap:pk:{i}"), ("🔬 Разведка", f"ap:ads:{i}")],
        [("💲 Цены ботов", f"ap:prc:{i}")],
        [("✍️ Тексты", f"ap:tx:{i}"), ("📜 Лог решений", f"ap:log:{i}")],
        [("📅 Разведка в день: " + (f"{P.cfg(s, 'daily_scout_ton'):g} TON" if P.cfg(s, "daily_scout_ton") else
                                    f"{P.cfg(s, 'daily_scout'):g}%" if P.cfg(s, "daily_scout") else "без лимита"), f"ap:dp:{i}"),
         ("⚙️ Настройки разведки", f"ap:ss:{i}")],
        [(f"📦 Пачка: {P.cfg(s, 'pack_min'):g} ботов · {P.cfg(s, 'pack_budget'):g} TON · "
          + (f"{P.cfg(s, 'daily_pack'):g}%/день" if P.cfg(s, "daily_pack") else "без лимита"), f"ap:pbg:{i}")],
        [("📬 Куда слать: " + dest.label(await dest.get("ads")), "dst:ads:ap"), ("💱 Курс TON", f"ap:fx:{i}")],
        [("✏️ Название", f"ap:rn:{i}"), ("🤖 Боты автопилота", f"ads:pb:{pid}:{k}:0")],
        [("🗑 Удалить / пересоздать", f"ap:del:{i}", "danger")],
        [("⬅️ К пресету", f"ads:pv:{pid}:{k}")]),
        card=Card(f"🤖 Автопилот · {p['name']}", rows, note=note))


# ---- запуск разведки
@router.callback_query(F.data.startswith("ap:go:"))
async def go(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "ap_start", ctx={"pid": int(pid), "k": k})


@form("ap_start", "🔬 Разведка", [
    Field("bd", "Куда ведёт кнопка? Бот Bedolaga — на каждого бота своя метка, чтобы видеть регистрации:", "choice",
          choices=_bd_choices),
    Field("url", "Ссылка (t.me/… или сайт):", when=lambda v: v.get("bd") == "url"),
    Field("budget", "Бюджет разведки на <b>каждого</b> бота, TON (минимум Telegram — <code>1</code>):", "num",
          optional=True, default=1),
    Field("wave", "Сколько ботов в одной волне разведки? (например <code>10</code>)", "num", optional=True, default=10),
    Field("daily", "Дневной лимит разведки, % от бюджета (0–100). 1 TON и 40% → тратит до 0.40, потом решение "
                   "по боту, остаток — на аккаунт:", "num", optional=True, default=40),
    Field("start", "Запуск после модерации:", "choice", choices=[("▶️ Сразу", "run"), ("⏸ На паузе (проверю сам)", "pause")]),
])
async def start_done(event, values, ctx):
    pid, k = ctx["pid"], ctx["k"]
    p = await ap.get(k)
    bots = [{"u": b["u"], "cpm": p["tiers"].get(g["tier"])} for g in p["groups"] for b in g["bots"]]
    cur = await _cur(pid)
    values["mode"], values["cpm"] = "budget", P.MIN_CPM  # один режим — волнами; CPM всегда с 0.10
    budget_mode = True
    if float(values["budget"]) < P.MIN_BUDGET:
        values["budget"] = P.MIN_BUDGET
    if 0 < float(values["budget"]) < P.MIN_BUDGET or float(values.get("cpm") or 0.1) < P.MIN_CPM:
        return await say(event, "❌ Бюджет объявления — 0 или от 1 (меньше Telegram не даёт положить), "
                                "CPM — от 0.10.", kb([("🔁 Заново", f"ap:go:{pid}:{k}")]))
    total = float(values["budget"]) * len(bots)
    try:
        have = float((await client(await prof(pid)).me()).get("remaining_budget") or 0)
    except Exception:  # noqa: BLE001
        have = None
    if budget_mode:
        await state_put(event.from_user.id, {"pid": pid, "k": k, "values": values, "bots": bots})
        per = float(values["budget"])
        n = min(int((have or 0) // per), int(float(values.get("wave") or 10)))
        waves = -(-len(bots) // n) if n else "?"
        return await show(event, f"🌊 <b>Автопилот: {len(bots)} ботов волнами</b>\n\n"
                                 f"Свободно на аккаунте: <b>{money(have, cur)}</b> → волна из <b>{min(n, len(bots))}</b> ботов "
                                 f"по {money(per, cur)}, всего волн ≈ {waves}.\n"
                                 "Каждый бот — своё объявление и своя кампания в Bedolaga. CPM с 0.10: нет показов — +0.10 "
                                 "раз в 5 мин (30+ мин — +0.50), пошли — −0.10, пропали — назад и держим. Класс по цене: "
                                 "до 2 → 💚 бюджетный, 2–3 → 💛 средний, от 3 → ❤️ богатый. Потратил дневной % или набрал "
                                 f"{P.DEFAULTS['scout_views']} показов — разведка в hold, остаток на аккаунт. Кликов почти "
                                 "нет — накрутка, бот в холд на сутки. 10 проверенных одного класса — пачка со своей кампанией.\n"
                                 "Тексты — из тарифов твоего Bedolaga."
                                 + ("\n\n⚠️ Сейчас денег меньше чем на одного бота — запущу, как пополнишь." if n < 1 else ""),
                          kb([("✅ Запустить", f"ap:go!:{pid}:{k}", "success")], [("✖️ Отмена", f"ap:v:{pid}:{k}")]))
    if have is not None and total > have:
        return await say(event, f"⛔️ На аккаунте Ads свободно <b>{money(have, cur)}</b>, а разведке нужно "
                                f"<b>{money(total, cur)}</b> ({len(bots)} × {money(values['budget'], cur)}).\n\n"
                                "Пополни аккаунт в ads.telegram.org или запусти с бюджетом <code>0</code> — объявления "
                                "создадутся без денег, на модерацию уйдут, когда положишь бюджет.",
                         kb([("🔁 Заново", f"ap:go:{pid}:{k}")], [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))
    await state_put(event.from_user.id, {"pid": pid, "k": k, "values": values, "bots": bots})
    await show(event, f"🔬 <b>Разведка: {len(bots)} объявлений</b>\n\n"
                      f"Бюджет: {money(values['budget'], cur)} × {len(bots)} = <b>{money(total, cur)}</b> с баланса аккаунта.\n"
                      f"CPM: старт {values.get('cpm') or 0.1:g}, +{P.DEFAULTS['cpm_step']:g} на 1, 3, 5, 10, 15… мин без показов "
                      f"(потолок {P.DEFAULTS['cpm_max']:g}).\n"
                      "Создание займёт пару минут (проверка каждого бота в Ads).",
               kb([("✅ Запустить", f"ap:go!:{pid}:{k}", "success")], [("✖️ Отмена", f"ap:v:{pid}:{k}")]))


_PEND: dict[int, dict] = {}


async def state_put(uid: int, d: dict) -> None:
    _PEND[uid] = d


@router.callback_query(F.data.startswith("ap:go!:"))
async def go_confirm(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    job = _PEND.pop(c.from_user.id, None)
    if not job:
        return await c.answer("Начни заново", show_alert=True)
    v = job["values"]
    s = P.new_state(int(pid), k, int(v["bd"]) if v["bd"] != "url" else None)
    await c.answer("Создаю…")
    await show(c, "⏳ Собираю тексты из тарифов и создаю объявления — пару минут…", None)
    await _launch(s, client(await prof(int(pid))), v, job["bots"])
    await P.save(k, s)
    await _view(c, int(pid), k, note="\n".join(x[1] for x in s["log"][-12:]))


async def _launch(s: dict, cl, v: dict, bots: list[dict]) -> None:
    """Запуск автопилота по ответам формы (их же берёт «Удалить всё и пересоздать»)."""
    s["start_values"] = dict(v)
    s["mode"] = "budget"
    if v.get("wave"):
        s["cfg"]["wave_size"] = max(1, int(float(v["wave"])))
    if v.get("daily") is not None and str(v.get("daily")) != "":
        s["cfg"]["daily_scout"] = max(0.0, min(100.0, float(v["daily"])))
    s["url"] = (v.get("url") or "").strip()
    s["cfg"]["scout_budget"] = float(v["budget"])
    s["cfg"]["scout_cpm"] = P.MIN_CPM  # всегда с минимума
    s["cfg_v"] = 3
    if s.get("bd") and not s.get("_texts_done"):
        s["_texts_done"] = True
        try:
            await P.tariff_texts(s)
        except Exception as e:  # noqa: BLE001
            P.note(s, f"⚠️ тарифы Bedolaga не прочитал ({e}) — тексты общие")
    try:
        if True:
            s["queue"] = [b["u"] for b in bots]
            s["total_bots"] = len(s["queue"])
            if v.get("afk") == "1":
                await P.create_parked(s, cl, bots)
            await P.budget_step(s, cl)
        else:
            await P.start_scout(s, cl, bots, v.get("start") == "pause")
    except Exception as e:  # noqa: BLE001
        P.note(s, f"❌ {e}")
    s["last_tick"] = time.time()


@router.callback_query(F.data.startswith("ap:rb:"))
@locked
async def rebuild(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) < 5:
        return await show(c, "🗑 <b>Удалить всё и пересоздать?</b>\n\n"
                             "• все объявления автопилота — пауза, деньги на аккаунт, из Ads сотрутся через 10+ минут\n"
                             "• все его кампании в Bedolaga — удалю\n"
                             "• потом запущу пресет заново с теми же настройками (режим, пресет цены, бюджет)",
                          kb([("🗑 Да, удалить и пересоздать", f"ap:rb:{pid}:{k}:y", "danger")],
                             [("🗑 Только удалить", f"ap:rb:{pid}:{k}:d")], [("✖️ Нет", f"ap:v:{pid}:{k}")]))
    s = await P.load(k)
    await c.answer("Удаляю…")
    await show(c, "⏳ Удаляю объявления и кампании…", None)
    cl = client(await prof(int(pid)))
    s = await P.wipe(s, cl)
    if parts[4] == "y":
        await _relaunch(s, cl, k)
    else:
        s["on"] = False
    await P.save(k, s)
    await _view(c, int(pid), k, note="\n".join(x[1] for x in s["log"][-10:]))


async def _relaunch(s: dict, cl, k: str) -> None:
    """Запуск заново с текущими настройками (волна, лимиты, классы — как сейчас стоят)."""
    v = s.get("start_values") or {"budget": P.cfg(s, "scout_budget"), "bd": str(s.get("bd") or "url"), "url": s.get("url")}
    v = {x: y for x, y in v.items() if x not in ("preset", "warmup", "wave", "daily", "afk")}
    v["mode"] = "budget"
    p = await ap.get(k)
    bots = [{"u": b["u"], "cpm": p["tiers"].get(g["tier"])} for g in p["groups"] for b in g["bots"]
            if b["u"].lower() not in {x.lower() for x in p.get("banned") or []}]
    await _launch(s, cl, v, bots)


@router.callback_query(F.data.startswith("ap:pbg:"))
@locked
async def pack_budget(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 5:
        what, v = parts[4], parts[5]
        if what == "b" and v == "own":
            return await start_form(c, state, "ap_pbown", ctx={"pid": int(pid), "k": k})
        if what == "d" and v == "own":
            return await start_form(c, state, "ap_dpown", ctx={"pid": int(pid), "k": k, "what": "pack"})
        if what == "t":
            return await start_form(c, state, "ap_ptime", ctx={"pid": int(pid), "k": k, "what": v})
        if what == "n" and v == "own":
            return await start_form(c, state, "ap_psize", ctx={"pid": int(pid), "k": k})
        if what == "cb":  # экран бюджета одного класса
            return await _class_budget(c, s, pid, k, v)
        if what.startswith("cb_") and v == "own":
            return await start_form(c, state, "ap_cbown", ctx={"pid": int(pid), "k": k, "c": what[3:]})
        if what.startswith("cb_"):
            s["cfg"][f"pack_budget_{what[3:]}"] = float(v) or None
            P.note(s, f"📦 Бюджет пачек {P.CLS[what[3:]]}: " + (f"{float(v):g} TON" if float(v) else "как общий"))
        elif what == "a":
            s["cfg"]["pack_autotop"] = 0 if P.cfg(s, "pack_autotop") else 1
            P.note(s, "🔄 Автопополнение пачек: " + ("вкл" if s["cfg"]["pack_autotop"] else "выкл"))
        elif what == "n":
            s["cfg"]["pack_min"] = s["cfg"]["pack_size"] = int(v)
            P.note(s, f"📦 Пачка собирается из {v} ботов одного класса")
        elif what == "b":
            s["cfg"]["pack_budget"] = float(v)
        else:
            await _set_daily(s, client(await prof(int(pid))), "pack", float(v))
        await P.save(k, s)
    b, d, n = P.cfg(s, "pack_budget"), P.cfg(s, "daily_pack"), int(P.cfg(s, "pack_min"))
    auto = P.cfg(s, "pack_autotop")
    per = {c_: P.class_budget(s, c_) for c_ in P.CLS}
    await show(c, f"📦 <b>Пачка</b> — собирается, когда наберётся <b>{n}</b> проверенных ботов одного класса. "
                  "Как соберётся — пришлю уведомление.\n\n"
                  "Бюджет новой пачки по классам:\n"
                  + "\n".join(f"{P.CLS[c_]} — <b>{v_:g} TON</b>" + ("" if s["cfg"].get(f"pack_budget_{c_}") else " (общий)")
                               for c_, v_ in per.items())
                  + f"\nВ день — <b>{(f'{d:g}%' if d else 'без лимита')}</b> от бюджета пачки.\n"
                  f"🔄 Автопополнение: <b>{'вкл' if auto else 'выкл'}</b> — кончается бюджет (меньше 20%), докидываю до "
                  "бюджета её класса.\n\n"
                  "Не хватило денег при создании — дам сколько есть и доложу до бюджета класса, как появятся. "
                  "Пополнить вручную — в кабинете Ads или «💰 Пополнить» в карточке пачки: бот увидит и пересчитает "
                  "дневной лимит.",
               kb([(f"{P.CLS[c_].split()[0]} {v_:g} TON", f"ap:pbg:{pid}:{k}:cb:{c_}") for c_, v_ in per.items()],
                  [(f"Общий (по умолчанию): {b:g} TON", f"ap:pbg:{pid}:{k}:b:own"),
                   (("✅ Автопополнение" if auto else "⬜ Автопополнение"), f"ap:pbg:{pid}:{k}:a:x")],
                  [((("✅ " if d == x else "") + (f"{x}%/день" if x else "без лимита")), f"ap:pbg:{pid}:{k}:d:{x}")
                   for x in (0, 20, 30)],
                  [((("✅ " if d == x else "") + f"{x}%/день"), f"ap:pbg:{pid}:{k}:d:{x}") for x in (40, 50)]
                  + [(("✅ " if d not in (0, 20, 30, 40, 50) else "") + "✏️ Своё"
                      + (f" ({d:g}%)" if d not in (0, 20, 30, 40, 50) else ""), f"ap:pbg:{pid}:{k}:d:own")],
                  [((("✅ " if n == x else "") + f"{x} ботов"), f"ap:pbg:{pid}:{k}:n:{x}") for x in (5, 6, 8, 10)]
                  + [(("✅ " if n not in (5, 6, 8, 10) else "") + "✏️ Своё"
                      + (f" ({n:g})" if n not in (5, 6, 8, 10) else ""), f"ap:pbg:{pid}:{k}:n:own")],
                  [(f"🏷 Классы пачек: 💚 до {P.cfg(s, 'b_cheap'):g} · ❤️ от {P.cfg(s, 'b_mid'):g}", f"ap:cls:{pid}:{k}")],
                  [(f"🕵️ Накрутка в пачках: раз в {_dur(P.cfg(s, 'pack_farm_h') * 60) if P.cfg(s, 'pack_farm_h') else 'выкл'}"
                    f" · {P.cfg(s, 'pack_farm_views'):g}+ пок.", f"ap:pbg:{pid}:{k}:t:pf")],
                  [(f"⏱ Цена пачки: раз в {_dur(P.cfg(s, 'pack_check_min'))}", f"ap:pbg:{pid}:{k}:t:pc"),
                   (f"🔁 Перепроверка: {_dur(P.cfg(s, 'pack_recheck_h') * 60) if P.cfg(s, 'pack_recheck_h') else 'выкл'}",
                    f"ap:pbg:{pid}:{k}:t:rc")],
                  [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


async def _class_budget(c, s: dict, pid, k, cl_: str):
    cur = s["cfg"].get(f"pack_budget_{cl_}")
    opts = [1, 3, 5, 10, 20]
    await show(c, f"📦 <b>Бюджет новой пачки {P.CLS[cl_]}</b>\nСейчас: <b>{P.class_budget(s, cl_):g} TON</b>"
                  + ("" if cur else " (общий)") + "\nС автопополнением — до этой же суммы, когда бюджет кончается.",
               kb([((("✅ " if cur == x else "") + f"{x:g} TON"), f"ap:pbg:{pid}:{k}:cb_{cl_}:{x}") for x in opts[:3]],
                  [((("✅ " if cur == x else "") + f"{x:g} TON"), f"ap:pbg:{pid}:{k}:cb_{cl_}:{x}") for x in opts[3:]]
                  + [(("✅ " if cur and cur not in opts else "") + "✏️ Своё" + (f" ({cur:g})" if cur and cur not in opts else ""),
                      f"ap:pbg:{pid}:{k}:cb_{cl_}:own")],
                  [(("✅ " if not cur else "") + "Как общий", f"ap:pbg:{pid}:{k}:cb_{cl_}:0")],
                  [("⬅️ Пачка", f"ap:pbg:{pid}:{k}")]))


@form("ap_cbown", "📦 Бюджет класса", [Field("v", "Сколько TON на новую пачку этого класса? (от 1)", "num")])
async def class_budget_own(event, values, ctx):
    v = float(values["v"])
    back = kb([("⬅️ Пачка", f"ap:pbg:{ctx['pid']}:{ctx['k']}")])
    if v < P.MIN_BUDGET:
        return await say(event, "❌ Минимум Telegram — 1 TON.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        s["cfg"][f"pack_budget_{ctx['c']}"] = v
        P.note(s, f"📦 Бюджет пачек {P.CLS[ctx['c']]}: {v:g} TON")
        await P.save(ctx["k"], s)
    await say(event, f"✅ Пачки {P.CLS[ctx['c']]} — по {v:g} TON.", back)


def _cls_text(s: dict) -> str:
    lo, hi = P.cfg(s, "b_cheap"), P.cfg(s, "b_mid")
    pool: dict[str, int] = {}
    for b in s["bots"].values():
        if b.get("cls") and b.get("bad", 0) < 2:
            pool[b["cls"]] = pool.get(b["cls"], 0) + 1
    return ("🏷 <b>Классы пачек</b> — по цене (CPM), при которой у бота пошли показы\n\n"
            f"💚 бюджетные — до <b>{lo:g}</b> TON ({pool.get('cheap', 0)} ботов)\n"
            f"💛 средние — дороже {lo:g}, но меньше <b>{hi:g}</b> TON ({pool.get('mid', 0)} ботов)\n"
            f"❤️ богатые — от {hi:g} TON и выше ({pool.get('exp', 0)} ботов)\n\n"
            "Пачка собирается из 10 ботов одного класса. Поменяешь границы — проверенные боты, которые ещё ждут "
            "пачку, сразу пересортируются. Уже собранные пачки не трогаю.")


@router.callback_query(F.data.startswith("ap:cls:"))
async def classes(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) > 4:
        return await start_form(c, state, "ap_cls", ctx={"pid": int(pid), "k": k, "what": parts[4]})
    s = await P.load(k)
    await show(c, _cls_text(s), kb([(f"💚 Бюджетные до: {P.cfg(s, 'b_cheap'):g}", f"ap:cls:{pid}:{k}:b_cheap")],
                                   [(f"❤️ Богатые от: {P.cfg(s, 'b_mid'):g}", f"ap:cls:{pid}:{k}:b_mid")],
                                   [("⬅️ Пачка", f"ap:pbg:{pid}:{k}")]))


@form("ap_cls", "🏷 Граница класса", [Field("v", "Цена CPM в TON (например <code>1</code> или <code>4</code>):", "num")])
async def classes_done(event, values, ctx):
    v = float(values["v"])
    back = kb([("🏷 Классы", f"ap:cls:{ctx['pid']}:{ctx['k']}")])
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        lo, hi = P.cfg(s, "b_cheap"), P.cfg(s, "b_mid")
        lo, hi = (v, hi) if ctx["what"] == "b_cheap" else (lo, v)
        if not 0 < lo < hi:
            return await say(event, f"❌ Бюджетные ({lo:g}) должны быть дешевле богатых ({hi:g}).", back)
        s["cfg"]["b_cheap"], s["cfg"]["b_mid"] = lo, hi
        moved = P.reclassify(s)
        P.note(s, f"🏷 Классы: 💚 до {lo:g}, 💛 меньше {hi:g}, ❤️ от {hi:g}" + (f" — пересортировал {moved} ботов" if moved else ""))
        await P.save(ctx["k"], s)
    await say(event, _cls_text(s) + (f"\n\n✅ Пересортировал ботов: {moved}" if moved else ""), back)


def _dur(minutes: float) -> str:
    m = float(minutes)
    return f"{m / 60:g} ч" if m >= 60 and m % 60 == 0 else f"{m:g} мин"


def _parse_dur(txt: str) -> float | None:
    """«30», «30м», «30 мин» → 30; «2ч», «2 часа», «1.5h» → 90. Возвращает минуты."""
    import re as _re
    m = _re.match(r"\s*([\d.,]+)\s*([a-zа-яё]*)", (txt or "").lower())
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return v * 60 if m.group(2).startswith(("ч", "h")) else v


@form("ap_ptime", "⏱ Как часто", [Field("v", "Как часто? Минуты или часы: <code>5</code>, <code>30 мин</code>, "
                                             "<code>2 ч</code>. <code>0</code> — выключить (кроме цены пачки).")])
async def pack_time(event, values, ctx):
    v = _parse_dur(values["v"])
    back = kb([("⬅️ Настройки разведки", f"ap:ss:{ctx['pid']}:{ctx['k']}")] if ctx["what"] == "rs" else
              [("⬅️ Пачка", f"ap:pbg:{ctx['pid']}:{ctx['k']}")])
    if v is None or (ctx["what"] == "pc" and v < 1):
        return await say(event, "❌ Не понял. Пример: <code>10</code>, <code>30 мин</code>, <code>2 ч</code>.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        if ctx["what"] == "rs":
            s["cfg"]["rescout_h"] = v / 60
            msg = (f"🔁 Повторная разведка раз в {_dur(v)} (тех, кто не в пачке)" if v else "🔁 Повторная разведка выключена")
        elif ctx["what"] == "pf":
            s["cfg"]["pack_farm_h"] = v / 60
            msg = (f"🕵️ Пачки на накрутку — раз в {_dur(v)}: за это время {P.cfg(s, 'pack_farm_views'):g}+ показов и "
                   f"переходов ≤{P.cfg(s, 'farm_clicks'):g} — проверяю её ботов по одному" if v
                   else "🕵️ Проверка пачек на накрутку выключена")
        elif ctx["what"] == "pc":
            s["cfg"]["pack_check_min"] = v
            msg = f"⏱ Цена пачек — проверка раз в {_dur(v)}: нет показов — CPM +{P.cfg(s, 'cpm_step'):g}, " \
                  f"пошли — пробую −{P.cfg(s, 'pack_down'):g}, встали после снижения — назад"
        else:
            s["cfg"]["pack_recheck_h"] = v / 60
            msg = (f"🔁 Ботов из пачек перепроверяю раз в {_dur(v)}: подорожал — перейдёт в свой класс" if v
                   else "🔁 Перепроверка ботов в пачках выключена")
        P.note(s, msg)
        await P.save(ctx["k"], s)
    await say(event, "✅ " + msg, back)


@form("ap_farm", "🕵️ Правило накрутки", [
    Field("views", "Сколько показов набрать, чтобы судить? (например <code>1000</code>)", "int"),
    Field("clicks", "Переходов не больше скольких — значит накрутка? (например <code>0</code>)", "int"),
])
async def farm_rule(event, values, ctx):
    back = kb([("⬅️ Настройки разведки", f"ap:ss:{ctx['pid']}:{ctx['k']}")])
    v, c_ = int(values["views"]), int(values["clicks"])
    if v < 1 or c_ < 0:
        return await say(event, "❌ Показов — от 1, переходов — от 0.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        s["cfg"]["farm_views"] = s["cfg"]["pack_farm_views"] = v
        s["cfg"]["farm_clicks"] = c_
        msg = f"🕵️ Накрутка: {v} показов и переходов не больше {c_}"
        P.note(s, msg)
        await P.save(ctx["k"], s)
    await say(event, "✅ " + msg, back)


@form("ap_psize", "📦 Размер пачки", [Field("v", "Из скольких ботов собирать пачку? (от 2 до 50)", "num")])
async def pack_size_own(event, values, ctx):
    v = int(float(values["v"]))
    back = kb([("⬅️ Пачка", f"ap:pbg:{ctx['pid']}:{ctx['k']}")])
    if not 2 <= v <= 50:
        return await say(event, "❌ Нужно число от 2 до 50.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        s["cfg"]["pack_min"] = s["cfg"]["pack_size"] = v
        P.note(s, f"📦 Пачка собирается из {v} ботов одного класса")
        await P.save(ctx["k"], s)
    await say(event, f"✅ Пачка будет собираться из {v} ботов одного класса.", back)


@form("ap_pbown", "📦 Бюджет пачки", [Field("v", "Сколько TON выделять на новую пачку (минимум 1):", "num")])
async def pack_budget_own(event, values, ctx):
    s = await P.load(ctx["k"])
    s["cfg"]["pack_budget"] = max(P.MIN_BUDGET, float(values["v"]))
    await P.save(ctx["k"], s)
    await say(event, f"✅ Новые пачки — по {s['cfg']['pack_budget']:g} TON.",
              kb([("⬅️ Автопилот", f"ap:v:{ctx['pid']}:{ctx['k']}")]))


@router.callback_query(F.data.startswith("ap:tu:"))
async def pack_topup(c: CallbackQuery, state: FSMContext):
    _, _, pid, k, aid = c.data.split(":")
    await start_form(c, state, "ap_topup", ctx={"pid": int(pid), "k": k, "aid": aid})


@form("ap_topup", "💰 Пополнить пачку", [Field("v", "Сколько TON добавить в эту пачку?", "num")])
async def pack_topup_done(event, values, ctx):
    s = await P.load(ctx["k"])
    back = kb([("⬅️ К пачке", f"ap:c:{ctx['pid']}:{ctx['k']}:{ctx['aid']}")])
    v = float(values["v"])
    cl = client(await prof(ctx["pid"]))
    try:
        await cl.ad_budget(int(ctx["aid"]), v, True)
    except Exception as e:  # noqa: BLE001
        return await say(event, f"❌ Ads: <code>{h(e)}</code>", back)
    a = s["ads"][ctx["aid"]]
    a["budget"] = round((a.get("budget") or 0) + v, 2)
    a["remaining"] = (a.get("remaining") or 0) + v
    lim = await P.apply_daily(s, cl, ctx["aid"]) if 0 < P.daily_pct(s, a) < 100 else None
    P.note(s, f"💰 {a['name']}: +{v:g} TON" + (f", дневной лимит {lim:g}" if lim else ""))
    await P.save(ctx["k"], s)
    await say(event, f"✅ Пополнил на {v:g} TON." + (f" Дневной лимит пересчитан: {lim:g} TON." if lim else ""), back)


@router.callback_query(F.data.startswith("ap:ws:"))
@locked
async def wave_size(c: CallbackQuery, state: FSMContext = None):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) > 4 and parts[4] == "own":
        return await start_form(c, state, "ap_wave", ctx={"pid": int(pid), "k": k})
    s = await P.load(k)
    if len(parts) > 4:
        await c.answer("Проверяю волну…")
        msg = await _apply_wave(s, int(pid), int(parts[4]))
        await P.save(k, s)
        return await _view(c, int(pid), k, note=msg)
    cur = int(P.cfg(s, "wave_size"))
    opts = [5, 10, 15, 20, 30, 50, 75]
    await show(c, "🌊 <b>Сколько ботов проверять за одну волну?</b>\nКаждому — своё объявление с бюджетом "
                  f"{P.cfg(s, 'scout_budget'):g} TON. Следующая волна — когда эта закончится.\n\n"
                  "«💰 На все деньги» — сколько TON на балансе, столько ботов сразу: 100 TON и 100 ботов → все 100; "
                  "50 TON → первые 50, остальные — когда разведка вернёт деньги.",
               kb([((("✅ " if cur == x else "") + str(x)), f"ap:ws:{pid}:{k}:{x}") for x in opts[:4]],
                  [((("✅ " if cur == x else "") + str(x)), f"ap:ws:{pid}:{k}:{x}") for x in opts[4:]]
                  + [(("✅ " if cur and cur not in opts else "") + "✏️ Своё" + (f" ({cur})" if cur and cur not in opts else ""),
                      f"ap:ws:{pid}:{k}:own")],
                  [(("✅ " if not cur else "") + "💰 На все деньги", f"ap:ws:{pid}:{k}:0")],
                  [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


async def _apply_wave(s: dict, pid: int, n: int) -> str:
    s["cfg"]["wave_size"] = n
    P.note(s, f"🌊 Волна разведки: {n or 'на все деньги'}")
    msg = f"🌊 Волна: {n} ботов за раз" if n else "🌊 Волна: на все деньги"
    try:
        cl = client(await prof(pid))
        d = await P.dedupe(s, cl)  # сначала убрать дубли, потом считать, сколько добрать
        if s.get("on"):  # больше, чем сейчас идёт — добрать сразу
            msg = await P.grow_wave(s, cl)
        msg += "\n" + d
    except Exception as e:  # noqa: BLE001
        msg += f"\n⚠️ {h(e)}"
    return msg


@form("ap_wave", "🌊 Своя волна", [Field("v", "Сколько ботов в одной волне? (от 1)", "int")])
async def wave_own(event, values, ctx):
    n = int(values["v"])
    back = kb([("⬅️ Автопилот", f"ap:v:{ctx['pid']}:{ctx['k']}")])
    if n < 1:
        return await say(event, "❌ Нужно число от 1.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        msg = await _apply_wave(s, ctx["pid"], n)
        await P.save(ctx["k"], s)
    await say(event, "✅ " + msg, back)


@router.callback_query(F.data.startswith("ap:rn:"))
async def rename(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "ap_rename", ctx={"pid": int(pid), "k": k})


@form("ap_rename", "✏️ Название", [Field("name", "Новое название автопилота (пресета):")])
async def rename_done(event, values, ctx):
    p = await ap.get(ctx["k"])
    old, p["name"] = p["name"], values["name"].strip()[:60] or p["name"]
    await ap.save(ctx["k"], p)
    await say(event, f"✅ «{h(old)}» → «{h(p['name'])}»", kb([("⬅️ Автопилот", f"ap:v:{ctx['pid']}:{ctx['k']}")]))


@router.callback_query(F.data.startswith("ap:del:"))
async def del_menu(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    i = f"{pid}:{k}"
    await show(c, "🗑 <b>Удалить / пересоздать</b>\n\nВсё удаляется через hold: сначала пауза и деньги на аккаунт, "
                  "через 10+ минут объявление стирается из Ads (раньше Telegram не даёт). Кампании Bedolaga — тоже.\n\n"
                  "Пачку отдельно — в «📊 Пачки» → пачка. Бота — в «🤖 Боты пресета».",
               kb([("🧹 Убрать дубли", f"ap:dd:{i}"), ("🔁 Пересоздать разведку", f"ap:dx:{i}:sr")],
                  [("📉 Удалить статистику", f"ap:dx:{i}:st")],
                  [("🗑 Удалить всё в Ads (без Bedolaga)", f"ap:dx:{i}:pn", "danger")],
                  [("💣 Удалить всё в Ads + Bedolaga", f"ap:dx:{i}:pa", "danger")],
                  [("🔁 Удалить всё в Ads + Bedolaga и пересоздать", f"ap:dx:{i}:pr", "danger")],
                  [("⬅️ Автопилот", f"ap:v:{i}")]))


_DX = {"sr": ("🔁 Пересоздать разведку?", "Текущие объявления разведки — в hold и удаление, их боты — снова в очередь, "
                                           "новая волна запустится сразу (CPM с 0.10)."),
       "st": ("📉 Удалить статистику?", "Обнулю показы, клики, траты, регистрации и доход у всех объявлений, ботов и "
                                        "текстов автопилота и очищу лог. Объявления, пачки, классы и найденные цены "
                                        "остаются. Окупаемость начнёт считаться заново."),
       "pn": ("🗑 Удалить всё в Ads?", "<b>Все</b> объявления аккаунта Ads — даже которые бот не знает — в hold (пауза, "
                                        "деньги на аккаунт), через 10+ минут удалю. Кампании в Bedolaga <b>оставлю</b> "
                                        "со статистикой. Автопилот — на паузу."),
       "pr": ("🔁 Удалить всё и начать заново?", "<b>Все</b> объявления аккаунта Ads — в hold и удаление, их кампании в "
                                                "Bedolaga — удалю, статистику автопилота — с нуля. Потом сразу запущу "
                                                "разведку заново по текущим настройкам: найдёт цены и соберёт пачки."),
       "pa": ("💣 Удалить ВСЁ?", "<b>Все</b> объявления аккаунта Ads — даже которые бот не знает — в hold (пауза, деньги на "
                                 "аккаунт), через 10+ минут удалю. Их кампании в Bedolaga — удалю. Автопилот — на паузу.")}


@router.callback_query(F.data.startswith("ap:dx:"))
@locked
async def del_do(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k, what = parts[2], parts[3], parts[4]
    if len(parts) < 6:
        t, d = _DX[what]
        return await show(c, f"<b>{t}</b>\n\n{d}", kb([("✅ Да", f"ap:dx:{pid}:{k}:{what}:y", "danger")],
                                                      [("✖️ Нет", f"ap:del:{pid}:{k}")]))
    s = await P.load(k)
    await c.answer("Делаю…")
    await show(c, "⏳ Ставлю в hold…", None)
    cl = client(await prof(int(pid)))
    try:
        if what in ("pa", "pn"):
            msg = await P.purge_all(s, cl, with_bd=what == "pa")
        elif what == "pr":
            msg = await P.purge_all(s, cl, with_bd=True)
            s = P.fresh_from(s)
            await _relaunch(s, cl, k)
            msg += "\n🔁 Разведка запущена заново: " + (s["log"][-1][1] if s.get("log") else "")
        elif what == "st":
            msg = P.reset_stats(s)
        else:
            msg = await P.drop_scouts(s, cl, what == "sr")
    except Exception as e:  # noqa: BLE001
        msg = f"❌ {e}"
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg)


@router.callback_query(F.data.startswith("ap:bl:"))
async def bot_list(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    page = int(parts[4]) if len(parts) > 4 else 0
    s = await P.load(k)
    p = await ap.get(k) or {}
    us = [u for u in dict.fromkeys(P.preset_bots(p) + list(s["bots"])) if not s["bots"].get(u, {}).get("removed")]
    chunk = us[page * 30:(page + 1) * 30]
    rows = [[(f"@{u}", f"ap:xb:{pid}:{k}:{u}") for u in chunk[j:j + 2]] for j in range(0, len(chunk), 2)]
    nav = ([("◀️", f"ap:bl:{pid}:{k}:{page - 1}")] if page else []) + \
          ([("▶️", f"ap:bl:{pid}:{k}:{page + 1}")] if len(us) > (page + 1) * 30 else [])
    if nav:
        rows.append(nav)
    rows.append([("⬅️ Назад", f"ap:del:{pid}:{k}")])
    await show(c, f"🚫 <b>Какого бота убрать?</b> ({len(us)})\nЕго разведка — в hold и удаление, из пачки — убираю из "
                  "таргета, в очередь больше не попадёт.", kb(*rows))


@router.callback_query(F.data.startswith("ap:xb:"))
@locked
async def bot_drop(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k, u = parts[2], parts[3], parts[4]
    if len(parts) < 6:
        return await show(c, f"🚫 Убрать <b>@{h(u)}</b> из автопилота совсем?",
                          kb([("🚫 Убрать", f"ap:xb:{pid}:{k}:{u}:y", "danger")], [("✖️ Нет", f"ap:bl:{pid}:{k}")]))
    s = await P.load(k)
    msg = await P.drop_bot(s, client(await prof(int(pid))), u)
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg)


@router.callback_query(F.data.startswith("ap:xp:"))
@locked
async def pack_drop(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k, aid, what = parts[2], parts[3], parts[4], parts[5]
    if len(parts) < 7:
        t = ("🔁 Пересоздать пачку? Старое объявление и кампания — в hold и удаление, боты сразу в новую пачку "
             "(новое объявление и своя кампания Bedolaga)." if what == "r" else
             "🗑 Удалить пачку? Объявление — в hold и удаление, боты вернутся в пул и войдут в следующую пачку.")
        return await show(c, t, kb([("✅ Да", f"ap:xp:{pid}:{k}:{aid}:{what}:y", "danger")],
                                   [("✖️ Нет", f"ap:c:{pid}:{k}:{aid}")]))
    s = await P.load(k)
    await c.answer("Делаю…")
    msg = await P.drop_pack(s, client(await prof(int(pid))), aid, what == "r")
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg)


@router.callback_query(F.data.startswith("ap:pk:"))
async def packs(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    cur = await _cur(int(pid))
    rate = (s.get("rate") or {}).get("rub")
    lines = []
    for aid, a in sorted(s["ads"].items(), key=lambda x: -x[1].get("created", 0)):
        if a.get("kind") != "pack" or (a.get("state") == "gone" and not a["s"].get("spent")):
            continue
        st = a["s"]
        state = {"live": "▶️", "retiring": "⏹", "gone": "🗑", "parked": "💤"}.get(a.get("state"), "")
        ctr = f"{st.get('clicks', 0) * 100 / st['views']:.1f}%" if st.get("views") else "—"
        roi = ""
        if rate and st.get("spent"):
            r = (st.get("revenue") or 0) / (st["spent"] * rate) * 100 - 100
            roi = f" · окуп. {r:+.0f}%"
        lines.append(f"{state} <b>{h(a['name'])}</b> · {len(a['bots'])} ботов · CPM {a.get('cpm', 0):g}\n"
                     f"   💸 {money(st.get('spent', 0), cur)} · 👁 {st.get('views', 0)} · клики {st.get('clicks', 0)} ({ctr}) · "
                     f"👤 {st.get('regs', 0)} · 💳 {st.get('paid', 0)}"
                     + (f" · {st.get('revenue', 0):,.0f} ₽".replace(",", " ") if st.get("revenue") else "") + roi)
    waiting = {}
    for b in s["bots"].values():
        if b.get("cls") and b.get("bad", 0) < 2 and not b.get("pack"):
            waiting[b["cls"]] = waiting.get(b["cls"], 0) + 1
    head = "📊 <b>Пачки</b> — статистика по кампаниям (разведка сюда не входит)\n\n"
    tail = ("\n\n⏳ Ждут пачку: " + ", ".join(f"{P.CLS[c_]} {n}" for c_, n in waiting.items())) if waiting else ""
    btns = [[(f"📦 {a['name']}"[:40], f"ap:c:{pid}:{k}:{aid}")] for aid, a in P.live(s, "pack")][:15]
    btns.append([("🏷 Классы", f"ap:cls:{pid}:{k}"), ("⬅️ Автопилот", f"ap:v:{pid}:{k}")])
    await show(c, head + ("\n\n".join(lines[:15]) or "Пачек пока нет — бот соберёт, когда наберётся "+f"{P.cfg(s, 'pack_min'):g}"+" проверенных ботов одного класса.") + tail,
               kb(*btns))


# ---- управление
@router.callback_query(F.data.startswith("ap:on:"))
@locked
async def toggle(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    s["on"] = not s.get("on")
    P.note(s, "▶️ автопилот включён" if s["on"] else "⏸ автопилот на паузе")
    await P.save(k, s)
    await _view(c, int(pid), k)


@router.callback_query(F.data.startswith("ap:now:"))
async def now(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    await c.answer("Проверяю…")
    lines = await P.tick(s, client(await prof(int(pid))))
    await P.save(k, s)
    await _view(c, int(pid), k, note="\n".join(lines[-15:]) or "Решений нет — всё в норме или ещё рано (разведка зреет).")


@router.callback_query(F.data.startswith("ap:stop:"))
async def stop(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) < 5:
        return await show(c, "⛔️ <b>Остановить автопилот и выключить все его объявления?</b>\n"
                             "Остаток бюджета вернётся на аккаунт, объявления удалятся через 10+ минут. "
                             "Кампании в Bedolaga останутся (там история регистраций).",
                          kb([("⛔️ Остановить всё", f"ap:stop:{pid}:{k}:y", "danger")], [("✖️ Нет", f"ap:v:{pid}:{k}")]))
    s = await P.load(k)
    await c.answer("Выключаю…")
    msg = await P.stop_all(s, client(await prof(int(pid))))
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg + "\nУдаление идёт само, даже когда автопилот на паузе.")


@router.callback_query(F.data.startswith("ap:dd:"))
@locked
async def dedupe(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) < 5:
        return await show(c, "🧹 <b>Убрать дубли?</b>\nСверю объявления в Ads по названиям. Где одинаковые — оставлю одно "
                             "(с бо́льшими показами), остальные выключу: деньги вернутся на аккаунт, удалятся через 10+ минут.",
                          kb([("🧹 Убрать", f"ap:dd:{pid}:{k}:y", "danger")], [("✖️ Нет", f"ap:v:{pid}:{k}")]))
    s = await P.load(k)
    await c.answer("Ищу дубли…")
    msg = await P.dedupe(s, client(await prof(int(pid))))
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg)


@router.callback_query(F.data.startswith("ap:ads:"))
async def ads_list(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    page = int(parts[4]) if len(parts) > 4 else 0
    s = await P.load(k)
    if not page:
        try:  # сверка с кабинетом: удалённые в Ads — убрать из списка, незнакомые — подхватить
            await P.sync(s, client(await prof(int(pid))))
            await P.save(k, s)
        except Exception:  # noqa: BLE001
            pass
    cur = await _cur(int(pid))
    rate = (s.get("rate") or {}).get("rub")
    # по каждому боту — последнее объявление разведки (живое первым)
    rank = {"live": 0, "parked": 1, "retiring": 2, "gone": 3}
    best: dict[str, tuple[str, dict]] = {}
    for aid, a in s["ads"].items():
        if a["kind"] != "scout" or not a["bots"]:
            continue
        u = a["bots"][0]
        old = best.get(u)
        if not old or (rank.get(a.get("state"), 9), -a.get("created", 0)) < (rank.get(old[1].get("state"), 9), -old[1].get("created", 0)):
            best[u] = (aid, a)
    items = sorted(best.items(), key=lambda x: (rank.get(x[1][1].get("state"), 9), x[0]))
    per = 12
    chunk = items[page * per:(page + 1) * per]
    st_icon = {"live": "▶️", "parked": "💤", "retiring": "⏹", "gone": "🗑"}
    lines, btns = [], []
    for u, (aid, a) in chunk:
        st, b = a["s"], s["bots"].get(u, {})
        v, cl_ = st.get("views", 0), st.get("clicks", 0)
        ctr = f"{cl_ * 100 / v:.2f}%" if v else "—"
        status = ("🧊 холд" if b.get("cool_until") else "🚫 выбыл" if b.get("bad", 0) >= 2
                  else P.CLS.get(b.get("cls"), "") if b.get("cls") else "")
        roi = ""
        if rate and st.get("spent"):
            roi = f" · окуп. {(st.get('revenue') or 0) / (st['spent'] * rate) * 100 - 100:+.0f}%"
        found = a.get("found") or b.get("found")
        lim = a.get("daily")
        lines.append(
            f"{st_icon.get(a.get('state'), '')} <b>@{h(u)}</b> #{aid} {status}\n"
            f"   CPM сейчас {a.get('cpm', 0):g}" + (f" · цена найдена {found:g}" if found else " · цена ищется")
            + (" 🔒" if a.get("locked") else "") + (f" · лимит/день {lim:g}" if lim else "") + "\n"
            f"   👁 {v} · 👆 {cl_} (CTR {ctr}) · 💸 {money(st.get('spent', 0), cur)}"
            + (f" из {a['budget']:g}" if a.get("budget") else "") + "\n"
            f"   👤 рег. {st.get('regs', 0)} · 💳 покупок {st.get('paid', 0)}"
            + (f" · {st.get('revenue', 0):,.0f} ₽".replace(",", " ") if st.get("revenue") else "") + roi)
        btns.append((f"@{u}"[:28], f"ap:c:{pid}:{k}:{aid}"))
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    nav = ([("◀️", f"ap:ads:{pid}:{k}:{page - 1}")] if page else []) + \
          ([("▶️", f"ap:ads:{pid}:{k}:{page + 1}")] if len(items) > (page + 1) * per else [])
    if nav:
        rows.append(nav)
    rows.append([("⚙️ Настройки разведки", f"ap:ss:{pid}:{k}"), ("⬅️ Автопилот", f"ap:v:{pid}:{k}")])
    live_n = sum(1 for _, (_, a) in items if a.get("state") == "live")
    await show(c, f"🔬 <b>Разведка</b> — ботов {len(items)}, идёт сейчас {live_n}"
                  + (f" · стр. {page + 1}/{-(-len(items) // per)}" if len(items) > per else "") + "\n"
                  "▶️ идёт · 💤 ждёт волну · ⏹ закончена (удаляется) · 🗑 удалена\n\n"
                  + ("\n\n".join(lines) or "Пока пусто — разведка начнётся со следующей волной."), kb(*rows))


@router.callback_query(F.data.startswith("ap:ss:"))
@locked
async def scout_settings(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 5:
        what, v = parts[4], parts[5]
        if what == "v" and v == "own":
            return await start_form(c, state, "ap_sviews", ctx={"pid": int(pid), "k": k})
        if what == "fr":
            return await start_form(c, state, "ap_farm", ctx={"pid": int(pid), "k": k})
        if what == "f":
            s["cfg"]["farm"] = 0 if P.cfg(s, "farm") else 1
            P.note(s, "🕵️ Проверка накрутки по кликам: " + ("включена" if s["cfg"]["farm"] else "выключена"))
        elif what == "s":
            s["cfg"]["cpm_step"] = float(v)
            P.note(s, f"🪜 Шаг подъёма CPM: +{v}")
        elif what == "v":
            s["cfg"]["scout_views"] = int(v)
            P.note(s, f"🔬 Бот идёт в пачку после {v} показов")
        await P.save(k, s)
    farm, sv, step = P.cfg(s, "farm"), int(P.cfg(s, "scout_views")), P.cfg(s, "cpm_step")
    opts = [1, 50, 100, 200, 400]
    ton = P.cfg(s, "daily_scout_ton")
    day = f"{ton:g} TON" if ton else (f"{P.cfg(s, 'daily_scout'):g}% бюджета" if P.cfg(s, "daily_scout") else "без лимита")
    await show(c, "⚙️ <b>Настройки разведки</b>\n\n"
                  f"Каждому боту — минимум: бюджет {P.MIN_BUDGET:g} TON, CPM {P.MIN_CPM:g}, в день — {day}.\n\n"
                  f"• <b>В пачку после {sv} показов</b> — как только у бота пошли показы и набралось столько, "
                  "цена считается найденной: разведка встаёт в hold, остаток на аккаунт, бот ждёт пачку своего класса. "
                  "(Или раньше — если потратил свой дневной %.)\n"
                  f"• <b>Шаг CPM: +{step:g}</b> — старт всегда 0.10; нет показов — всем поднимаю на шаг раз в "
                  f"{P.cfg(s, 'every_min'):g} мин; показы пошли — цена найдена, дальше не поднимаю.\n"
                  f"• <b>Пачка — из {P.cfg(s, 'pack_min'):g} ботов</b> одного класса: набралось — собираю пачку, "
                  "остальным цена растёт дальше.\n"
                  f"• <b>Повторная разведка: {(_dur(P.cfg(s, 'rescout_h') * 60) if P.cfg(s, 'rescout_h') else 'выкл')}</b> — "
                  "когда разведка прошла всех, раз в этот срок проверяю заново тех, кто не в пачке: поменялась цена — "
                  "бот уйдёт в пачку нового класса.\n"
                  f"• <b>Накрутка: {P.cfg(s, 'farm_views'):g} показов и переходов не больше {P.cfg(s, 'farm_clicks'):g}</b>. "
                  "Этим правилом проверяю ботов из подозрительных пачек (всегда); в обычной разведке — "
                  f"{'✅ тоже' if farm else '⬜ нет'} (там бот выходит после первых показов, правилу не на чем сработать).\n\n"
                  "<i>Разведка только узнаёт цену бота и тратит минимум — доход приносят пачки.</i>",
               kb([((("✅ " if sv == x else "") + f"{x} пок."), f"ap:ss:{pid}:{k}:v:{x}") for x in opts[:3]],
                  [((("✅ " if sv == x else "") + f"{x} пок."), f"ap:ss:{pid}:{k}:v:{x}") for x in opts[3:]]
                  + [(("✅ " if sv not in opts else "") + "✏️ Своё" + (f" ({sv})" if sv not in opts else ""),
                      f"ap:ss:{pid}:{k}:v:own")],
                  [((("✅ " if abs(step - x) < 1e-9 else "") + f"шаг +{x:g}"), f"ap:ss:{pid}:{k}:s:{x}")
                   for x in (0.05, 0.1, 0.5)],
                  [(f"📅 В день: {day}", f"ap:dp:{pid}:{k}"), (f"📦 Пачка: {P.cfg(s, 'pack_min'):g} ботов", f"ap:pbg:{pid}:{k}")],
                  [(f"🔁 Повторная разведка: {(_dur(P.cfg(s, 'rescout_h') * 60) if P.cfg(s, 'rescout_h') else 'выкл')}",
                    f"ap:pbg:{pid}:{k}:t:rs")],
                  [(f"🕵️ Накрутка: {P.cfg(s, 'farm_views'):g} пок. / ≤{P.cfg(s, 'farm_clicks'):g} перех.", f"ap:ss:{pid}:{k}:fr:x"),
                   (("✅ В разведке" if farm else "⬜ В разведке"), f"ap:ss:{pid}:{k}:f:x")],
                  [("🔬 Разведка", f"ap:ads:{pid}:{k}"), ("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


@form("ap_sviews", "🔬 Порог показов", [Field("v", "После скольких показов бот идёт в пачку? (от 1)", "num")])
async def scout_views_own(event, values, ctx):
    v = int(float(values["v"]))
    back = kb([("⬅️ Настройки разведки", f"ap:ss:{ctx['pid']}:{ctx['k']}")])
    if v < 1:
        return await say(event, "❌ Нужно число от 1.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        s["cfg"]["scout_views"] = v
        P.note(s, f"🔬 Бот идёт в пачку после {v} показов")
        await P.save(ctx["k"], s)
    await say(event, f"✅ Бот идёт в пачку после {v} показов.", back)


@router.callback_query(F.data.startswith("ap:log:"))
async def log_view(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    lines = [f"<code>{_t(t)}</code> {h(x)}" for t, x in s.get("log", [])[-40:]]
    await show(c, "📜 <b>Лог решений</b> (UTC)\n\n" + ("\n".join(lines) or "пусто"),
               kb([("🔄 Обновить", f"ap:log:{pid}:{k}"), ("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


# ---- правила
@router.callback_query(F.data.startswith("ap:cfg:"))
async def cfg_view(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    rows = [[(f"{lab}: {P.cfg(s, n):g}", f"ap:wu:{pid}:{k}" if n == "warmup_h" else f"ap:ce:{pid}:{k}:{n}")]
            for n, (lab, _, _) in P.LABELS.items()]
    auto = P.cfg(s, "autodelete")
    rows.append([(("✅" if auto else "⬜") + " Автоудаление невыгодных и пересборка", f"ap:ad:{pid}:{k}")])
    rows.append([("↩️ Стандартные правила", f"ap:cr:{pid}:{k}"), ("⬅️ Автопилот", f"ap:v:{pid}:{k}")])
    await show(c, "⚙️ <b>Правила автопилота</b>\nДеньги — в валюте аккаунта. Нажми на строку, чтобы поменять.", kb(*rows))


@router.callback_query(F.data.startswith(("ap:ad:", "ap:cr:")))
async def cfg_toggle(c: CallbackQuery):
    act, pid, k = c.data.split(":")[1:4]
    s = await P.load(k)
    if act == "ad":
        s["cfg"]["autodelete"] = 0 if P.cfg(s, "autodelete") else 1
    else:
        keep = {x: s["cfg"].get(x) for x in ("scout_budget", "scout_cpm")}
        s["cfg"] = {**P.DEFAULTS, **{x: v for x, v in keep.items() if v}}
    await P.save(k, s)
    await cfg_view(c)


@router.callback_query(F.data.startswith("ap:ce:"))
async def cfg_edit(c: CallbackQuery, state: FSMContext):
    _, _, pid, k, n = c.data.split(":")
    await start_form(c, state, "ap_cfg", ctx={"pid": int(pid), "k": k, "n": n})


@form("ap_cfg", "⚙️ Правило", [Field("v", "Новое значение (число):", "num")])
async def cfg_done(event, values, ctx):
    s = await P.load(ctx["k"])
    lab, lo, hi = P.LABELS[ctx["n"]]
    v = float(values["v"])
    if not lo <= v <= hi:
        return await say(event, f"❌ Нужно от {lo:g} до {hi:g}.", kb([("⬅️ Правила", f"ap:cfg:{ctx['pid']}:{ctx['k']}")]))
    s["cfg"][ctx["n"]] = v
    P.note(s, f"⚙️ {lab}: {v:g}")
    await P.save(ctx["k"], s)
    await say(event, f"✅ {h(lab)}: {v:g}", kb([("⬅️ Правила", f"ap:cfg:{ctx['pid']}:{ctx['k']}")]))


# ---- тексты
@router.callback_query(F.data.startswith("ap:tx:"))
async def texts(c: CallbackQuery):
    await _texts(c, c.data.split(":"))


async def _texts(c: CallbackQuery, parts: list[str]):
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 4:  # вкл/выкл текста
        tid = int(parts[4])
        for t in s["texts"]:
            if t["id"] == tid:
                t["on"] = not t.get("on", True)
        if not any(t.get("on", True) for t in s["texts"]):
            s["texts"][0]["on"] = True
        await P.save(k, s)
    best = P.best_text(s)
    lines = []
    for t in s["texts"]:
        st = f"👁 {t['views']} · 👆 {t['clicks']} · 👤 {t['regs']} · 💸 {t['spent']:.2f}"
        lines.append(f"{'🏆' if t['id'] == best else ('✅' if t.get('on', True) else '⬜')} <b>№{t['id'] + 1}</b>"
                     f"{' 💳' if t.get('src') == 'tariff' else ''}"
                     f"{({'cheap': ' 💚', 'mid': ' 💛', 'exp': ' ❤️'}).get(t.get('cls'), '')} "
                     f"{h(t['text'])}\n   {st}")
    rows = [[((("✅" if t.get("on", True) else "⬜") + f" №{t['id'] + 1}"), f"ap:tx:{pid}:{k}:{t['id']}") for t in s["texts"][i:i + 4]]
            for i in range(0, len(s["texts"]), 4)]
    used = {a.get("text") for a in s["ads"].values() if a.get("state") in ("live", "retiring")}
    junk = [t for t in s["texts"] if not t.get("on", True) and t["id"] not in used]
    if junk:
        rows.append([(f"🗑 Удалить выключенные ⬜ ({len(junk)})", f"ap:td:{pid}:{k}", "danger")])
    rows += [[("🔄 Пересобрать тексты из тарифов", f"ap:tt:{pid}:{k}")],
             [("🚫 Правила текстов", f"ap:tr:{pid}:{k}")],
             [("➕ Добавить свой текст", f"ap:ta:{pid}:{k}")], [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]]
    await show(c, "✍️ <b>Тексты объявлений</b>\n🏆 — сейчас лучше всех приводит людей. ⬜ — выключен "
                  "(не ставится в новые объявления). 💚/💛/❤️ — текст для пачек этого класса "
                  "(бюджетные — про цену, богатые — про качество), без значка — общий (разведка).\n\n" + "\n\n".join(lines), kb(*rows))


@router.callback_query(F.data.startswith("ap:td:"))
async def texts_delete(c: CallbackQuery):
    """Удалить выключенные тексты, которые не стоят ни в одном живом объявлении."""
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    used = {a.get("text") for a in s["ads"].values() if a.get("state") in ("live", "retiring")}
    junk = [t for t in s["texts"] if not t.get("on", True) and t["id"] not in used]
    if len(parts) < 5:
        busy = sum(1 for t in s["texts"] if not t.get("on", True) and t["id"] in used)
        return await show(c, f"🗑 <b>Удалить {len(junk)} выключенных текстов?</b>\nИх статистика пропадёт. "
                             + (f"Ещё {busy} выключенных стоят в живых объявлениях — их не трогаю." if busy else ""),
                          kb([("🗑 Удалить", f"ap:td:{pid}:{k}:y", "danger")], [("✖️ Нет", f"ap:tx:{pid}:{k}")]))
    if len(junk) >= len(s["texts"]):
        junk = junk[:-1]  # хотя бы один текст должен остаться
    ids = {t["id"] for t in junk}
    s["texts"] = [t for t in s["texts"] if t["id"] not in ids]
    if not any(t.get("on", True) for t in s["texts"]) and s["texts"]:
        s["texts"][0]["on"] = True
    P.note(s, f"🗑 Удалено выключенных текстов: {len(ids)}")
    await P.save(k, s)
    await c.answer(f"Удалено: {len(ids)}")
    await _texts(c, ["ap", "tx", pid, k])


@router.callback_query(F.data.startswith("ap:tt:"))
async def texts_from_tariffs(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    try:
        msg = await P.tariff_texts(s)
    except Exception as e:  # noqa: BLE001
        msg = f"❌ {e}"
    await P.save(k, s)
    await c.answer(msg[:190], show_alert=True)
    await _texts(c, ["ap", "tx", pid, k])


@router.callback_query(F.data.startswith("ap:ta:"))
async def text_add(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "ap_text", ctx={"pid": int(pid), "k": k})


@form("ap_text", "✍️ Свой текст", [Field("t", "Текст объявления — до 160 символов:", "raw")])
async def text_done(event, values, ctx):
    t = (values.get("t") or "").strip()
    if not 1 <= len(t) <= 160:
        return await say(event, f"❌ {len(t)} символов, нужно 1–160.", kb([("🔁 Ещё раз", f"ap:ta:{ctx['pid']}:{ctx['k']}")]))
    s = await P.load(ctx["k"])
    if not s:
        return await say(event, "Сначала запусти автопилот.", kb([("⬅️ Назад", f"ap:v:{ctx['pid']}:{ctx['k']}")]))
    s["texts"].append({"id": max(x["id"] for x in s["texts"]) + 1, "text": t, "spent": 0.0, "views": 0,
                       "clicks": 0, "regs": 0, "on": True})
    await P.save(ctx["k"], s)
    await say(event, "✅ Текст добавлен — пойдёт в новые объявления и в ротацию.",
              kb([("✍️ Тексты", f"ap:tx:{ctx['pid']}:{ctx['k']}")]))



# ---- синхронизация и режим
@router.callback_query(F.data.startswith("ap:sy:"))
async def sync_now(c: CallbackQuery):
    _, _, pid, k = c.data.split(":")
    s = await P.load(k)
    try:
        msg = await P.sync(s, client(await prof(int(pid))))
    except Exception as e:  # noqa: BLE001
        msg = f"❌ синхронизация: {e}"
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg)


@router.callback_query(F.data.startswith("ap:md:"))
async def mode_switch(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    new = "full" if s.get("mode") == "budget" else "budget"
    msg = await P.switch_mode(s, client(await prof(int(pid))), new)
    await P.save(k, s)
    if len(parts) > 4:  # из карточки пресета
        from .adsbulk import _view as preset_view
        return await preset_view(c, int(pid), k, note=msg)
    await _view(c, int(pid), k, note=msg)


# ---- карточка объявления автопилота: бот(ы), текст, кампания Bedolaga
@router.callback_query(F.data.startswith("ap:c:"))
async def ad_card(c: CallbackQuery):
    _, _, pid, k, aid = c.data.split(":")
    await _ad_card(c, pid, k, aid)


async def _ad_card(c: CallbackQuery, pid, k, aid):
    s = await P.load(k)
    a = s["ads"].get(aid)
    if not a:
        return await c.answer("Нет такого объявления", show_alert=True)
    cur = await _cur(int(pid))
    st = a["s"]
    rows = [("Объявление", f"#{aid} · {'пачка' if a['kind'] == 'pack' else 'разведка'}"),
            ("Боты", ", ".join("@" + u for u in a["bots"])[:300]),
            ("Состояние", {"live": "🟢 работает", "retiring": "⏹ выключается", "gone": "🗑 удалено"}.get(a.get("state"), "?")
             + (f" · {a.get('status')}" if a.get("status") else "")),
            ("CPM", f"{a['cpm']:g}" + (f" · цена бота {a['found']:g}" if a.get("found") else "") + (" 🔒" if a.get("locked") else "")),
            ("Показы / клики", f"{st.get('views', 0)} / {st.get('clicks', 0)}"),
            ("Потрачено", money(st.get("spent", 0), cur)),
            ("Регистрации", str(st.get("regs", 0))),
            ("Покупки / доход", f"{st.get('paid', 0)} / {st.get('revenue', 0):,.0f} ₽".replace(",", " ")
             + (f" · конверсия {st.get('rate', 0):g}%" if st.get("rate") else "")),
            ("Окупаемость", _roi_line(st, s)),
            ("Дневной лимит", f"{a['daily']:g}" if a.get("daily") else "нет"),
            ("Bedolaga", (f"кампания #{a['camp_id']} · ?start={a.get('param')}" if a.get("camp_id") else "—")
             + (" (удалена)" if a.get("camp_deleted") else "")),
            ("Текст", P._text(s, a["text"]) if a.get("text") is not None else "—")]
    btns = []
    if a.get("state") == "live":
        btns.append([("✍️ Сменить текст", f"ap:ct:{pid}:{k}:{aid}"), ("📅 Дневной лимит", f"ap:dl:{pid}:{k}:{aid}")])
        btns.append([("📢 В кабинете Ads", f"ads:a:{pid}:{aid}")])
    if a.get("state") == "live" and a["kind"] == "pack":
        btns.append([("💰 Пополнить пачку", f"ap:tu:{pid}:{k}:{aid}")])
    if a.get("state") in ("live", "parked"):
        if a["kind"] == "pack":
            btns.append([("🔁 Пересоздать пачку", f"ap:xp:{pid}:{k}:{aid}:r"),
                         ("🗑 Удалить пачку", f"ap:xp:{pid}:{k}:{aid}:d", "danger")])
        else:
            btns.append([("🚫 Убрать бота совсем", f"ap:xb:{pid}:{k}:{a['bots'][0]}", "danger")])
    btns.append([("⬅️ Объявления", f"ap:ads:{pid}:{k}")])
    await show(c, "", kb(*btns), card=Card(f"📢 #{aid} {a['name']}", rows))


@router.callback_query(F.data.startswith("ap:ct:"))
async def ad_text_pick(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k, aid = parts[2], parts[3], parts[4]
    s = await P.load(k)
    if len(parts) > 5:
        tid = int(parts[5])
        try:
            await client(await prof(int(pid))).edit_ad(int(aid), text=P._text(s, tid))
        except Exception as e:  # noqa: BLE001
            return await c.answer(f"Ads: {e}"[:190], show_alert=True)
        s["ads"][aid]["text"] = tid
        P.note(s, f"✍️ #{aid}: текст №{tid + 1} (вручную)")
        await P.save(k, s)
        await c.answer("Текст сменён — объявление может уйти на модерацию", show_alert=True)
        return await _ad_card(c, pid, k, aid)
    best = P.best_text(s)
    lines = [f"{'🏆' if t['id'] == best else '•'} <b>№{t['id'] + 1}</b> {h(t['text'])}" for t in s["texts"] if t.get("on", True)]
    rows = [[(f"№{t['id'] + 1}" + (" 🏆" if t["id"] == best else ""), f"ap:ct:{pid}:{k}:{aid}:{t['id']}")
             for t in [x for x in s["texts"] if x.get("on", True)][i:i + 4]]
            for i in range(0, sum(1 for x in s["texts"] if x.get("on", True)), 4)]
    rows.append([("⬅️ Назад", f"ap:c:{pid}:{k}:{aid}")])
    await show(c, f"✍️ <b>Текст для #{aid}</b>\n\n" + "\n\n".join(lines), kb(*rows))


@router.callback_query(F.data.startswith("ap:rc:"))
@locked
async def reset_cpm(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    n = sum(1 for a in s["ads"].values() if a.get("state") in ("live", "parked"))
    if len(parts) < 5:
        return await show(c, f"↩️ <b>Сбросить CPM на 0.10 у {n} объявлений?</b>\nПодбор цены начнётся заново: найденные "
                             "цены и 🔒 сбросятся, статистика показов останется. Пока цена подбирается, показов может "
                             "быть меньше.", kb([("↩️ Сбросить", f"ap:rc:{pid}:{k}:y", "danger")], [("✖️ Нет", f"ap:v:{pid}:{k}")]))
    await c.answer("Сбрасываю…")
    msg = await P.reset_cpm(s, client(await prof(int(pid))))
    await P.save(k, s)
    await _view(c, int(pid), k, note=msg)


@router.callback_query(F.data.startswith("ap:dp:"))
@locked
async def daily_pick(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 4 and parts[4] == "own":
        return await start_form(c, state, "ap_dpown", ctx={"pid": int(pid), "k": k, "what": "scout"})
    if len(parts) > 4 and parts[4] == "ton":
        return await start_form(c, state, "ap_dpton", ctx={"pid": int(pid), "k": k})
    if len(parts) > 4:
        await c.answer("Ставлю лимиты…")
        s["cfg"]["daily_scout_ton"] = 0
        msg = await _set_daily(s, client(await prof(int(pid))), "scout", float(parts[4]))
        await P.save(k, s)
        return await _view(c, int(pid), k, note=msg)
    ton = P.cfg(s, "daily_scout_ton")
    cur = -1 if ton else P.cfg(s, "daily_scout")
    opts = [0, 10, 20, 30, 40, 50]
    await show(c, "📅 <b>Разведка: сколько тратить в день</b>\nПроцент от бюджета каждого объявления разведки "
                  "(у пачек — свой, в «📦 Пачка»).\nПример: бюджет 1 TON и 20% → не больше 0.20 TON в день.\n"
                  "Своё значение для одного объявления — в его карточке «📅 Дневной лимит».",
               kb([((("✅ " if cur == x else "") + (f"{x}%" if x else "без лимита")), f"ap:dp:{pid}:{k}:{x}") for x in opts[:3]],
                  [((("✅ " if cur == x else "") + f"{x}%"), f"ap:dp:{pid}:{k}:{x}") for x in opts[3:]],
                  [(("✅ " if cur not in opts and not ton else "") + "✏️ Свой %"
                    + (f" ({cur:g}%)" if cur not in opts and not ton else ""), f"ap:dp:{pid}:{k}:own"),
                   (("✅ " if ton else "") + "✏️ Своё в TON" + (f" ({ton:g})" if ton else ""), f"ap:dp:{pid}:{k}:ton")],
                  [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


@form("ap_dpton", "📅 Разведка в день, TON", [Field("v", "Сколько TON в день может тратить каждое объявление разведки? "
                                                         "(например <code>0.2</code>; 0 — вернуться к процентам)", "num")])
async def daily_ton(event, values, ctx):
    v = max(0.0, float(values["v"]))
    back = kb([("⬅️ Автопилот", f"ap:v:{ctx['pid']}:{ctx['k']}")])
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        s["cfg"]["daily_scout_ton"] = v
        cl = client(await prof(ctx["pid"]))
        n = 0
        for aid, a in list(s["ads"].items()):
            if a.get("state") == "live" and a["kind"] == "scout" and a.get("daily_pct") is None:
                n += (await P.apply_daily(s, cl, aid)) is not None
        msg = (f"📅 Разведка: в день {v:g} TON на объявление — обновил у {n}" if v
               else "📅 Разведка: снова в процентах от бюджета")
        P.note(s, msg)
        await P.save(ctx["k"], s)
    await say(event, "✅ " + msg, back)


async def _set_daily(s: dict, cl, what: str, v: float) -> str:
    """Дневной % для разведки или пачек: запомнить и сразу пересчитать у живых объявлений этого вида."""
    v = max(0.0, min(100.0, v))
    s["cfg"]["daily_scout" if what == "scout" else "daily_pack"] = v
    n = 0
    for aid, a in list(s["ads"].items()):
        if a.get("state") == "live" and a.get("daily_pct") is None and a["kind"] == what:
            n += (await P.apply_daily(s, cl, aid)) is not None or not v
    who = "разведка" if what == "scout" else "пачки"
    msg = (f"📅 {who}: в день {v:g}% бюджета — обновил у {n} объявлений" if v else f"📅 {who}: без дневного лимита")
    P.note(s, msg)
    return msg


@form("ap_dpown", "📅 Свой процент", [Field("v", "Сколько % бюджета тратить в день? Число от 0 до 100 "
                                                 "(0 — без лимита):", "num")])
async def daily_own(event, values, ctx):
    v = float(values["v"])
    back = kb([("⬅️ Автопилот", f"ap:v:{ctx['pid']}:{ctx['k']}")])
    if not 0 <= v <= 100:
        return await say(event, "❌ Нужно число от 0 до 100.", back)
    async with P.lock(ctx["k"]):
        s = await P.load(ctx["k"])
        msg = await _set_daily(s, client(await prof(ctx["pid"])), ctx["what"], v)
        await P.save(ctx["k"], s)
    await say(event, "✅ " + msg, back)


@router.callback_query(F.data.startswith("ap:pr:"))
async def preset_pick(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 4:
        name = P.apply_preset(s, parts[4])
        await P.save(k, s)
        return await _view(c, int(pid), k, note=f"🎛 {name}")
    cur = P.preset_of(s)
    await show(c, "🎛 <b>Как часто подбирать цену</b>\n\nНет показов → CPM +0.10.\nПошли показы → CPM −0.10 шаг за шагом.\nПоказы пропали → назад на прошлую цену и стоп.\n\nВыбери, как часто это делать:",
               kb(*[[(("✅ " if cur == x else "") + lab, f"ap:pr:{pid}:{k}:{x}")] for x, (lab, _) in P.PRESETS.items()],
                  [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


@router.callback_query(F.data.startswith("ap:wu:"))
async def warmup_pick(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 4:
        s["cfg"]["warmup_h"] = float(parts[4])
        P.note(s, f"⏱ Разведка до решения: {parts[4]} ч")
        await P.save(k, s)
        return await _view(c, int(pid), k, note=f"⏱ Решение по ботам — через {parts[4]} ч разведки")
    cur = P.cfg(s, "warmup_h")
    await show(c, "⏱ <b>Сколько часов разведки до решения по боту?</b>\nСтатистика собирается по интервалу проверок, "
                  "а класс и «невыгодно» — через выбранное время.",
               kb([((("✅ " if cur == h_ else "") + f"{h_} ч"), f"ap:wu:{pid}:{k}:{h_}") for h_ in P.WARMUPS[:4]],
                  [((("✅ " if cur == h_ else "") + f"{h_} ч"), f"ap:wu:{pid}:{k}:{h_}") for h_ in P.WARMUPS[4:]],
                  [("⬅️ Автопилот", f"ap:v:{pid}:{k}")]))


def _roi_line(st: dict, s: dict) -> str:
    from ..tonrate import roi
    rate = (s.get("rate") or {}).get("rub")
    r = roi(st.get("spent", 0), st.get("revenue", 0) or 0, rate)
    if r["roi"] is None:
        return "нет данных (нет трат или курса)"
    return (f"траты {r['spent_rub']:,.0f} ₽ · доход {st.get('revenue', 0) or 0:,.0f} ₽ · "
            f"{r['roi']:+.0f}%").replace(",", " ")


@router.callback_query(F.data.startswith("ap:dl:"))
async def daily_limit(c: CallbackQuery, state: FSMContext):
    _, _, pid, k, aid = c.data.split(":")
    await start_form(c, state, "ap_daily", ctx={"pid": int(pid), "k": k, "aid": aid})


@form("ap_daily", "📅 Дневной лимит", [Field("v", "Лимит трат в день для этого объявления:\n"
                                                  "• <code>40%</code> — процент от бюджета (10 TON → 4 в день, после пополнения пересчитается)\n"
                                                  "• <code>4</code> — ровно столько TON в день\n• <code>0</code> — без лимита")])
async def daily_done(event, values, ctx):
    s = await P.load(ctx["k"])
    raw = str(values["v"]).strip().replace(",", ".")
    back = kb([("⬅️ Назад", f"ap:c:{ctx['pid']}:{ctx['k']}:{ctx['aid']}")])
    a = s["ads"][ctx["aid"]]
    cl = client(await prof(ctx["pid"]))
    try:
        if raw.endswith("%"):
            a["daily_pct"] = float(raw[:-1])
            v = await P.apply_daily(s, cl, ctx["aid"])
            txt = f"{a['daily_pct']:g}% бюджета" + (f" (сейчас {v:g} TON)" if v else "")
        else:
            v = float(raw)
            await cl.edit_ad(int(ctx["aid"]), daily_budget_limit=v or None)
            a["daily"], a["daily_pct"] = v or None, (None if v else 100)
            txt = f"{v:g} TON" if v else "без лимита"
    except ValueError:
        return await say(event, "❌ Напиши число или процент, например <code>40%</code>.", back)
    except Exception as e:  # noqa: BLE001
        return await say(event, f"❌ Ads: <code>{h(e)}</code>", back)
    P.note(s, f"📅 #{ctx['aid']}: в день — {txt}")
    await P.save(ctx["k"], s)
    await say(event, "✅ Дневной лимит сохранён.", kb([("⬅️ К объявлению", f"ap:c:{ctx['pid']}:{ctx['k']}:{ctx['aid']}")]))


# ---- курс TON
@router.callback_query(F.data.startswith("ap:fx:"))
async def fx(c: CallbackQuery):
    from .. import tonrate
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) > 4 and parts[4] == "del":
        await tonrate.set_key(None)
    r = await tonrate.get(force=True)
    has = bool(await tonrate.key())
    s = await P.load(k) if k != "-" else None
    if s:
        s["rate"] = {x: r.get(x) for x in ("usd", "rub", "src", "t", "err")}
        await P.save(k, s)
    txt = (f"💱 <b>Курс TON</b>\n\n1 TON = <b>{r['rub']:.2f} ₽</b>" if r.get("rub") else "💱 <b>Курс TON</b>\n\nкурса нет")
    if r.get("usd"):
        txt += f" · ${r['usd']:.2f}"
    txt += f"\nИсточник: {h(r.get('src'))} · {_t(r.get('t'))} UTC"
    if r.get("err"):
        txt += f"\n⚠️ {h(r['err'])}"
    txt += ("\n\n<b>Wallet P2P</b>: " + ("ключ задан — курс с P2P (медиана 5 самых дешёвых продавцов TON)." if has else
            "ключа нет — курс CoinGecko + наценка P2P. Ключ: Wallet → P2P Маркет → Мой профиль → API-ключи → "
            "«Создать API ключ».")
            + f"\nНаценка без ключа: +{await tonrate.markup():g} ₽.\n\nКурс нужен для окупаемости: траты в TON → ₽ "
              "и сравнение с доходом кампании в Bedolaga.")
    rows = [[("🔑 Ключ Wallet P2P", f"ap:fk:{pid}:{k}")] + ([("🗑 Убрать ключ", f"ap:fx:{pid}:{k}:del")] if has else []),
            [("➕ Наценка, ₽", f"ap:fm:{pid}:{k}"), ("🔄 Обновить", f"ap:fx:{pid}:{k}")],
            [("⬅️ К профилю", f"ads:p:{pid}") if k == "-" else ("⬅️ Автопилот", f"ap:v:{pid}:{k}")]]
    await show(c, txt, kb(*rows))


@router.callback_query(F.data.startswith(("ap:fk:", "ap:fm:")))
async def fx_set(c: CallbackQuery, state: FSMContext):
    act, pid, k = c.data.split(":")[1:4]
    await start_form(c, state, "ap_fxkey" if act == "fk" else "ap_fxm", ctx={"pid": int(pid), "k": k})


@form("ap_fxkey", "🔑 Wallet P2P", [Field("v", "API-ключ Wallet P2P (сообщение удалю):", secret=True)])
async def fx_key_done(event, values, ctx):
    from .. import tonrate
    await tonrate.set_key(values["v"].strip())
    r = await tonrate.get(force=True)
    ok = r.get("src") == "Wallet P2P"
    await say(event, (f"✅ Ключ работает: 1 TON = {r['rub']:.2f} ₽" if ok else
                      f"⚠️ Ключ сохранён, но P2P не ответил: {h(r.get('err') or '?')} — пока курс из запасного источника."),
              kb([("💱 Курс TON", f"ap:fx:{ctx['pid']}:{ctx['k']}")]))


@form("ap_fxm", "➕ Наценка P2P", [Field("v", "Наценка к биржевому курсу в ₽ (когда нет ключа P2P), например <code>5</code>:", "num")])
async def fx_m_done(event, values, ctx):
    await db.set_setting("ton_rub_markup", str(float(values["v"])))
    from .. import tonrate
    await tonrate.get(force=True)
    await say(event, "✅ Наценка сохранена.", kb([("💱 Курс TON", f"ap:fx:{ctx['pid']}:{ctx['k']}")]))


# ---------- 🚫 правила текстов: запрещённые слова (против правил Telegram Ads)
@router.callback_query(F.data.startswith("ap:tr:"))
async def text_rules(c: CallbackQuery, state: FSMContext):
    from .. import adtexts
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    if len(parts) > 4:
        if parts[4] in ("add", "del"):
            return await start_form(c, state, "ap_trules", ctx={"pid": int(pid), "k": k, "what": parts[4]})
        if parts[4] == "def":
            await db.set_setting("ads_text_rules", None)
    await adtexts.load_rules()
    words = adtexts.rules()
    await show(c, "🚫 <b>Правила текстов</b>\nТекст, где есть хоть одно из этих слов (без учёта регистра), бот не "
                  "использует и сам выключает — так объявления не отклоняет модерация Telegram Ads (бренды, обход "
                  "блокировок, «лучший» и т.п.).\n\n" + h(", ".join(words)) +
                  ("\n\n<i>Свои правила</i>" if adtexts.RULES is not None else "\n\n<i>Правила по умолчанию</i>"),
               kb([("➕ Добавить слова", f"ap:tr:{pid}:{k}:add"), ("➖ Убрать слова", f"ap:tr:{pid}:{k}:del")],
                  [("↩️ По умолчанию", f"ap:tr:{pid}:{k}:def")], [("⬅️ Тексты", f"ap:tx:{pid}:{k}")]))


@form("ap_trules", "🚫 Правила текстов", [Field("w", "Слова или части слов через запятую (например <code>ютуб, обход</code>):")])
async def text_rules_done(event, values, ctx):
    import json
    from .. import adtexts
    words = [x.strip().lower() for x in values["w"].split(",") if x.strip()]
    cur = adtexts.rules()
    cur = cur + [w for w in words if w not in cur] if ctx["what"] == "add" else [w for w in cur if w not in words]
    await db.set_setting("ads_text_rules", json.dumps(cur, ensure_ascii=False))
    await adtexts.load_rules()
    await say(event, f"✅ Правил: {len(cur)}. Тексты с этими словами выключатся при следующей проверке.",
              kb([("🚫 Правила текстов", f"ap:tr:{ctx['pid']}:{ctx['k']}"), ("⬅️ Тексты", f"ap:tx:{ctx['pid']}:{ctx['k']}")]))


# ---------- 💲 цены ботов: кто сколько «ест», ручная сборка пачки
def _price_line(s: dict, price: float, us: list[str]) -> str:
    free = [u for u in us if not s["bots"][u].get("pack")]
    packed = [u for u in us if s["bots"][u].get("pack")]
    cls = P.CLS[P._cls_by_found(s, price)].split()[0]
    out = f"{cls} <b>CPM {price:.2f}</b> — {len(us)}"
    if free:
        out += "\n   ⏳ " + ", ".join("@" + h(u) for u in free[:12]) + (f" и ещё {len(free) - 12}" if len(free) > 12 else "")
    if packed:
        out += f"\n   📦 в пачках: {len(packed)}"
    return out


@router.callback_query(F.data.startswith("ap:prc:"))
async def prices(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    s = await P.load(k)
    if len(parts) > 4 and parts[4] == "csv":
        import csv
        import io
        from aiogram.types import BufferedInputFile
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["бот", "цена CPM", "класс", "статус", "показы", "клики", "траты TON", "регистрации"])
        for u, b in sorted(s["bots"].items(), key=lambda x: (x[1].get("found") or 99, x[0])):
            st_ = ("в пачке " + s["ads"].get(b["pack"], {}).get("name", "") if b.get("pack") else
                   "холд" if b.get("cool_until") else "выбыл" if b.get("bad", 0) >= 2 else
                   "ждёт пачку" if b.get("cls") else "в разведке" if b.get("scout") else "")
            w.writerow(["@" + u, b.get("found") or "", P.CLS.get(b.get("cls"), ""), st_, b.get("views") or "",
                        b.get("clicks") or "", b.get("spent") or "", b.get("regs") or ""])
        await c.message.answer_document(BufferedInputFile(buf.getvalue().encode("utf-8-sig"), filename=f"bots-prices-{k}.csv"),
                                        caption="💲 Цены ботов (открывается в Excel / Google Таблицах)")
        return await c.answer()
    page = int(parts[4]) if len(parts) > 4 else 0
    groups = P.price_groups(s)
    per = 12
    chunk = groups[page * per:(page + 1) * per]
    rows = [[(f"📦 {pr:.2f} × {sum(1 for u in us if not s['bots'][u].get('pack'))}", f"ap:prm:{pid}:{k}:{pr}")
             for pr, us in chunk[j:j + 3] if sum(1 for u in us if not s["bots"][u].get("pack")) >= 2]
            for j in range(0, len(chunk), 3)]
    rows = [r for r in rows if r]
    nav = ([("◀️", f"ap:prc:{pid}:{k}:{page - 1}")] if page else []) + \
          ([("▶️", f"ap:prc:{pid}:{k}:{page + 1}")] if len(groups) > (page + 1) * per else [])
    if nav:
        rows.append(nav)
    rows.append([("📦 Из диапазона цен", f"ap:prr:{pid}:{k}"), ("📄 Таблица CSV", f"ap:prc:{pid}:{k}:csv")])
    rows.append([("⬅️ Автопилот", f"ap:v:{pid}:{k}")])
    total = sum(len(us) for _, us in groups)
    await show(c, f"💲 <b>Цены ботов</b> — CPM, при которой у бота пошли показы (шаг 0.05). Ботов с ценой: {total}\n"
                  "⏳ — ждут пачку, 📦 — уже в пачках. Кнопка «📦 цена × N» — собрать пачку из ждущих с этой ценой; "
                  "«Из диапазона» — например 1.10–1.20 вместе.\n\n"
                  + ("\n".join(_price_line(s, pr, us) for pr, us in chunk) or "Пока ни у одного бота цена не найдена."),
               kb(*rows))


@router.callback_query(F.data.startswith("ap:prm:"))
@locked
async def price_pack(c: CallbackQuery):
    parts = c.data.split(":")
    pid, k = parts[2], parts[3]
    lo = hi = float(parts[4])
    if len(parts) > 5 and parts[5] not in ("y",):
        hi = float(parts[5])
    yes = parts[-1] == "y"
    s = await P.load(k)
    us = [u for pr, g in P.price_groups(s) if lo - 1e-9 <= pr <= hi + 1e-9 for u in g if not s["bots"][u].get("pack")]
    rng = f"{lo:.2f}" if lo == hi else f"{lo:.2f}–{hi:.2f}"
    base = f"ap:prm:{pid}:{k}:{lo}" + (f":{hi}" if hi != lo else "")
    if not yes:
        if len(us) < 2:
            return await show(c, f"При CPM {rng} свободных ботов меньше двух.", kb([("⬅️ Цены", f"ap:prc:{pid}:{k}")]))
        cpm = max(float(s["bots"][u]["found"]) for u in us)
        cl_ = P._cls_by_found(s, cpm)
        return await show(c, f"📦 <b>Собрать пачку: CPM {rng}</b>\n\n{len(us)} ботов: " + ", ".join("@" + h(u) for u in us[:40])
                             + f"\n\nКласс {P.CLS[cl_]}, цена пачки {cpm:g} (по самому дорогому), бюджет "
                             f"{P.class_budget(s, cl_):g} TON, своя кампания в Bedolaga.",
                          kb([("📦 Собрать", base + ":y", "primary")], [("⬅️ Цены", f"ap:prc:{pid}:{k}")]))
    await c.answer("Собираю…")
    msg = await P.make_pack(s, client(await prof(int(pid))), us)
    await P.save(k, s)
    await show(c, msg, kb([("📊 Пачки", f"ap:pk:{pid}:{k}"), ("💲 Цены", f"ap:prc:{pid}:{k}")]))


@router.callback_query(F.data.startswith("ap:prr:"))
async def price_range(c: CallbackQuery, state: FSMContext):
    _, _, pid, k = c.data.split(":")
    await start_form(c, state, "ap_prr", ctx={"pid": pid, "k": k})


@form("ap_prr", "📦 Пачка из диапазона", [Field("r", "Диапазон цен CPM, например <code>1.1-1.2</code>:")])
async def price_range_done(event, values, ctx):
    import re as _re
    m = _re.match(r"\s*([\d.,]+)\s*[-–—]\s*([\d.,]+)", values["r"])
    back = kb([("⬅️ Цены", f"ap:prc:{ctx['pid']}:{ctx['k']}")])
    if not m:
        return await say(event, "❌ Пример: <code>1.1-1.2</code>", back)
    lo, hi = sorted(float(x.replace(",", ".")) for x in m.groups())
    await say(event, f"Диапазон {lo:.2f}–{hi:.2f}:", kb([("➡️ Показать ботов", f"ap:prm:{ctx['pid']}:{ctx['k']}:{lo}:{hi}")],
                                                       [("⬅️ Цены", f"ap:prc:{ctx['pid']}:{ctx['k']}")]))
