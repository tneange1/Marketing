"""🤖 Автопилот Telegram Ads для пресета: разведка → аналитика → пачки по 10 → чистка и пересборка.

1. Разведка: каждый бот пресета — своё объявление (и своя кампания Bedolaga) с маленьким бюджетом.
2. Каждые interval_min минут: показы, клики, траты, регистрации (Bedolaga) по каждому объявлению,
   история, вклад каждого текста.
3. Объявление «созрело» (старше warmup_h): бот классифицируется по факт. цене 1000 показов —
   дешёвый ≤ cheap, средний ≤ mid, дорогой > mid. Невыгодный: потратил > kill_spent и 0 регистраций,
   или регистрация дороже kill_ratio × средней; без показов — «не крутится».
4. Хорошие боты одного класса собираются в пачки по pack_size: CPM = макс. факт. цена пачки + 10%,
   одинаковый бюджет pack_budget, своя кампания Bedolaga, лучший текст. Их разведочные объявления
   выключаются (остаток бюджета возвращается на аккаунт) и через 10+ минут удаляются.
5. Пачки старше pack_warmup_h с плохими цифрами — выключаются, боты возвращаются в пул и собираются заново
   (бот, попавший в плохие пачки 2 раза, выбывает). Нехватка ботов — разведка ботов из резерва.
6. Ротатор: раз в rotate_h часов худшие объявления получают текст, который сейчас лучше всех приводит людей.
"""
import asyncio
import json
import logging
import math
import re
import secrets
import time

from aiogram import Bot

from . import adtexts
from . import adpresets as ap
from . import bedolaga_api as bd
from . import db
from .tgads import AdsError

log = logging.getLogger("adspilot")
TICK = 60

DEFAULTS = {
    "interval_min": 5, "warmup_h": 24, "pack_warmup_h": 12, "kill_spent": 3.0, "kill_ratio": 2.0,
    "cheap": 1.0, "mid": 3.0, "scout_budget": 1.0, "scout_cpm": 0.1, "pack_size": 10, "pack_budget": 10.0,
    "rotate_h": 24, "max_scout": 100, "autodelete": 1, "cpm_step": 0.05, "cpm_max": 5.0,
    "wave_max_h": 24, "b_cheap": 2.0, "b_mid": 3.0, "wave_views": 2000, "check_min": 10,
    "roi_kill": -80, "topup": 1, "daily_scout": 40, "daily_pack": 40, "pack_min": 10, "every_min": 5, "keep_topup": 0, "hold": 0, "outbid_step": 0.1, "big_step": 0, "big_after_min": 30, "stall_min": 30, "wave_size": 10, "cool_h": 24, "farm": 0, "farm_views": 1000, "daily_scout_ton": 0.1, "pack_check_min": 30, "pack_down": 0.05, "pack_recheck_h": 24, "farm_clicks": 0, "pack_autotop": 0, "pack_farm_h": 6, "pack_farm_views": 1000, "rescout_h": 24, "scout_spend_pct": 40, "scout_views": 1, "min_ctr": 0.3, "pack_wait_h": 1, "rechecks": 1,
}
WARMUPS = [1, 2, 3, 6, 8, 12, 16, 24]  # часы разведки на выбор
# Пресеты подбора цены: как часто смотреть показы и шагать CPM (+0.10 без показов, −0.10 пока идут, пропали — назад)
PRESETS = {
    "hold": ("🎯 Держать — раз в 5 мин +0.10 до показа, потом стоим",
             {"every_min": 5, "check_min": 30, "interval_min": 5, "cpm_step": 0.1, "hold": 1}),
    "fast": ("⚡ Быстрый — раз в 5 мин", {"every_min": 5, "check_min": 5, "interval_min": 5, "cpm_step": 0.1, "hold": 0}),
    "mid": ("🚶 Спокойный — раз в 30 мин", {"every_min": 30, "check_min": 30, "interval_min": 10, "cpm_step": 0.1, "hold": 0}),
    "slow": ("🐢 Экономный — раз в час", {"every_min": 60, "check_min": 60, "interval_min": 30, "cpm_step": 0.1, "hold": 0}),
}


def preset_of(s: dict) -> str | None:
    for k, (_, v) in PRESETS.items():
        if all(cfg(s, x) == y for x, y in v.items()):
            return k
    return None


def apply_preset(s: dict, k: str) -> str:
    s["cfg"].update(PRESETS[k][1])
    note(s, f"🎛 Пресет: {PRESETS[k][0]}")
    return PRESETS[k][0]
MIN_CPM = 0.10       # меньше Telegram Ads не принимает
MIN_BUDGET = 1.0     # бюджет объявления после пополнения — не меньше 1
LADDER = [1, 3, 5, 10, 15, 20, 30, 45, 60]  # минуты активной работы: нет показов → CPM + шаг; дальше — каждые 30 мин
LABELS = {
    "interval_min": ("Сбор аналитики, мин", 1, 1440),
    "warmup_h": ("Разведка до решения, ч", 1, 720),
    "pack_warmup_h": ("Пачка до решения, ч", 1, 720),
    "kill_spent": ("Невыгодно: потрачено без регистраций >", 0.1, 10000),
    "kill_ratio": ("Невыгодно: регистрация дороже средней в ×", 1.1, 100),
    "cheap": ("Дешёвые: 1000 показов до", 0.01, 10000),
    "mid": ("Средние: 1000 показов до", 0.01, 10000),
    "scout_budget": ("Бюджет разведки на бота (мин. 1)", 1, 10000),
    "scout_cpm": ("Стартовый CPM разведки (мин. 0.10)", 0.1, 10000),
    "cpm_step": ("Шаг подъёма CPM, если нет показов", 0.01, 100),
    "cpm_max": ("Потолок CPM разведки", 0.1, 10000),
    "pack_size": ("Ботов в пачке (максимум)", 2, 100),
    "pack_min": ("Ботов в пачке (минимум, чтобы собрать сразу)", 1, 100),
    "pack_budget": ("Бюджет пачки (мин. 1)", 1, 100000),
    "rotate_h": ("Смена текстов, раз в ч", 1, 720),
    "max_scout": ("Макс. объявлений разведки", 1, 500),
    "wave_max_h": ("Бюджетный: макс. часов на бота в волне", 1, 720),
    "wave_views": ("Бюджетный: хватит показов на бота (0 — тратить весь бюджет)", 0, 10000000),
    "b_cheap": ("💚 Бюджетные — показы при CPM до", 0.1, 10000),
    "b_mid": ("💛 Средние — показы при CPM до (выше — ❤️ богатые)", 0.1, 10000),
    "every_min": ("Подбор цены: проверка без показов, раз в мин (0 — 1,3,5,10…)", 0, 1440),
    "check_min": ("Подбор цены: проверка после первых показов, мин", 1, 1440),
    "roi_kill": ("Невыгодно: окупаемость хуже, %", -100, 0),
    "hold": ("Держать цену после первого показа (1 — да: не снижать, без новых показов — поднять)", 0, 1),
    "outbid_step": ("Держать: перебивают (30 мин без показов) — поднять CPM на (каждый раз ещё +0.05)", 0.1, 5),
    "scout_spend_pct": ("Разведка: тратить не больше, % бюджета объявления (1 TON и 40% → 0.40)", 1, 100),
    "scout_views": ("Разведка: хватит показов, чтобы решить (видно цену и клики)", 50, 100000),
    "min_ctr": ("Накрутка: меньше стольких % кликов от показов — бот накручен", 0, 100),
    "pack_wait_h": ("Пачка: ждать до 10 ботов, часов (потом хватит 6)", 0, 168),
    "rechecks": ("Невыгодная пачка: сколько раз перепроверять её ботов", 0, 5),
    "keep_topup": ("Рабочему боту из разведки докинуть, пока ждёт пачку, TON (0 — нет)", 0, 50),
    "topup": ("Пополнять окупающиеся пачки (1 — да, 0 — нет)", 0, 1),
    "daily_scout": ("Дневной лимит разведки, % бюджета (0 — без)", 0, 100),
    "daily_pack": ("Дневной лимит пачек, % бюджета (0 — без)", 0, 100),
}
CLS = {"cheap": "💚 бюджетные", "mid": "💛 средние", "exp": "❤️ богатые"}
MODES = {"full": "🌊 волнами", "budget": "🌊 волнами"}

TEXTS = [  # по правилам Telegram Ads: без брендов, намёков на обход блокировок и превосходных степеней
    "🔑 VPN прямо в боте: выбираете тариф, оплачиваете — ключ приходит в чат",
    "📱💻📺 VPN на телефон, компьютер и телевизор. Один ключ на несколько устройств",
    "🎮 VPN для игр, видео и работы. Подключение в боте за пару минут ⏱",
    "💳 Выберите тариф, получите ключ и пользуйтесь VPN. Оплата картой в рублях",
    "✨ VPN без лишних приложений: ключ и инструкция приходят прямо в бот 📩",
    "🛡 VPN с поддержкой в боте: помогут с настройкой на любом устройстве",
]


def key(k: str) -> str:
    return f"adspilot:{k}"


async def load(k: str) -> dict | None:
    raw = await db.setting(key(k))
    try:
        s = json.loads(raw) if raw else None
    except ValueError:
        return None
    if s and s.get("cfg_v", 0) < 2:  # новые умолчания: разведка экономная, бюджетные до 0.50, пачка от 6
        s.setdefault("cfg", {}).update({"keep_topup": 0, "b_cheap": max(0.5, float(s["cfg"].get("b_cheap", 0.5))),
                                        "pack_min": 6})
        s["cfg_v"] = 2
    if s and s.get("cfg_v", 0) < 4:
        s["cfg"]["scout_cpm"] = MIN_CPM  # разведка всегда с 0.10
    if s and s.get("cfg_v", 0) < 3:  # один режим (волнами), подбор цены 0.10/0.50, пачки строго по 10
        s["cfg"].update({k_: DEFAULTS[k_] for k_ in ("interval_min", "every_min", "check_min", "cpm_step", "outbid_step",
                                                      "big_step", "big_after_min", "stall_min", "b_cheap", "b_mid",
                                                      "pack_min", "pack_size", "wave_size", "hold")})
        s["mode"] = "budget"
    if s and s.get("cfg_v", 0) < 5:  # цена бота из разведки не записывалась в волнах — восстановить
        reclassify(s)
    if s and s.get("cfg_v", 0) < 6:  # разведка по минимуму: 1 показ, шаг +0.05, лимит 0.10/день, без проверки накрутки
        s["cfg"].update({"scout_views": 1, "cpm_step": 0.05, "farm": 0, "daily_scout_ton": 0.1, "big_step": 0,
                         "scout_cpm": MIN_CPM, "scout_budget": MIN_BUDGET})
        for a in s["ads"].values():
            if a["kind"] == "pack" and a.get("state") == "live":
                a.pop("locked", None)
                a["pl_mark"] = 0
    if s:
        s["cfg_v"] = max(6, s.get("cfg_v", 0))
    return s


async def save(k: str, s: dict) -> None:
    await db.set_setting(key(k), json.dumps(s, ensure_ascii=False))


def new_state(pid: int, k: str, bd_id: int | None) -> dict:
    return {"pid": pid, "k": k, "on": True, "started": time.time(), "cfg_v": 6, "mode": "budget", "bd": bd_id, "cfg": dict(DEFAULTS),
            "ads": {}, "bots": {}, "texts": [{"id": i, "text": t, "spent": 0.0, "views": 0, "clicks": 0, "regs": 0,
                                               "on": True} for i, t in enumerate(TEXTS)],
            "log": [], "hist": {}, "last_tick": 0, "last_rotate": time.time(), "pool": []}


def cfg(s: dict, name: str) -> float:
    return float(s.get("cfg", {}).get(name, DEFAULTS[name]))


def note(s: dict, line: str) -> None:
    s.setdefault("log", []).append([int(time.time()), line])
    s["log"] = s["log"][-300:]


def cls_of(s: dict, ecpm: float | None) -> str | None:
    if ecpm is None:
        return None
    return "cheap" if ecpm <= cfg(s, "cheap") else "mid" if ecpm <= cfg(s, "mid") else "exp"


def live(s: dict, kind: str | None = None) -> list[tuple[str, dict]]:
    return [(i, a) for i, a in s["ads"].items() if a.get("state") == "live" and (kind is None or a["kind"] == kind)]


def summary(s: dict) -> dict:
    sp = sum(a.get("s", {}).get("spent", 0) for a in s["ads"].values())
    vw = sum(a.get("s", {}).get("views", 0) for a in s["ads"].values())
    ck = sum(a.get("s", {}).get("clicks", 0) for a in s["ads"].values())
    rg = sum(a.get("s", {}).get("regs", 0) for a in s["ads"].values())
    pd = sum(a.get("s", {}).get("paid", 0) for a in s["ads"].values())
    rv = sum(a.get("s", {}).get("revenue", 0) for a in s["ads"].values())
    return {"spent": sp, "views": vw, "clicks": ck, "regs": rg, "cpr": sp / rg if rg else None,
            "paid": pd, "revenue": rv, "cpp": sp / pd if pd else None,
            "spent_rub": sp * (s.get("rate") or {}).get("rub") if (s.get("rate") or {}).get("rub") else None,
            "scouts": len(live(s, "scout")), "packs": len(live(s, "pack")),
            "stage": "разведка" if live(s, "scout") else ("пачки" if live(s, "pack") else "—")}


def _text(s: dict, tid: int) -> str:
    for t in s["texts"]:
        if t["id"] == tid:
            return t["text"]
    return s["texts"][0]["text"]


def best_text(s: dict, cls: str | None = None) -> int:
    """Лучший текст; cls — класс пачки: сначала тексты этого класса, потом общие."""
    on = [t for t in s["texts"] if t.get("on", True)]
    if cls:
        own = [t for t in on if t.get("cls") == cls]
        on = own or [t for t in on if not t.get("cls")] or on

    def score(t):
        sp, v = t.get("spent") or 0, t.get("views") or 0
        if t.get("revenue") and sp:
            return (4, t["revenue"] / sp)
        if t.get("paid") and sp:
            return (3, t["paid"] / sp)
        if t.get("regs") and sp:
            return (2, t["regs"] / sp)
        if v >= 1000:
            return (1, (t.get("clicks") or 0) / v)
        return (0, 0)
    return max(on, key=score)["id"] if on else 0


def _next_text(s: dict) -> int:
    """Разведка (класс ещё неизвестен) — по кругу общие тексты."""
    on = [t["id"] for t in s["texts"] if t.get("on", True) and not t.get("cls")] or \
        [t["id"] for t in s["texts"] if t.get("on", True)] or [s["texts"][0]["id"]]
    s["_ti"] = (s.get("_ti", -1) + 1) % len(on)
    return on[s["_ti"]]


async def _on_declined(s: dict, cl, aid: str, a: dict) -> None:
    """Модерация отклонила: текст выключить, объявление — в hold и удалить (его статистику не считаем),
    бота — заново: разведку в начало очереди, пачку соберу заново с другим текстом."""
    a["decl_t"] = a.get("text")
    bad = next((t for t in s["texts"] if t["id"] == a.get("text")), None)
    if bad and bad.get("on", True):
        bad["on"], bad["why"] = False, "отклонён модерацией Telegram"
        note(s, f"🚫 Текст #{bad['id']} отклонён модерацией — выключил: «{bad['text'][:70]}…»")
    if not [t for t in s["texts"] if t.get("on", True) and adtexts._ok(t["text"])]:
        note(s, f"⚠️ {a['name']}: отклонено, а других подходящих текстов нет — добавь текст в «✍️ Тексты»")
    await retire(s, cl, aid, "отклонено модерацией — пересоздаю с другим текстом")
    a["s"] = {f: 0 for f in ("spent", "views", "clicks", "regs", "paid", "revenue")}  # статистику не учитываем
    a["declined"] = True
    for u in a["bots"]:
        b = s["bots"].setdefault(u, {})
        b.pop("scout", None)
        b.pop("pack", None)
        if a["kind"] == "scout":
            s["queue"] = [u] + [x for x in s.get("queue") or [] if x != u]
    s["wave_ads"] = [x for x in s.get("wave_ads") or [] if x != aid]
    note(s, f"♻️ {a['name']}: отклонено — удаляю, " + ("бот снова в очереди разведки" if a["kind"] == "scout"
                                                         else "пачку соберу заново с другим текстом"))


def _bad_texts_off(s: dict) -> None:
    """Тексты, которые нарушают правила Telegram Ads (бренды, обход блокировок, «лучший» и т.п.), — выключить."""
    for t in s.get("texts") or []:
        if t.get("on", True) and not adtexts._ok(t["text"]):
            t["on"], t["why"] = False, "нарушает правила Telegram Ads"
            note(s, f"🚫 Текст #{t['id']} выключил — против правил Telegram Ads: «{t['text'][:70]}…»")


# ------------------------------------------------------------------ создание объявлений
async def _create(s: dict, cl, name: str, bots: list[str], cpm: float, budget: float, kind: str,
                  text_id: int, uname: str | None, paused: bool = False) -> str | None:
    b = await db.get(db.Bedolaga, s["bd"]) if s.get("bd") else None
    camp_id, param = None, None
    url = s.get("url")
    if b and uname:
        param = f"ap{s['k']}_{kind[0]}{secrets.token_hex(3)}"
        try:
            camp_id = (await bd.create_campaign(b, f"Ads · {name}", param)).get("id")
        except bd.BdError as e:
            note(s, f"❌ {name}: кампания Bedolaga — {e}")
            s["_fails"] = s.get("_fails", 0) + 1
            return None
        url = f"https://t.me/{uname}?start={param}"
    if not url:
        note(s, f"❌ {name}: нет ссылки (ни Bedolaga, ни своей)")
        return None
    cpm = max(MIN_CPM, cpm)
    if budget and budget < MIN_BUDGET:
        budget = MIN_BUDGET
    pct = cfg(s, "daily_scout" if kind == "scout" else "daily_pack")
    daily = round(budget * pct / 100, 2) if budget and 0 < pct < 100 else None  # 1 TON и 20% → 0.20
    if kind == "scout" and cfg(s, "daily_scout_ton"):  # своя сумма TON в день вместо процента
        daily = min(budget, cfg(s, "daily_scout_ton")) if budget else cfg(s, "daily_scout_ton")
    ad, err = None, None
    for _ in range(5):
        try:
            ad = await cl.create_ad(title=name[:128], promote_url=url, cpm=round(cpm, 2), placement="bot_banner",
                                    target={"type": "bots", "bot_ids": ["@" + x for x in bots]},
                                    text=_text(s, text_id), initial_budget=budget or None,
                                    daily_budget_limit=daily, is_paused=True if paused else None)
            break
        except Exception as e:  # noqa: BLE001
            err = e
            if daily and "DAILY" in str(e).upper():  # Telegram не принял лимит: пробуем 1, потом без лимита
                old, daily = daily, (MIN_BUDGET if daily < MIN_BUDGET else None)
                note(s, f"📅 {name}: Telegram не принял дневной лимит {old:g} ({e}) — ставлю "
                        + (f"{daily:g}" if daily else "без лимита"))
                continue
            if "WORDS_NOT_ALLOWED" in str(e) or "TEXT" in str(e).upper() and "INVALID" in str(e).upper():
                for t in s["texts"]:
                    if t["id"] == text_id and t.get("on", True):
                        t["on"] = False
                        note(s, f"✍️ Текст №{text_id + 1} не пропускает Ads ({e}) — выключил его")
                if not any(t.get("on", True) for t in s["texts"]):
                    break
                text_id = _next_text(s)
                continue
            break
    if not ad:
        note(s, f"❌ {name}: Ads — {err}")
        s["_fails"] = s.get("_fails", 0) + 1
        if camp_id and b:  # не оставлять пустую кампанию в Bedolaga
            try:
                await bd.delete_campaign(b, camp_id)
            except bd.BdError:
                pass
        return None
    s["_fails"] = 0
    aid = str(ad["ad_id"])
    s["ads"][aid] = {"kind": kind, "name": name, "bots": bots, "cpm": round(cpm, 2), "camp_id": camp_id,
                     "daily": daily, "budget": budget,
                     "param": param, "text": text_id, "created": time.time(), "state": "live",
                     "s": {"spent": 0.0, "views": 0, "clicks": 0, "regs": 0}}
    return aid


async def start_scout(s: dict, cl, bots: list[dict], paused: bool, budget: float | None = None) -> list[str]:
    """bots: [{"u", "cpm"}] — по объявлению на каждого. budget=0 — без денег (АФК, ждёт своей волны)."""
    bud = cfg(s, "scout_budget") if budget is None else budget
    uname = None
    if s.get("bd"):
        b = await db.get(db.Bedolaga, s["bd"])
        uname = await bd.bot_username(b)
    s["uname"] = uname
    need = bud * len(bots)
    if need > 0:
        try:
            me = await cl.me()
            have = float(me.get("remaining_budget") or 0)
        except Exception:  # noqa: BLE001
            have = None
        if have is not None and have < need:
            note(s, f"⛔️ На аккаунте Ads свободно {have:g}, а на разведку нужно {need:g} "
                    f"({len(bots)} × {cfg(s, 'scout_budget'):g}). Пополни аккаунт или поставь бюджет 0 — "
                    "тогда объявления создадутся без денег, пополнишь потом.")
            return []
    made = []
    p = await ap.get(s["k"]) or {}
    spare = [r["u"] for r in p.get("reserve") or [] if r["u"] not in s["bots"]]
    bots = list(bots)
    busy = {a["bots"][0] for a in s["ads"].values()
            if a["kind"] == "scout" and a.get("state") in ("live", "parked") and a["bots"]}
    for x in bots:
        if x["u"] in busy:  # у бота уже идёт разведка — второе объявление не создаём (без дублей)
            continue
        busy.add(x["u"])
        if bud and len(live(s, "scout")) >= cfg(s, "max_scout"):
            note(s, "⚠️ достигнут лимит объявлений разведки")
            break
        try:
            await cl.bot("@" + x["u"])
        except AdsError:
            s["bots"].setdefault(x["u"], {})["bad"] = 9
            rep = None
            while spare and not rep:
                cand = spare.pop(0)
                if cand in s["bots"]:
                    continue
                try:
                    await cl.bot("@" + cand)
                    rep = cand
                except AdsError:
                    s["bots"].setdefault(cand, {})["bad"] = 9
            note(s, f"⛔️ @{x['u']}: Ads не принимает этого бота" + (f" — заменил на @{rep} из резерва" if rep else " — пропускаю"))
            if rep:
                s["bots"].setdefault(rep, {})
                bots.append({"u": rep})
            continue
        aid = await _create(s, cl, f"🔬 @{x['u']}", [x["u"]], MIN_CPM,
                            bud, "scout", _next_text(s), uname, paused)
        if s.get("_fails", 0) >= 3:
            note(s, "⛔️ 3 ошибки подряд — остановил создание, чтобы не плодить мусор. Причина — в строках выше.")
            s["_fails"] = 0
            break
        if aid:
            s["bots"].setdefault(x["u"], {}).update({"scout": aid})
            made.append(aid)
            if s["bots"][x["u"]].get("farm_check"):  # проверка на накрутку — нужно много показов: без дневного лимита
                s["ads"][aid]["farm_check"] = True
                try:
                    await cl.edit_ad(int(aid), daily_budget_limit=None)
                    s["ads"][aid]["daily"] = None
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.sleep(0.3)
    note(s, f"🔬 Разведка: создано объявлений — {len(made)}")
    return made


# ------------------------------------------------------------------ удаление, синхронизация, режимы
async def ad_gone(s: dict, aid: str, why: str) -> None:
    """Объявления больше нет в Ads: статистика остаётся здесь, кампания в Bedolaga удаляется."""
    a = s["ads"].get(aid)
    if not a or a.get("state") == "gone":
        return
    a["state"], a["gone_at"], a["why"] = "gone", time.time(), a.get("why") or why
    if a.get("camp_id") and s.get("bd") and not a.get("camp_deleted"):
        b = await db.get(db.Bedolaga, s["bd"])
        try:
            try:
                full = (await bd.stats(b, [a["camp_id"]])).get(int(a["camp_id"])) or {}
            except bd.BdError:
                full = {"regs": (await bd.campaigns(b)).get(a["camp_id"], {}).get("registrations_count")}
            for f in ("regs", "paid", "revenue", "rate"):
                if full.get(f) is not None:
                    a["s"][f] = full[f]
            a["bd_final"] = full
            await bd.delete_campaign(b, a["camp_id"])
            a["camp_deleted"] = True
        except bd.BdError as e:
            note(s, f"⚠️ {a['name']}: кампанию Bedolaga не удалил — {e}")
            return
    note(s, f"🗑 {a['name']}: {why} — кампания Bedolaga удалена, статистика сохранена (👤 {a['s'].get('regs', 0)})")


async def on_manual_delete(pid: int, aid: int) -> None:
    """Объявление удалили кнопкой в боте (не автопилотом) — убрать и кампанию Bedolaga."""
    for k in list((await ap.all_()).keys()):
        st = await load(k)
        if st and st.get("pid") == pid and str(aid) in st["ads"]:
            await ad_gone(st, str(aid), "удалено вручную")
            await save(k, st)
        p = await ap.get(k)
        for r in (p or {}).get("runs") or []:
            if r.get("ad_id") == aid and r.get("camp_id") and not r.get("camp_deleted"):
                b = await db.get(db.Bedolaga, int((p.get("launch") or {}).get("bd") or 0) or 0)
                if b:
                    try:
                        await bd.delete_campaign(b, r["camp_id"])
                        r["camp_deleted"] = True
                        await ap.save(k, p)
                    except bd.BdError:
                        pass


async def sync(s: dict, cl) -> str:
    """Все объявления аккаунта Ads ↔ боты пресета ↔ кампании Bedolaga (по start-метке в ссылке)."""
    import re
    p = await ap.get(s["k"]) or {}
    mine = {b["u"].lower(): b["u"] for g in p.get("groups") or [] for b in g["bots"]}
    mine.update({r["u"].lower(): r["u"] for r in p.get("reserve") or []})
    mine.update({u.lower(): u for u in s["bots"]})
    ads, off = [], None
    while True:
        r = await cl.ads(offset=off, limit=100, target=True)
        ads += r.get("ads") or []
        off = r.get("next_offset")
        if not off or not r.get("ads"):
            break
    camps = {}
    if s.get("bd"):
        try:
            camps = {c["start_parameter"]: c for c in (await bd.campaigns(await db.get(db.Bedolaga, s["bd"]))).values()}
        except bd.BdError as e:
            note(s, f"⚠️ синхронизация: Bedolaga недоступен — {e}")
    seen, new, upd = set(), 0, 0
    for ad in ads:
        aid = str(ad["ad_id"])
        seen.add(aid)
        if aid in (s.get("purge") or {}):  # уже на удалении («удалить всё») — не подхватываем
            continue
        t = ad.get("target") or {}
        bots = [x.get("username") for x in t.get("bots") or [] if x.get("username")]
        ours = [mine[u.lower()] for u in bots if u.lower() in mine]
        m = re.search(r"[?&]start=([\w-]+)", ad.get("promote_url") or "")
        param = m.group(1) if m else None
        camp = camps.get(param) if param else None
        text = ad.get("text") or ""
        tid = next((x["id"] for x in s["texts"] if x["text"] == text), None)
        if tid is None and text:
            tid = max(x["id"] for x in s["texts"]) + 1
            s["texts"].append({"id": tid, "text": text, "spent": 0.0, "views": 0, "clicks": 0, "regs": 0,
                               "on": False, "src": "ads"})
        a = s["ads"].get(aid)
        if a:
            a.update({"cpm": float(ad.get("cpm") or a["cpm"]), "text": tid if tid is not None else a.get("text"),
                      "status": ad.get("status")})
            if camp and not a.get("camp_id"):
                a["camp_id"], a["param"] = camp["id"], param
            upd += 1
            continue
        if not ours:
            continue
        kind = "scout" if len(bots) == 1 else "pack"
        s["ads"][aid] = {"kind": kind, "name": ad.get("title") or ("🔬 @" + ours[0]), "bots": ours,
                         "cpm": float(ad.get("cpm") or 0), "camp_id": camp["id"] if camp else None, "param": param,
                         "text": tid, "created": float(ad.get("created_date") or time.time()), "state": "live",
                         "status": ad.get("status"), "adopted": True,
                         "s": {"spent": float(ad.get("spent_budget") or 0), "views": int(ad.get("views") or 0),
                               "clicks": int(ad.get("clicks") or 0),
                               "regs": int((camp or {}).get("registrations_count") or 0)}}
        if kind == "scout":
            s["bots"].setdefault(ours[0], {})["scout"] = aid
        new += 1
    gone = 0
    for aid, a in list(s["ads"].items()):
        if a.get("state") in ("live", "retiring", "parked") and aid not in seen:
            await ad_gone(s, aid, "нет в кабинете Ads")
            gone += 1
    msg = f"🔄 Синхронизация: объявлений в Ads {len(ads)}, привязано новых {new}, обновлено {upd}, удалённых {gone}"
    note(s, msg)
    return msg


async def dedupe(s: dict, cl) -> str:
    """Дубли по названию объявления: оставить одно (больше показов/трат, живое, старшее), остальные —
    деньги на аккаунт, пауза, удаление через 10+ минут."""
    try:
        await sync(s, cl)
    except Exception as e:  # noqa: BLE001
        if "FLOOD_WAIT" in str(e):
            _flood_note(s, str(e))
            return "⏳ Telegram попросил подождать — дубли проверю позже"
        note(s, f"⚠️ синхронизация перед чисткой дублей не удалась: {e}")
    groups: dict[str, list[str]] = {}
    for aid, a in s["ads"].items():
        if a.get("state") in ("live", "parked"):
            groups.setdefault((a.get("name") or "").strip().lower(), []).append(aid)
    removed, total = 0, 0
    for name, ids in groups.items():
        if len(ids) < 2 or not name:
            continue
        total += len(ids) - 1

        def score(x):  # оставляем «своё»: созданное ботом и привязанное к кампании Bedolaga, потом — по показам
            a = s["ads"][x]
            return (not a.get("adopted"), bool(a.get("camp_id")), a["s"].get("views", 0), a["s"].get("spent", 0),
                    a.get("state") == "live", -a.get("created", 0))
        ids.sort(key=score, reverse=True)
        keep = ids[0]
        for x in ids[1:]:
            await retire(s, cl, x, f"дубль «{s['ads'][keep]['name']}» (оставил #{keep})")
            if s["ads"][x].get("state") == "retiring":
                removed += 1
            await asyncio.sleep(0.2)
        ka = s["ads"][keep]
        for u in ka["bots"]:  # ссылки бота — на оставленное объявление
            b = s["bots"].setdefault(u, {})
            if ka["kind"] == "scout":
                b.pop("scout" if ka.get("state") == "parked" else "parked", None)
                b["parked" if ka.get("state") == "parked" else "scout"] = keep
        s["wave_ads"] = [w for w in s.get("wave_ads") or [] if s["ads"].get(w, {}).get("state") == "live"]
    left = sum(1 for a in s["ads"].values() if a.get("state") in ("live", "parked"))
    msg = (f"🧹 Дубли: нашёл {total}, выключил {removed} — удалятся сами через 10+ минут. Осталось объявлений: {left}"
           if total else f"🧹 Дублей нет. Объявлений: {left}")
    if total:
        note(s, msg)
    return msg


async def stop_all(s: dict, cl) -> str:
    """Выключить всё: сначала сверка с Ads (чтобы не пропустить незнакомые), потом живые и АФК — в удаление."""
    try:
        await sync(s, cl)
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ синхронизация перед остановкой не удалась: {e}")
    todo = [aid for aid, a in s["ads"].items() if a.get("state") in ("live", "parked")]
    for aid in todo:
        await retire(s, cl, aid, "остановка автопилота")
        await asyncio.sleep(0.2)
    bad = [aid for aid in todo if s["ads"][aid].get("state") != "retiring"]
    s["on"], s["queue"], s["wave_ads"] = False, [], []
    msg = f"⛔️ Выключено {len(todo) - len(bad)} из {len(todo)} — удалятся сами через 10+ минут"
    if bad:
        msg += "\n⚠️ Не выключились: " + ", ".join("#" + x for x in bad[:15])
    note(s, msg)
    return msg


async def wipe(s: dict, cl) -> dict:
    """Удалить всё: объявления (пауза, деньги назад, удаление через 10+ мин) и все кампании Bedolaga этого автопилота.
    Возвращает чистое состояние с теми же настройками — запуск заново делает вызывающий."""
    await stop_all(s, cl)
    b, n_bd = (await db.get(db.Bedolaga, s["bd"]) if s.get("bd") else None), 0
    if b:
        for a in s["ads"].values():
            if a.get("camp_id") and not a.get("camp_deleted"):
                try:
                    await bd.delete_campaign(b, a["camp_id"])
                    a["camp_deleted"] = True
                    n_bd += 1
                except Exception:  # noqa: BLE001
                    pass
    fresh = fresh_from(s)
    note(fresh, f"🗑 Всё удалено: объявлений {len(fresh['ads'])} (сотрутся из Ads через 10+ мин), кампаний Bedolaga {n_bd}")
    return fresh


def fresh_from(s: dict) -> dict:
    """Чистый автопилот с теми же настройками и текстами: статистика, боты, пачки — с нуля.
    Объявления «на удаление» и список «удалить всё» переезжают, чтобы их доудалить."""
    fresh = new_state(s["pid"], s["k"], s.get("bd"))
    for f in ("url", "uname", "mode", "texts", "start_values", "afk", "_texts_done", "purge"):
        if s.get(f) is not None:
            fresh[f] = s[f]
    for t in fresh["texts"]:
        t.update({f: 0 for f in ("spent", "views", "clicks", "regs", "paid", "revenue")})
    fresh["cfg"] = dict(s.get("cfg") or {})
    fresh["ads"] = {aid: a for aid, a in s["ads"].items() if a.get("state") == "retiring"}
    fresh["log"] = (s.get("log") or [])[-30:]
    return fresh


async def purge_all(s: dict, cl, with_bd: bool = True) -> str:
    """Удалить ВСЕ объявления аккаунта Ads (и незнакомые боту) + их кампании Bedolaga.
    Сначала hold: деньги назад, пауза. Удаление — само через 10+ минут (раньше Telegram не даёт)."""
    import re
    s["on"], s["queue"], s["wave_ads"] = False, [], []
    ads, off = [], None
    while True:
        r = await cl.ads(offset=off, limit=100, target=True)
        ads += r.get("ads") or []
        off = r.get("next_offset")
        if not off or not r.get("ads"):
            break
    b = await db.get(db.Bedolaga, s["bd"]) if s.get("bd") and with_bd else None
    camps = {}
    if b:
        try:
            camps = {c["start_parameter"]: c for c in (await bd.campaigns(b)).values()}
        except Exception as e:  # noqa: BLE001
            note(s, f"⚠️ Bedolaga недоступен — кампании удалю позже вручную: {e}")
    held, n_bd, fail, n_def = 0, 0, [], 0
    purge = s.setdefault("purge", {})
    for ad in ads:
        aid = str(ad["ad_id"])
        if aid in purge:
            continue
        deferred = False
        try:
            await hold(cl, aid)
            held += 1
        except Exception as e:  # noqa: BLE001
            if "FLOOD_WAIT" in str(e):  # hold доделаю в purge_tick, когда Telegram отпустит
                deferred = True
                _flood_note(s, str(e))
            elif "NOT_FOUND" not in str(e):
                fail.append(f"#{aid}: {e}")
                continue
        purge[aid] = {"t": time.time(), "name": ad.get("title") or f"#{aid}", **({"need_hold": True} if deferred else {})}
        n_def += deferred
        if aid in s["ads"]:
            s["ads"][aid].update({"state": "retiring", "retired": time.time(), "why": "удалить всё"})
            if not with_bd:
                s["ads"][aid]["camp_deleted"] = True  # кампанию в Bedolaga оставляем
        m = re.search(r"[?&]start=([\w-]+)", ad.get("promote_url") or "")
        c = camps.get(m.group(1)) if m else None
        if c and b:
            try:
                await bd.delete_campaign(b, c["id"])
                n_bd += 1
                if aid in s["ads"]:
                    s["ads"][aid]["camp_deleted"] = True
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(0.2)
    msg = (f"🗑 Удалить всё: {held} объявлений в hold (пауза, деньги на аккаунт), "
           + (f"кампаний Bedolaga удалено {n_bd}. " if with_bd else "кампании Bedolaga не трогал. ") +
           "Из Ads сотрутся сами через 10+ минут.")
    if n_def:
        msg += (f"\n⏳ Ещё {n_def} — Telegram попросил подождать (слишком много запросов): поставлю в hold и удалю "
                "сам, как отпустит.")
    if fail:
        msg += "\n⚠️ Не встали в hold: " + "; ".join(fail[:8])
    note(s, msg)
    return msg


async def purge_tick(s: dict, cl) -> None:
    """Объявления из «удалить всё»: прошло 10+ минут в hold — удаляем."""
    for aid, x in list((s.get("purge") or {}).items()):
        if x.get("need_hold"):
            try:
                await hold(cl, aid)
                x.pop("need_hold", None)
                x["t"] = time.time()
            except Exception as e:  # noqa: BLE001
                if "FLOOD_WAIT" in str(e):
                    _flood_note(s, str(e))
                    return
                if "NOT_FOUND" in str(e):
                    s["purge"].pop(aid, None)
            continue
        if time.time() - x["t"] < 11 * 60:
            continue
        try:
            await refund(cl, aid)
            await cl.delete_ad(int(aid))
        except Exception as e:  # noqa: BLE001
            if "NOT_FOUND" not in str(e) and time.time() - x["t"] < 6 * 3600:
                continue
        s["purge"].pop(aid, None)
        if aid in s["ads"]:
            s["ads"][aid]["state"] = "gone"
        await asyncio.sleep(0.2)


async def drop_scouts(s: dict, cl, again: bool) -> str:
    """Удалить всю разведку: объявления — hold и удаление через 10+ мин; непроверенные боты — в начало очереди.
    again=True — разведка пересоздаётся следующей волной сразу, иначе автопилот на паузе."""
    ids = [aid for aid, a in s["ads"].items() if a["kind"] == "scout" and a.get("state") in ("live", "parked")]
    back = []
    for aid in ids:
        a = s["ads"][aid]
        await retire(s, cl, aid, "разведка удалена вручную")
        for u in a["bots"]:
            b = s["bots"].setdefault(u, {})
            b.pop("scout", None)
            b.pop("parked", None)
            if not b.get("cls") and b.get("bad", 0) < 2:
                back.append(u)
        await asyncio.sleep(0.2)
    s["queue"] = back + [u for u in s.get("queue") or [] if u not in back]
    s["wave_ads"] = []
    if again:
        s["on"] = True
        await budget_step(s, cl)
    else:
        s["on"] = False
    msg = (f"🗑 Разведка: {len(ids)} объявлений в hold, удалятся через 10+ мин. {len(back)} ботов вернул в очередь"
           + (" — новая волна запущена." if again else ", автопилот на паузе."))
    note(s, msg)
    return msg


async def drop_pack(s: dict, cl, aid: str, again: bool) -> str:
    """Удалить пачку (hold → удаление через 10+ мин). again=True — боты сразу в новую пачку (свежее объявление
    и своя кампания Bedolaga), иначе ждут в пуле."""
    a = s["ads"].get(aid)
    if not a:
        return "Пачки нет"
    await retire(s, cl, aid, "пачка " + ("пересоздаётся" if again else "удалена вручную"))
    for u in a["bots"]:
        s["bots"].setdefault(u, {}).pop("pack", None)
    msg = f"🗑 {a['name']}: в hold, удалится через 10+ мин."
    if again:
        n0 = len(live(s, "pack"))
        await decide(s, cl)
        msg += " Пересоздал." if len(live(s, "pack")) > n0 else " Новая пачка соберётся, как будет 10 ботов класса."
    note(s, msg)
    return msg


async def drop_bot(s: dict, cl, u: str) -> str:
    """Убрать бота совсем: его разведка — в hold, из пачки — убрать из таргета, из очереди — вон."""
    b = s["bots"].setdefault(u, {})
    b.update({"bad": 9, "removed": True})
    s["queue"] = [x for x in s.get("queue") or [] if x != u]
    done = []
    for aid, a in list(s["ads"].items()):
        if u not in a["bots"] or a.get("state") not in ("live", "parked"):
            continue
        rest = [x for x in a["bots"] if x != u]
        if a["kind"] == "scout" or not rest:
            await retire(s, cl, aid, f"бот @{u} убран")
            done.append(a["name"])
            continue
        try:
            await cl.edit_ad(int(aid), target={"type": "bots", "bot_ids": ["@" + x for x in rest]})
            a["bots"] = rest
            done.append(a["name"] + " (убран из таргета)")
        except Exception as e:  # noqa: BLE001
            done.append(f"{a['name']}: ⚠️ {e}")
    msg = f"🚫 @{u} убран из автопилота" + (": " + ", ".join(done) if done else "")
    note(s, msg)
    return msg


def preset_bots(p: dict) -> list[str]:
    return [b["u"] for g in p.get("groups") or [] for b in g["bots"]]


async def park(s: dict, cl, aid: str, why: str) -> bool:
    """АФК: объявление остаётся, но на паузе и без денег (остаток — на аккаунт); ждёт своей волны."""
    a = s["ads"].get(aid)
    if not a or a.get("state") not in ("live", "parked"):
        return False
    try:
        if not await hold(cl, aid):
            a["refund"] = True
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ {a['name']}: в АФК не ушло — {e}")
        return False
    a["state"], a["why"] = "parked", why
    for u in a["bots"]:
        s["bots"].setdefault(u, {})["parked"] = aid
    return True


async def create_parked(s: dict, cl, bots: list[dict]) -> int:
    """Создать объявления на всех ботов сразу — на паузе и без денег (💤 АФК). Волны потом их будят."""
    aids = await start_scout(s, cl, bots, True, budget=0)
    for aid in aids:
        a = s["ads"][aid]
        a["state"], a["why"] = "parked", "ждёт своей волны"
        for u in a["bots"]:
            s["bots"].setdefault(u, {})["parked"] = aid
            s["bots"][u].pop("scout", None)
    afk = [s["ads"][x]["bots"][0] for x in aids]
    rest = [u for u in s.get("queue") or [] if u not in afk and s["bots"].get(u, {}).get("bad", 0) < 9]
    s["queue"] = afk + rest  # замены из резерва тоже в очередь, непринятые Ads — убраны
    s["total_bots"] = len(s["queue"])
    note(s, f"💤 Создано в АФК: {len(aids)} объявлений — волны будут запускать их по очереди")
    return len(aids)


async def unpark(s: dict, cl, aid: str, budget: float) -> bool:
    """Волна дошла до бота: CPM с 0.10, бюджет, снять паузу — подбор цены с начала."""
    a = s["ads"].get(aid)
    if not a or a.get("state") != "parked":
        return False
    try:
        await cl.edit_ad(int(aid), cpm=MIN_CPM)
        if budget:
            await cl.ad_budget(int(aid), budget, True)
        pct = daily_pct(s, a)
        extra = {"daily_budget_limit": round(budget * pct / 100, 2)} if budget and 0 < pct < 100 else {}
        if a["kind"] == "scout" and cfg(s, "daily_scout_ton") and a.get("daily_pct") is None:
            extra = {"daily_budget_limit": cfg(s, "daily_scout_ton")}
        try:
            await cl.edit_ad(int(aid), is_paused=False, **extra)
        except Exception:  # noqa: BLE001
            await cl.edit_ad(int(aid), is_paused=False)
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ {a['name']}: из АФК не вышло — {e}")
        return False
    a.update({"state": "live", "cpm": MIN_CPM, "created": time.time(), "budget": budget})
    for f in ("found", "good", "locked", "ladder_off", "ladder_i", "dry_since", "active_since", "v_mark", "t_mark", "why"):
        a.pop(f, None)
    for u in a["bots"]:
        s["bots"].setdefault(u, {}).pop("parked", None)
        s["bots"][u]["scout"] = aid
    return True


async def switch_mode(s: dict, cl, mode: str) -> str:
    p = await ap.get(s["k"]) or {}
    tested = {u for u, b in s["bots"].items() if b.get("cls") or b.get("bad", 0) >= 2}
    if mode == "budget":
        # все непроверенные объявления разведки — в АФК (пауза, деньги назад), их боты — в очередь волн первыми
        live_sc = [aid for aid, a in live(s, "scout") if a["bots"][0] not in tested]
        parked = 0
        for aid in live_sc:
            parked += await park(s, cl, aid, "ждёт своей волны")
            await asyncio.sleep(0.15)
        afk = [s["ads"][x]["bots"][0] for x in live_sc if s["ads"][x].get("state") == "parked"]
        still = [x for x in live_sc if s["ads"][x].get("state") == "live"]
        running = {s["ads"][x]["bots"][0] for x in still} | {u for _, a in live(s, "pack") for u in a["bots"]}
        untouched = [u for u in afk + preset_bots(p) + list(s["bots"]) + list(s.get("queue") or [])
                     if u not in tested and u not in running and s["bots"].get(u, {}).get("bad", 0) < 9]
        s.update({"mode": "budget", "wave_ads": still, "queue": list(dict.fromkeys(untouched)),
                  "total_bots": len(tested) + len(still) + len(set(untouched)), "checked": len(tested),
                  "wave": s.get("wave") or (1 if still else 0)})
        msg = (f"💰 Режим: бюджетный. В АФК ушло {parked} объявлений (деньги вернулись на аккаунт), "
               f"в очереди волн {len(s['queue'])}, проверено {len(tested)}")
    else:
        s["mode"] = "full"
        q = list(s.get("queue") or [])
        msg = "🚀 Режим: полный."
        woke = 0
        for u in list(q):
            aid = s["bots"].get(u, {}).get("parked")
            if aid and await unpark(s, cl, aid, cfg(s, "scout_budget")):
                q.remove(u)
                woke += 1
        if woke:
            msg += f" Из АФК запущено {woke}."
        s["queue"] = q
        if q:
            made = await start_scout(s, cl, [{"u": u} for u in q], False)
            if made:
                s["queue"] = [u for u in q if not s["bots"].get(u, {}).get("scout")]
                msg += f" Очередь запущена разом: {len(made)} объявлений."
            else:
                msg += f" Очередь ({len(q)}) не запустил — не хватает денег, попробую при следующей проверке."
    note(s, msg)
    return msg


# ------------------------------------------------------------------ 💰 бюджетный режим: волны под баланс
def _cls_by_found(s: dict, found: float) -> str:
    return "cheap" if found <= cfg(s, "b_cheap") + 1e-9 else "mid" if found < cfg(s, "b_mid") - 1e-9 else "exp"


def class_budget(s: dict, c: str) -> float:
    """Бюджет новой пачки для класса: свой (pack_budget_cheap/mid/exp), иначе общий pack_budget."""
    v = s["cfg"].get(f"pack_budget_{c}")
    return max(MIN_BUDGET, float(v if v else cfg(s, "pack_budget")))


def reclassify(s: dict) -> int:
    """Новые границы классов: проверенные боты, которые ждут пачку, — по своей найденной цене в новый класс."""
    n = 0
    seen = {}  # цена из разведки, если у бота её не записали (старые версии)
    for a in s["ads"].values():
        if a["kind"] == "scout" and a.get("found") and a["bots"]:
            seen[a["bots"][0]] = max(seen.get(a["bots"][0], 0), float(a["found"]))
    for u, b in s["bots"].items():
        if not b.get("found") and seen.get(u):
            b["found"] = seen[u]
        if b.get("cls") and b.get("found") and not b.get("pack") and b.get("bad", 0) < 2:
            c = _cls_by_found(s, float(b["found"]))
            if c != b["cls"]:
                b["cls"] = c
                n += 1
    return n


def wave_info(s: dict) -> dict:
    total = s.get("total_bots") or 0
    checked = s.get("checked", 0)
    live_w = [a for a in (s["ads"].get(x) for x in s.get("wave_ads") or []) if a and a.get("state") == "live"]
    last_n = s.get("wave_nmax") or s.get("wave_n") or 1
    left = len(s.get("queue") or [])
    est = s.get("wave", 0) + (math.ceil(left / last_n) if left else 0)
    return {"wave": s.get("wave", 0), "waves": max(est, s.get("wave", 0)), "checked": checked, "total": total,
            "running": len(live_w), "queue": left, "wait_money": s.get("wait_money", False),
            "afk": sum(1 for a in s["ads"].values() if a.get("state") == "parked")}


async def budget_step(s: dict, cl) -> None:
    """Волна: ботов столько, сколько хватает денег по scout_budget (минимум Telegram — 1). Бот волны готов, когда
    потратил свой бюджет, упёрся в потолок CPM без показов или вышло wave_max_h часов. Результат — в аналитику,
    объявление выключается (деньги назад), следующая волна — на освободившиеся деньги."""
    now = time.time()
    avg = _avg_cpr(s)
    for aid in list(s.get("wave_ads") or []):
        a = s["ads"].get(aid)
        if not a or a.get("state") != "live":
            continue
        st, budget = a["s"], cfg(s, "scout_budget")
        age = now - (a.get("active_since") or a["created"])
        spent_all = budget and (st["spent"] >= budget * 0.95 or (a.get("remaining") is not None and a["remaining"] <= 0.01
                                                                  and st["spent"] > 0))
        enough = scout_ready(s, a)  # цена + показы есть, или съел лимит разведки (40%) — хватит, деньги назад
        if not (spent_all or enough or a.get("ladder_off") or age >= cfg(s, "wave_max_h") * 3600):
            continue
        u = a["bots"][0]
        info = s["bots"].setdefault(u, {})
        info.update({"found": a.get("found"), "ecpm": _ecpm(st), "regs": st["regs"], "spent": st["spent"],
                     "views": st["views"], "clicks": st["clicks"], "done": now})
        farm = _farm(s, st, force=bool(a.get("farm_check")))
        info.pop("farm_check", None)
        bad = farm or _verdict(s, st, avg)
        if farm:
            info["cool_until"] = now + cfg(s, "cool_h") * 3600  # накрутка — в холд, потом перепроверим
        if not st["views"] or not a.get("found"):
            info["bad"] = 2
            why = "показов так и не было"
        elif bad:
            info["bad"], why = 2, "невыгодно: " + bad
        else:
            info["cls"], info["found"] = _cls_by_found(s, a["found"]), a["found"]
            why = (f"{CLS[info['cls']]}: показы с CPM {a['found']:g}, 👁 {st['views']}, кликов {st['clicks']}, "
                   f"👤 {st['regs']} — цену запомнил, жду пачку")
            if cfg(s, "keep_topup"):  # рабочий — не выключаем: докидываем и ждём, пока наберётся пачка
                s["checked"] = s.get("checked", 0) + 1
                s["wave_ads"] = [x for x in s["wave_ads"] if x != aid]
                note(s, f"✅ @{u} рабочий ({why}) — оставляю крутиться до пачки")
                await keep_alive(s, cl, aid)
                continue
        if info.get("recheck"):  # перепроверка бота из пачки — в «проверено» не считаем
            why += await _recheck_done(s, cl, u, info)
        else:
            s["checked"] = s.get("checked", 0) + 1
        await retire(s, cl, aid, "волна: " + why)
    running = [x for x in s.get("wave_ads") or [] if (s["ads"].get(x) or {}).get("state") == "live"]
    if running or not s.get("queue"):
        return
    try:
        have = float((await cl.me()).get("remaining_budget") or 0)
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ не узнал баланс Ads: {e}")
        return
    per = max(MIN_BUDGET, cfg(s, "scout_budget"))
    n = min(int(have // per), len(s["queue"]), int(cfg(s, "max_scout")), int(cfg(s, "wave_size")) or 10**6)
    if n < 1:
        if not s.get("wait_money"):
            note(s, f"⏸ Пополни аккаунт Ads: свободно {have:g}, на бота нужно {per:g}. Продолжу с волны {s.get('wave', 0) + 1} сам.")
            s["wait_money"] = True
        return
    s["wait_money"] = False
    take, s["queue"] = s["queue"][:n], s["queue"][n:]
    s["wave"] = s.get("wave", 0) + 1
    s["wave_n"] = n
    s["wave_nmax"] = max(n, s.get("wave_nmax") or 0)
    note(s, f"🌊 Волна {s['wave']}: {n} ботов по {per:g} (свободно было {have:g}), в очереди ещё {len(s['queue'])}")
    woke, fresh = [], []
    for u in take:  # у кого уже есть объявление в АФК — будим его, остальным создаём
        aid = s["bots"].get(u, {}).get("parked")
        if aid and await unpark(s, cl, aid, per):
            woke.append(aid)
        else:
            fresh.append(u)
        await asyncio.sleep(0.15)
    made = await start_scout(s, cl, [{"u": u} for u in fresh], False) if fresh else []
    s["wave_ads"] = woke + made
    if woke:
        note(s, f"⏯ Из АФК в волну: {len(woke)}")
    if len(s["wave_ads"]) < n:  # кого Ads не принял — считаем проверенными
        s["checked"] = s.get("checked", 0) + (n - len(s["wave_ads"]))


async def grow_wave(s: dict, cl) -> str:
    """Волну увеличили (5 → 10): сразу добрать ботов в текущую волну до нового размера, если хватает денег."""
    running = [x for x in s.get("wave_ads") or [] if s["ads"].get(x, {}).get("state") == "live"]
    need = (int(cfg(s, "wave_size")) or 10**6) - len(running)  # 0 — «на все деньги»
    if need <= 0 or not s.get("queue"):
        return f"🌊 Волна: {cfg(s, 'wave_size'):g} ботов" + ("" if need <= 0 else " (очередь пуста)")
    per = max(MIN_BUDGET, cfg(s, "scout_budget"))
    try:
        have = float((await cl.me()).get("remaining_budget") or 0)
    except Exception:  # noqa: BLE001
        have = 0.0
    n = min(need, int(have // per), len(s["queue"]))
    if n <= 0:
        return f"🌊 Волна: {cfg(s, 'wave_size'):g} ботов — добрать не на что (свободно {have:g} TON)"
    take, s["queue"] = s["queue"][:n], s["queue"][n:]
    woke, fresh = [], []
    for u in take:
        aid = s["bots"].get(u, {}).get("parked")
        if aid and await unpark(s, cl, aid, per):
            woke.append(aid)
        else:
            fresh.append(u)
    made = await start_scout(s, cl, [{"u": u} for u in fresh], False) if fresh else []
    s["wave_ads"] = running + woke + made
    s["wave_n"] = len(s["wave_ads"])
    msg = f"🌊 Волна {s.get('wave') or 1}: добавил {len(woke) + len(made)} ботов — теперь {len(s['wave_ads'])}"
    note(s, msg)
    return msg


async def _recheck_done(s: dict, cl, u: str, info: dict) -> str:
    """Бот из пачки перепроверен: класс тот же — остаётся; стал другим (или перестал показываться) — из пачки вон."""
    pid_ = info.pop("recheck", None)
    pk = s["ads"].get(pid_ or "")
    if not pk or pk.get("state") != "live" or u not in pk["bots"]:
        return ""
    if info.get("bad", 0) < 2 and info.get("cls") == pk.get("cls"):
        info["pack"] = pid_
        info.pop("bad", None)
        return f" · перепроверка: класс тот же, остаётся в {pk['name']}"
    rest = [x for x in pk["bots"] if x != u]
    try:
        if rest:
            await cl.edit_ad(int(pid_), target={"type": "bots", "bot_ids": ["@" + x for x in rest]})
            pk["bots"] = rest
        else:
            await retire(s, cl, pid_, "в пачке не осталось ботов")
    except Exception as e:  # noqa: BLE001
        info["pack"] = pid_
        return f" · ⚠️ из {pk['name']} не убрал: {e}"
    info.pop("pack", None)
    new = CLS.get(info.get("cls"), "выбыл")
    note(s, f"🔁 @{u}: перепроверка — теперь {new}, убрал из {pk['name']}")
    return f" · перепроверка: теперь {new}, убрал из {pk['name']}"


def queue_rechecks(s: dict) -> int:
    """Раз в pack_recheck_h — ботов из пачек снова в разведку: не подорожали ли (тогда сменят класс)."""
    iv = cfg(s, "pack_recheck_h") * 3600
    if not iv:
        return 0
    now, n = time.time(), 0
    busy = {a["bots"][0] for a in s["ads"].values() if a["kind"] == "scout" and a.get("state") in ("live", "parked")}
    q = s.setdefault("queue", [])
    for aid, a in live(s, "pack"):
        for u in a["bots"]:
            b = s["bots"].setdefault(u, {})
            last = b.get("rechk") or b.get("done") or a.get("created", now)
            if now - last < iv or u in busy or u in q or b.get("recheck"):
                continue
            b["rechk"], b["recheck"] = now, aid
            q.insert(0, u)
            n += 1
    if n:
        note(s, f"🔁 Перепроверка пачек: {n} ботов снова в разведку")
    return n


def pack_farm_check(s: dict) -> int:
    """Раз в pack_farm_h смотрю каждую пачку: за это время pack_farm_views+ показов и переходов не больше
    farm_clicks — кто-то из ботов накручивает. Её ботов — на проверку разведкой (до farm_views показов);
    накрученный уходит из пачки, пачка работает дальше без него."""
    iv = cfg(s, "pack_farm_h") * 3600
    if not iv:
        return 0
    now, n = time.time(), 0
    q = s.setdefault("queue", [])
    busy = {a["bots"][0] for a in s["ads"].values() if a["kind"] == "scout" and a.get("state") in ("live", "parked")}
    for aid, a in live(s, "pack"):
        mark = a.setdefault("pf", {"t": now, "v": a["s"].get("views", 0), "c": a["s"].get("clicks", 0)})
        if now - mark["t"] < iv:
            continue
        dv, dc = a["s"].get("views", 0) - mark["v"], a["s"].get("clicks", 0) - mark["c"]
        a["pf"] = {"t": now, "v": a["s"].get("views", 0), "c": a["s"].get("clicks", 0)}
        if dv < cfg(s, "pack_farm_views") or dc > cfg(s, "farm_clicks"):
            continue
        took = []
        for u in a["bots"]:
            b = s["bots"].setdefault(u, {})
            if u in busy or u in q or b.get("recheck"):
                continue
            b.update({"recheck": aid, "farm_check": True, "rechk": now})
            q.insert(0, u)
            took.append(u)
        if took:
            n += len(took)
            note(s, f"🕵️ {a['name']}: за {iv / 3600:g} ч 👁 {dv}, переходов {dc} — похоже, кто-то накручивает. "
                    f"Проверяю ботов по одному ({len(took)}), накрученного уберу из пачки")
    return n


def queue_rescout(s: dict) -> int:
    """Разведка прошла всех — раз в rescout_h проверяю заново тех, кто не в пачке: вдруг поменялась цена
    (бот перейдёт в другой класс) или начали показываться выбывшие."""
    iv = cfg(s, "rescout_h") * 3600
    if not iv or s.get("queue") or any(s["ads"].get(x, {}).get("state") == "live" for x in s.get("wave_ads") or []):
        return 0
    now, n = time.time(), 0
    busy = {u for a in s["ads"].values() if a.get("state") in ("live", "parked") for u in a["bots"]}
    for u, b in s["bots"].items():
        if b.get("pack") or b.get("removed") or b.get("cool_until") or b.get("bad", 0) >= 9 or u in busy:
            continue
        if not b.get("done") or now - b["done"] < iv:
            continue
        b.pop("bad", None)
        b.pop("cls", None)  # пока перепроверяется — в пачку не берём; цену (found) помню
        b["done"] = now
        s.setdefault("queue", []).append(u)
        n += 1
    if n:
        note(s, f"🔁 Повторная разведка: {n} ботов — проверю, не поменялась ли цена")
    return n


async def pack_ladder(s: dict, cl) -> None:
    """Цена пачки, раз в pack_check_min: показов не прибавилось — CPM +шаг; прибавились — пробую −pack_down;
    после снижения показы встали — назад на прошлую цену и пару проверок не трогаю."""
    now, iv = time.time(), cfg(s, "pack_check_min") * 60
    for aid, a in live(s, "pack"):
        if now - a.get("pl_mark", 0) < iv:
            continue
        try:
            info = await cl.ad(int(aid))
        except Exception:  # noqa: BLE001
            continue
        a["pl_mark"] = now
        views, cur = int(info.get("views") or 0), float(info.get("cpm") or a["cpm"])
        lim, today = float(info.get("daily_budget_limit") or 0), float(info.get("daily_spent_budget") or 0)
        if info.get("is_paused") or info.get("status") != "active" or float(info.get("remaining_budget") or 0) <= 0 \
                or (lim and today >= lim * 0.98):
            a["pl_views"] = views  # стоит не из-за цены — не трогаем
            continue
        if "pl_views" not in a:
            a["pl_views"], a["pl_good"] = views, cur
            continue
        grew, a["pl_views"] = views > a["pl_views"], views

        async def set_(new: float, why: str) -> bool:
            try:
                await cl.edit_ad(int(aid), cpm=new)
            except Exception as e:  # noqa: BLE001
                note(s, f"⚠️ {a['name']}: CPM не сменился — {e}")
                return False
            note(s, f"🪜 {a['name']}: {why} → CPM {cur:g} → {new:g}")
            a["cpm"] = new
            return True
        if grew:
            a["pl_good"] = cur
            if now < a.get("pl_hold", 0):
                continue
            new = round(max(MIN_CPM, cur - cfg(s, "pack_down")), 2)
            if new < cur and await set_(new, "показы идут, пробую дешевле"):
                a["pl_last"] = "down"
            continue
        good = a.get("pl_good") or cur
        if a.get("pl_last") == "down" and good > cur:
            if await set_(good, "после снижения показы встали — назад"):
                a["pl_last"], a["pl_hold"] = "back", now + 3 * iv
            continue
        new = round(min(cfg(s, "cpm_max"), cur + cfg(s, "cpm_step")), 2)
        if new > cur and await set_(new, f"{iv / 60:g} мин без новых показов"):
            a["pl_last"] = "up"


async def tariff_texts(s: dict) -> str:
    """Тексты из тарифов Bedolaga: новые включаются, устаревшие (другие цены) и общие — выключаются."""
    from . import adtexts
    if not s.get("bd"):
        return "Bedolaga не выбран — тексты остаются общими"
    b = await db.get(db.Bedolaga, s["bd"])
    o = await bd.offer(b)
    texts = adtexts.build_classed(o)
    if not texts:
        return "в Bedolaga не нашёл тарифов с ценами — тексты остаются общими"
    sig = adtexts.signature(o)
    have = {t["text"] for t in s["texts"]}
    nid = max(t["id"] for t in s["texts"]) + 1
    added = 0
    for t in s["texts"]:
        if t.get("src") == "tariff" and t.get("sig") != sig:
            t["on"] = False
        elif not t.get("src"):
            t["on"] = False
    for t, tc in texts:
        if t in have:
            for x in s["texts"]:
                if x["text"] == t:
                    x.update({"on": True, "src": "tariff", "sig": sig, "cls": tc})
            continue
        s["texts"].append({"id": nid, "text": t, "spent": 0.0, "views": 0, "clicks": 0, "regs": 0, "on": True,
                           "src": "tariff", "sig": sig, "cls": tc})
        nid += 1
        added += 1
    s["tariff_sig"] = sig
    note(s, f"✍️ Тексты из тарифов: новых {added}, всего включено {sum(1 for t in s['texts'] if t.get('on', True))}")
    return f"✅ Из тарифов собрано текстов: {len(texts)} (новых {added}); общие и устаревшие выключены"


async def hold(cl, aid: str) -> bool:
    """Hold: сначала пауза (активному Telegram не даёт забрать бюджет — AD_IS_ACTIVE), потом остаток — на аккаунт.
    True — деньги вернулись; False — на паузе, но бюджет пока не отдал (заберу позже, перед удалением)."""
    info = await cl.ad(int(aid))
    if not info.get("is_paused"):
        await cl.edit_ad(int(aid), is_paused=True)
    rest = float(info.get("remaining_budget") or 0)
    if rest <= 0:
        return True
    for i in range(3):
        try:
            await cl.ad_budget(int(aid), rest, False)
            return True
        except Exception as e:  # noqa: BLE001
            if "ACTIVE" not in str(e).upper():
                raise
            await asyncio.sleep(2 + 3 * i)
    return False


async def refund(cl, aid: str) -> None:
    """Забрать остаток с уже выключенного объявления (если сразу не получилось)."""
    try:
        rest = float((await cl.ad(int(aid))).get("remaining_budget") or 0)
        if rest > 0:
            await cl.ad_budget(int(aid), rest, False)
    except Exception:  # noqa: BLE001
        pass


async def retire(s: dict, cl, aid: str, why: str) -> None:
    """Выключить: остаток бюджета — обратно на аккаунт, пауза; удалить через 10+ минут."""
    a = s["ads"].get(aid)
    if not a or a.get("state") not in ("live", "parked"):
        return
    try:
        refunded = await hold(cl, aid)
    except Exception as e:  # noqa: BLE001
        if "FLOOD_WAIT" in str(e):  # Telegram просит подождать — выключу сам, когда отпустит
            a["retire_later"] = why
            _flood_note(s, str(e))
        else:
            note(s, f"⚠️ {a['name']}: не выключилось — {e}")
        return
    a.pop("retire_later", None)
    a["state"], a["retired"], a["why"] = "retiring", time.time(), why
    if not refunded:
        a["refund"] = True  # Telegram ещё считает активным — деньги заберу перед удалением
    note(s, f"⏹ {a['name']}: {why}")


def _flood_note(s: dict, err: str) -> None:
    """Одна строка в лог на весь бан, а не по строке на каждое объявление."""
    m = re.search(r"FLOOD_WAIT_(\d+)", err)
    sec = int(m.group(1)) if m else 60
    if time.time() < s.get("_flood_noted", 0):
        return
    s["_flood_noted"] = time.time() + sec
    note(s, f"⏳ Telegram Ads попросил подождать {sec // 60} мин {sec % 60} сек (слишком много запросов). "
            "Что не успел — доделаю сам, когда отпустит.")


async def retry_later(s: dict, cl) -> None:
    """После FLOOD_WAIT: доделать отложенные выключения и hold из «удалить всё»."""
    for aid, a in list(s["ads"].items()):
        if a.get("retire_later") and a.get("state") in ("live", "parked"):
            await retire(s, cl, aid, a["retire_later"])
            if a.get("retire_later"):
                return  # снова флуд — дальше не стучимся
            await asyncio.sleep(0.5)


# ------------------------------------------------------------------ тик
async def bd_stats(s: dict) -> dict[int, dict]:
    """Статистика кампаний из Bedolaga: полная (их кодом), иначе хотя бы регистрации через Web API."""
    if not s.get("bd"):
        return {}
    b = await db.get(db.Bedolaga, s["bd"])
    if not b:
        return {}
    ids = [a["camp_id"] for a in s["ads"].values() if a.get("camp_id") and a.get("state") in ("live", "retiring")]
    try:
        return await bd.stats(b, ids)
    except bd.BdError as e:
        if not s.get("_stats_warned"):
            note(s, f"⚠️ полная статистика Bedolaga недоступна ({e}) — беру только регистрации")
            s["_stats_warned"] = True
    try:
        return {cid: {"regs": c.get("registrations_count") or 0} for cid, c in (await bd.campaigns(b)).items()}
    except bd.BdError as e:
        note(s, f"⚠️ Bedolaga недоступен: {e}")
        return {}


async def collect(s: dict, cl) -> None:
    regs = await bd_stats(s)
    now = int(time.time())
    for aid, a in list(s["ads"].items()):
        if a.get("state") != "live":
            continue
        try:
            info = await cl.ad(int(aid))
        except AdsError as e:
            if "NOT_FOUND" in str(e).upper():
                await ad_gone(s, aid, "объявления больше нет в Ads")
            continue
        except Exception:  # noqa: BLE001
            continue
        bst = regs.get(a.get("camp_id")) or {}
        new = {"spent": float(info.get("spent_budget") or 0), "views": int(info.get("views") or 0),
               "clicks": int(info.get("clicks") or 0),
               "regs": int(bst.get("regs") if bst.get("regs") is not None else a["s"].get("regs") or 0),
               "paid": int(bst.get("paid") if bst.get("paid") is not None else a["s"].get("paid") or 0),
               "revenue": float(bst.get("revenue") if bst.get("revenue") is not None else a["s"].get("revenue") or 0),
               "rate": float(bst.get("rate") or a["s"].get("rate") or 0)}
        base = a.get("base") or {}  # после «Удалить статистику» считаем от этой отметки
        if base:
            for f in ("spent", "views", "clicks"):
                new[f] = max(0, new[f] - base.get(f, 0))
            for f in ("regs", "paid", "revenue"):
                if bst.get(f) is not None:
                    new[f] = max(0, new[f] - base.get(f, 0))
        old = a["s"]
        for t in s["texts"]:  # вклад текущего текста
            if t["id"] == a.get("text"):
                t["spent"] = t.get("spent", 0) + max(0.0, new["spent"] - old.get("spent", 0))
                for f in ("views", "clicks", "regs", "paid"):
                    t[f] = t.get(f, 0) + max(0, new[f] - old.get(f, 0))
                t["revenue"] = t.get("revenue", 0) + max(0.0, new["revenue"] - old.get("revenue", 0))
        a["s"] = new
        a["status"] = info.get("status")
        stl = str(a["status"] or "").lower()
        if ("declin" in stl or "reject" in stl) and a.get("state") == "live" and a.get("decl_t") != a.get("text"):
            await _on_declined(s, cl, aid, a)
        elif a.get("state") == "live" and info.get("cpm") is not None and a.get("cpm") \
                and abs(float(info["cpm"]) - float(a["cpm"])) > 0.004:
            # CPM поменяли руками в кабинете — возвращаю цену автопилота
            try:
                await cl.edit_ad(int(aid), cpm=float(a["cpm"]))
                note(s, f"↩️ {a['name']}: в Ads стоял CPM {float(info['cpm']):g} — вернул {float(a['cpm']):g}")
            except Exception as e:  # noqa: BLE001
                note(s, f"⚠️ {a['name']}: CPM {float(info['cpm']):g} не вернул — {e}")
        prev = a.get("remaining")
        a["remaining"] = float(info.get("remaining_budget") or 0)
        if a["kind"] == "pack" and prev is not None and a["remaining"] > prev + 0.05:
            # пополнили вручную в кабинете (или кнопкой) — бюджет пачки вырос, дневной % пересчитать от нового остатка
            add = round(a["remaining"] - prev + max(0.0, new["spent"] - old.get("spent", 0)), 2)
            a["budget"] = round((a.get("budget") or 0) + add, 2)
            lim = await apply_daily(s, cl, aid) if daily_pct(s, a) and daily_pct(s, a) < 100 and a.get("daily_pct") != -1 else None
            note(s, f"💰 {a['name']}: бюджет пополнен на ~{add:g} TON" + (f", дневной лимит теперь {lim:g}" if lim else ""))
        hist = s.setdefault("hist", {}).setdefault(aid, [])
        hist.append([now, round(new["spent"], 4), new["views"], new["clicks"], new["regs"]])
        s["hist"][aid] = hist[-150:]
        await asyncio.sleep(0.15)


def _ecpm(st: dict) -> float | None:
    return st["spent"] / st["views"] * 1000 if st.get("views") else None


def _avg_cpr(s: dict) -> float | None:
    sp = sum(a["s"]["spent"] for a in s["ads"].values() if a["s"].get("regs"))
    rg = sum(a["s"]["regs"] for a in s["ads"].values())
    return sp / rg if rg else None


def _verdict(s: dict, st: dict, avg: float | None, bots: int = 1) -> str | None:
    """None — ок; иначе причина «невыгодно». Порог «без регистраций» — на каждого бота объявления."""
    if st["spent"] > cfg(s, "kill_spent") * bots and not st["regs"]:
        return f"потрачено {st['spent']:.2f} без регистраций"
    # покупки — главный результат: если у других объявлений покупки есть, а тут за двойной порог ни одной
    if s.get("_paid_total") and st["spent"] > cfg(s, "kill_spent") * bots * 2 and not st.get("paid") \
            and not st.get("revenue"):
        return f"потрачено {st['spent']:.2f}, регистраций {st['regs']}, но ни одной покупки"
    rate = (s.get("rate") or {}).get("rub")
    if rate and st["spent"] > cfg(s, "kill_spent") * bots * 2:
        from .tonrate import roi
        r = roi(st["spent"], st.get("revenue") or 0, rate)
        if r["roi"] is not None and r["roi"] < cfg(s, "roi_kill"):
            return (f"окупаемость {r['roi']:.0f}% (потрачено {r['spent_rub']:.0f} ₽, доход {st.get('revenue') or 0:.0f} ₽)")
    if st["regs"] and avg and st["spent"] / st["regs"] > cfg(s, "kill_ratio") * avg:
        return f"регистрация {st['spent'] / st['regs']:.2f} — дороже средней {avg:.2f} в {cfg(s, 'kill_ratio'):g}+ раза"
    return None


def _farm(s: dict, st: dict, force: bool = False) -> str | None:
    """Накрутка: набралось farm_views показов, а переходов не больше farm_clicks — живых людей там нет."""
    v, c = st.get("views") or 0, st.get("clicks") or 0
    if (force or cfg(s, "farm")) and v >= cfg(s, "farm_views") and c <= cfg(s, "farm_clicks"):
        return f"похоже на накрутку: 👁 {v}, переходов {c}"
    return None


def scout_ready(s: dict, a: dict) -> str | None:
    """Разведке хватит: цена найдена и показов достаточно — или потрачен лимит разведки (40% бюджета)."""
    st = a["s"]
    if a.get("farm_check"):  # проверка на накрутку: ждём farm_views показов (или кончился бюджет)
        bud = a.get("budget") or cfg(s, "scout_budget")
        if st["views"] >= cfg(s, "farm_views") or (bud and st["spent"] >= bud * 0.95):
            return "farm"
        return None
    if a.get("found") and st["views"] >= cfg(s, "scout_views"):
        return "views"
    bud, pct = a.get("budget") or cfg(s, "scout_budget"), daily_pct(s, a) or 100
    cap = cfg(s, "daily_scout_ton") if cfg(s, "daily_scout_ton") and a.get("daily_pct") is None else bud * pct / 100
    if bud and st["spent"] >= cap - 1e-9:  # потратил свой дневной % (1 TON и 40% → 0.40) — хватит
        return "spent"
    return None


def daily_pct(s: dict, a: dict) -> float:
    """% бюджета объявления в сутки: своё у объявления, иначе общее правило разведки/пачек."""
    if a.get("daily_pct") is not None:
        return float(a["daily_pct"])
    return cfg(s, "daily_scout" if a.get("kind") == "scout" else "daily_pack")


async def apply_daily(s: dict, cl, aid: str) -> float | None:
    """Пересчитать дневной лимит от текущего остатка (10 TON и 40% → 4 TON в день). После пополнения — тоже."""
    a = s["ads"].get(aid)
    if not a:
        return None
    pct = daily_pct(s, a)
    try:
        rest = float((await cl.ad(int(aid))).get("remaining_budget") or 0)
        lim = round(rest * pct / 100, 2) if pct and rest else None
        if pct >= 100:
            lim = None
        if a["kind"] == "scout" and cfg(s, "daily_scout_ton") and a.get("daily_pct") is None:
            lim = cfg(s, "daily_scout_ton")
        await cl.edit_ad(int(aid), daily_budget_limit=lim)
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ {a['name']}: дневной лимит не поставился — {e}")
        return None
    a["daily"] = lim
    return lim


async def keep_alive(s: dict, cl, aid: str) -> None:
    """Рабочий бот из разведки ждёт, пока наберётся пачка: заканчиваются деньги — докинуть keep_topup TON."""
    a, amt = s["ads"].get(aid), cfg(s, "keep_topup")
    if not a or a.get("state") != "live" or not amt or (a.get("remaining") or 0) > 0.3:
        return
    if a.get("kept", 0) >= 3:
        return
    try:
        if float((await cl.me()).get("remaining_budget") or 0) < amt:
            return
        await cl.ad_budget(int(aid), amt, True)
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ {a['name']}: не докинул бюджет — {e}")
        return
    a["kept"] = a.get("kept", 0) + 1
    a["remaining"] = (a.get("remaining") or 0) + amt
    await apply_daily(s, cl, aid)
    note(s, f"💰 {a['name']}: рабочий, жду пачку — докинул {amt:g} TON")


async def decide(s: dict, cl) -> None:
    now = time.time()
    avg = _avg_cpr(s)
    s["_paid_total"] = sum(a["s"].get("paid", 0) for a in s["ads"].values())
    budget_mode = s.get("mode") == "budget"
    # 1. созревшая разведка → классы (в бюджетном режиме это делает budget_step)
    for aid, a in ([] if budget_mode else live(s, "scout")):
        if now - a["created"] < cfg(s, "warmup_h") * 3600 and not scout_ready(s, a):
            continue
        u = a["bots"][0]
        info = s["bots"].setdefault(u, {})
        if info.get("cls") or info.get("bad", 0) >= 2:
            continue
        st = a["s"]
        ec = _ecpm(st)
        info.update({"ecpm": ec, "regs": st["regs"], "spent": st["spent"], "views": st["views"], "clicks": st["clicks"],
                     "done": now})
        bad = _farm(s, st) or _verdict(s, st, avg)
        if not st["views"]:
            info["bad"] = 2
            await retire(s, cl, aid, "за время разведки не было показов — бот не крутится по такому CPM")
        elif bad:
            info["bad"] = 2
            await retire(s, cl, aid, "невыгодно: " + bad)
        else:
            info["cls"] = _cls_by_found(s, a["found"]) if a.get("found") else cls_of(s, ec)
            info["found"] = a.get("found") or info.get("found")
            note(s, f"🏷 @{u}: {CLS[info['cls']]} (1000 показов ≈ {ec:.2f}, кликов {st['clicks']}, рег. {st['regs']})")
            if not cfg(s, "keep_topup"):  # разведка своё сделала — выключить, остаток на аккаунт, бот ждёт пачку
                await retire(s, cl, aid, f"разведка готова: цена {info['found'] or ec:g} запомнена, жду пачку")
    # 2. созревшие пачки: плохие — распустить
    for aid, a in live(s, "pack"):
        if now - a["created"] < cfg(s, "pack_warmup_h") * 3600:
            continue
        bad = _verdict(s, a["s"], avg, len(a["bots"]))
        if bad and cfg(s, "autodelete"):
            await retire(s, cl, aid, "пачка невыгодна: " + bad)
            # ботов пачки — на перепроверку разведкой (кто-то мог начать накручивать); повторно провалились — выбывают
            again, out = [], []
            for u in a["bots"]:
                b = s["bots"].setdefault(u, {})
                b.pop("pack", None)
                b["rechecked"] = b.get("rechecked", 0) + 1
                if b["rechecked"] > cfg(s, "rechecks"):
                    b["bad"], b["cool_until"] = 2, now + cfg(s, "cool_h") * 3600
                    out.append(u)
                else:
                    for f in ("cls", "found", "done"):
                        b.pop(f, None)
                    again.append(u)
            if again:
                if budget_mode:
                    s["queue"] = again + [x for x in s.get("queue") or [] if x not in again]
                    s["total_bots"] = (s.get("total_bots") or 0) + len(again)
                else:
                    await start_scout(s, cl, [{"u": u} for u in again], False)
                note(s, "🔁 На перепроверку после невыгодной пачки: " + ", ".join("@" + u for u in again))
            if out:
                note(s, f"🧊 В холд на {cfg(s, 'cool_h'):g} ч (потом перепроверю): " + ", ".join("@" + u for u in out))
    # 2б. рабочие разведчики ждут пачку — не даём им встать без денег
    in_pack = {u for _, a in live(s, "pack") for u in a["bots"]}
    for aid, a in live(s, "scout"):
        b = s["bots"].get(a["bots"][0], {})
        if b.get("cls") and b.get("bad", 0) < 2 and a["bots"][0] not in in_pack:
            await keep_alive(s, cl, aid)
    # 3. пул по классам → новые пачки
    pool: dict[str, list[str]] = {}
    for u, b in s["bots"].items():
        if b.get("cls") and b.get("bad", 0) < 2 and u not in in_pack:
            pool.setdefault(b["cls"], []).append(u)
    scouting = bool([1 for _, a in live(s, "scout") if s["bots"].get(a["bots"][0], {}).get("cls") is None])
    if budget_mode:
        scouting = bool(s.get("queue")) or any((s["ads"].get(x) or {}).get("state") == "live" for x in s.get("wave_ads") or [])
    money = None
    size, pmin = int(cfg(s, "pack_size")), max(1, int(cfg(s, "pack_min")))

    async def _money():
        nonlocal money
        if money is None:
            try:
                money = float((await cl.me()).get("remaining_budget") or 0)
            except Exception:  # noqa: BLE001
                money = 0.0
        return money

    def _cpm(us):  # «Держать»: всей пачке — самая высокая найденная цена её ботов; иначе +10% запаса
        mx = max(s["bots"][u].get("found") or s["bots"][u].get("ecpm") or cfg(s, "scout_cpm") for u in us)
        return max(MIN_CPM, round(mx, 2))

    async def _moved(part, aid):
        for u in part:
            s["bots"][u]["pack"] = aid
            sc = s["bots"][u].get("scout")
            if sc and cfg(s, "autodelete"):
                await retire(s, cl, sc, "бот переехал в пачку")

    for c, us in pool.items():
        us.sort(key=lambda u: (-(s["bots"][u].get("regs") or 0), s["bots"][u].get("ecpm") or 0))
        # а) сначала дополнить неполные пачки своего класса до pack_size
        for aid, a in live(s, "pack"):
            if not us or a.get("cls") != c or len(a["bots"]) >= size:
                continue
            add, us = us[:size - len(a["bots"])], us[size - len(a["bots"]):]
            bots = a["bots"] + add
            cpm = max(a["cpm"], _cpm(add))
            try:
                await cl.edit_ad(int(aid), target={"type": "bots", "bot_ids": ["@" + x for x in bots]},
                                 **({"cpm": cpm} if cpm != a["cpm"] else {}))
            except Exception as e:  # noqa: BLE001
                note(s, f"⚠️ {a['name']}: не дополнил ботами ({e}) — соберу им новую пачку")
                us = add + us
                continue
            a["bots"], a["cpm"] = bots, cpm
            note(s, f"➕ {a['name']}: +{len(add)} ботов → {len(bots)}/{size}: " + ", ".join("@" + u for u in add))
            await _moved(add, aid)
        # б) новые пачки: от pack_min до pack_size; когда проверка закончена — и остаток меньше pack_min
        oldest = min((s["bots"][u].get("done") or now) for u in us) if us else now
        waited = now - oldest >= cfg(s, "pack_wait_h") * 3600  # до 10 ждём pack_wait_h, потом хватит pack_min
        while len(us) >= size or (len(us) >= pmin and (waited or not scouting)):  # строго 10 (pack_min) — меньше не собираем
            part, us = us[:size], us[size:]
            cpm = _cpm(part)
            nums = [int(m_.group(1)) for a in s["ads"].values() if a["kind"] == "pack"
                    for m_ in [re.search(r"#(\d+)", a.get("name") or "")]
                    if m_ and (a.get("cls") == c or (a.get("name") or "").startswith(CLS[c]))]
            n = max(nums, default=0) + 1  # своя нумерация у каждого класса: 💚 #1, #2…; ❤️ #1, #2…
            await _money()
            want = class_budget(s, c)  # свой бюджет у каждого класса (💚/💛/❤️), иначе общий
            pb = want if money >= want else (math.floor(money * 100) / 100 if money >= MIN_BUDGET else 0)
            if pb < want:
                note(s, f"💸 На пачку {CLS[c]} #{n} нужно {want:g}, свободно {money:g} — "
                        + (f"даю {pb:g}, доложу, когда появятся деньги" if pb else "создаю без бюджета, доложу позже"))
            money -= pb
            aid = await _create(s, cl, f"{CLS[c]} #{n}", part, cpm, pb, "pack", best_text(s, c), s.get("uname"))
            if not aid:
                break
            s["ads"][aid]["cls"] = c
            s["ads"][aid]["want"] = want
            # пачка держит цену своих ботов; 30 мин без новых показов — поднимает (перебивают)
            s["ads"][aid].update({"ladder": True, "locked": True, "found": s["ads"][aid]["cpm"]})
            note(s, f"📦 Пачка {CLS[c]} #{n} (своя кампания в Bedolaga): {len(part)}/{size} ботов, CPM {cpm:g} — "
                    + ", ".join("@" + u for u in part))
            await _moved(part, aid)
    # 3б. окупающиеся пачки — бюджет в первую очередь
    rate = (s.get("rate") or {}).get("rub")
    # 3а. автопополнение по классу: бюджет пачки кончается (меньше 20%) — докинуть до бюджета её класса
    for aid, a in live(s, "pack"):
        want = class_budget(s, a.get("cls") or "cheap")
        rest = a.get("remaining") or 0
        short = a.get("want") and (a.get("budget") or 0) < a["want"] - 0.01  # при создании дали меньше нужного
        if short:
            await _money()
            amt = round(min(a["want"] - (a.get("budget") or 0), money), 2)
        elif cfg(s, "pack_autotop") and rest < max(0.2 * want, 0.05):
            await _money()
            amt = round(min(want - rest, money), 2)
        else:
            continue
        if True:
            if amt < MIN_BUDGET:
                if not a.get("_topup_warned"):
                    note(s, f"💸 {a['name']}: нужно пополнить, а свободно {money:g} TON — пополню, когда появятся")
                    a["_topup_warned"] = True
                continue
            try:
                await cl.ad_budget(int(aid), amt, True)
            except Exception as e:  # noqa: BLE001
                note(s, f"⚠️ {a['name']}: не пополнилось — {e}")
                continue
            money -= amt
            a.pop("_topup_warned", None)
            a["remaining"] = rest + amt
            a["budget"] = round((a.get("budget") or 0) + amt, 2)
            note(s, f"💰 {a['name']}: автопополнение +{amt:g} TON (бюджет класса {CLS.get(a.get('cls'), '')} — {want:g})")
            await apply_daily(s, cl, aid)
    if cfg(s, "topup") and rate and not cfg(s, "pack_autotop"):
        from .tonrate import roi
        good = []
        for aid, a in live(s, "pack"):
            r = roi(a["s"]["spent"], a["s"].get("revenue") or 0, rate)
            if r["roi"] is not None and r["roi"] > 0 and (a.get("remaining") or 0) < max(MIN_BUDGET, (a.get("budget") or cfg(s, "pack_budget")) * 0.2):
                good.append((r["roi"], aid, a))
        for _, aid, a in sorted(good, key=lambda x: x[0], reverse=True):
            if money is None:
                try:
                    money = float((await cl.me()).get("remaining_budget") or 0)
                except Exception:  # noqa: BLE001
                    money = 0.0
            amt = max(MIN_BUDGET, round((a.get("budget") or cfg(s, "pack_budget")) * 0.5, 2))
            if money < amt:
                note(s, f"💸 {a['name']} окупается, но пополнить нечем (свободно {money:g})")
                break
            try:
                await cl.ad_budget(int(aid), amt, True)
                money -= amt
                note(s, f"💰 {a['name']}: окупается — пополнил на {amt:g}")
                await apply_daily(s, cl, aid)
            except Exception as e:  # noqa: BLE001
                note(s, f"⚠️ {a['name']}: не пополнилось — {e}")
    # 4. нехватка ботов → разведка из резерва
    p = await ap.get(s["k"])
    fresh = [r["u"] for r in (p or {}).get("reserve") or [] if r["u"] not in s["bots"]]
    room = int(cfg(s, "max_scout")) - len(live(s, "scout"))
    lost = sum(1 for b in s["bots"].values() if b.get("bad", 0) >= 2)
    if not budget_mode and s.get("queue") and time.time() - s.get("queue_try", 0) > 3600:
        s["queue_try"] = time.time()
        made = await start_scout(s, cl, [{"u": u} for u in s["queue"]], False)
        if made:
            s["queue"] = [u for u in s["queue"] if not s["bots"].get(u, {}).get("scout")]
    if budget_mode:
        if fresh and lost and not s.get("reserve_queued"):
            s["queue"] = (s.get("queue") or []) + fresh[:lost]
            s["total_bots"] = (s.get("total_bots") or 0) + len(fresh[:lost])
            s["reserve_queued"] = True
            for u in fresh[:lost]:
                s["bots"].setdefault(u, {})
            note(s, f"🧰 Из резерва в очередь волн: {len(fresh[:lost])} ботов")
        return
    if fresh and room > 0 and lost:
        take = fresh[:min(room, lost, 10)]
        for u in take:
            s["bots"][u] = {}
        note(s, f"🧰 Из резерва в разведку: {', '.join('@' + u for u in take)}")
        await start_scout(s, cl, [{"u": u} for u in take], False)


def _step_up(s: dict, a: dict, now: float) -> float:
    """+0.10 на проверке без показов; 30+ мин подряд без показов — 0.15, 60+ — 0.20, 90+ — 0.30."""
    base = cfg(s, "cpm_step")
    dry = (now - a.get("dry_since", now)) / 60
    return base * (3 if dry >= 90 else 2 if dry >= 60 else 1.5 if dry >= 30 else 1)


async def reset_cpm(s: dict, cl) -> str:
    """CPM 0.10 всем объявлениям автопилота (живым и в АФК), подбор цены заново. Сначала синхронизация с Ads,
    чтобы не пропустить объявления, которых бот не знал; после — проверка, что цена правда стала 0.10."""
    try:
        await sync(s, cl)
    except Exception as e:  # noqa: BLE001
        note(s, f"⚠️ синхронизация перед сбросом не удалась: {e}")
    todo = [(aid, a) for aid, a in s["ads"].items() if a.get("state") in ("live", "parked")]
    n, fails = 0, []
    for aid, a in todo:
        ok = False
        for attempt in range(3):
            try:
                await cl.edit_ad(int(aid), cpm=MIN_CPM)
                got = float((await cl.ad(int(aid))).get("cpm") or 0)
                if abs(got - MIN_CPM) < 1e-6:
                    ok = True
                    break
                err = f"Ads оставил CPM {got:g}"
            except Exception as e:  # noqa: BLE001
                err = str(e)
            await asyncio.sleep(1 + attempt)
        if not ok:
            fails.append(f"#{aid}: {err}")
            continue
        a["cpm"], a["ladder"] = MIN_CPM, True
        for f in ("found", "good", "locked", "ladder_off", "ladder_i", "dry_since", "active_since", "v_mark", "t_mark"):
            a.pop(f, None)
        for u in a["bots"]:
            s["bots"].get(u, {}).pop("found", None)
        n += 1
        await asyncio.sleep(0.25)
    msg = f"↩️ CPM 0.10 поставлен у {n} из {len(todo)} объявлений — подбор цены заново"
    if fails:
        msg += f"\n⚠️ Не сбросились ({len(fails)}): " + "; ".join(fails[:8])
    note(s, msg)
    return msg


async def ladder(s: dict, cl) -> None:
    """Подбор цены (разведка и пачки). Старт всегда 0.10.
    Вверх: показов нет — каждые every_min мин +0.10; нет показов 30+ мин — шаг big_step (0.50).
    Вниз: показы пошли — каждые check_min (10) мин −0.10, пока показы прибавляются;
    за check_min мин не прибавились — назад на прошлую рабочую цену и стоп.
    Держим: стоим на найденной цене; stall_min (30) мин без новых показов — нас перебили, +outbid_step."""
    now = time.time()
    ups: list[tuple[float, float]] = []
    for aid, a in live(s, "scout"):  # пачки — отдельно, в pack_ladder
        if a.get("ladder_off"):
            continue
        try:
            info = await cl.ad(int(aid))
        except Exception:  # noqa: BLE001
            continue
        views = int(info.get("views") or 0)
        cur = float(info.get("cpm") or a["cpm"])
        lim, spent_today = float(info.get("daily_budget_limit") or 0), float(info.get("daily_spent_budget") or 0)
        if info.get("is_paused") or info.get("status") != "active" or float(info.get("remaining_budget") or 0) <= 0 \
                or (lim and spent_today >= lim * 0.98):
            a.pop("active_since", None)  # модерация/пауза/нет денег/выбран дневной лимит — время не считаем
            a.pop("dry_since", None)
            a["t_mark"] = now
            continue
        a.setdefault("active_since", now)

        async def set_cpm(new: float, why: str, quiet: bool = False) -> bool:
            try:
                await cl.edit_ad(int(aid), cpm=new)
            except Exception as e:  # noqa: BLE001
                if "FLOOD_WAIT" in str(e):
                    _flood_note(s, str(e))
                else:
                    note(s, f"⚠️ {a['name']}: CPM не сменился — {e}")
                return False
            if quiet:  # подъём «нет показов» — одной строкой на всех в конце
                ups.append((cur, new))
            else:
                note(s, f"🪜 {a['name']}: {why} → CPM {cur:g} → {new:g}")
            a["cpm"] = new
            return True

        if a.get("locked"):  # ---- держим найденную цену
            a.setdefault("v_mark", views)
            a.setdefault("t_mark", now)
            if views > a["v_mark"]:
                a["v_mark"], a["t_mark"] = views, now
                a.pop("outbid_n", None)
                continue
            if (now - a["t_mark"]) / 60 < cfg(s, "stall_min"):
                continue
            a["t_mark"] = now
            n_ob = a.get("outbid_n", 0)  # перебивают подряд — шаг крупнее: +0.10, +0.15, +0.20…
            new = round(min(cfg(s, "cpm_max"), cur + cfg(s, "outbid_step") + 0.05 * n_ob), 2)
            if new > cur and await set_cpm(new, f"{cfg(s, 'stall_min'):g} мин без новых показов (перебивают)"):
                a["outbid_n"] = n_ob + 1
                a["found"] = a["good"] = new
            continue
        if views > 0:  # ---- спуск
            if not a.get("found"):
                a["found"], a["good"], a["v_mark"], a["t_mark"] = cur, cur, views, now
                note(s, f"🎯 {a['name']}: показы пошли при CPM {cur:g} — пробую дешевле")
                if cur <= MIN_CPM + 1e-9:
                    a["locked"] = True
                continue
            if (now - a.get("t_mark", now)) / 60 < cfg(s, "check_min"):
                continue
            grew = views > a.get("v_mark", 0)
            a["v_mark"], a["t_mark"] = views, now
            if grew:
                a["good"] = a["found"] = cur
                new = round(max(MIN_CPM, cur - cfg(s, "cpm_step")), 2)
                if new >= cur:
                    a["locked"] = True
                    note(s, f"🔒 {a['name']}: цена {cur:g} — минимум Telegram, показы идут")
                else:
                    await set_cpm(new, "показы идут")
            else:
                good = a.get("good") or cur
                if good != cur:
                    await set_cpm(good, f"{cfg(s, 'check_min'):g} мин без показов — назад")
                a["found"], a["locked"] = good, True
                note(s, f"🔒 {a['name']}: цена бота {good:g} — держу")
            continue
        # ---- подъём
        a.setdefault("dry_since", a["active_since"])
        i = a.get("ladder_i", 0)
        if (now - a["active_since"]) / 60 < cfg(s, "every_min") * (i + 1):
            continue
        dry = (now - a["dry_since"]) / 60
        step = cfg(s, "cpm_step")
        if cfg(s, "big_step") and dry >= cfg(s, "big_after_min") \
                and (now - a.get("big_mark", a["dry_since"])) / 60 >= cfg(s, "big_after_min"):
            step, a["big_mark"] = cfg(s, "big_step"), now  # каждые 30 мин без показов — один большой шаг +0.50
        new = round(min(cfg(s, "cpm_max"), cur + step), 2)
        a["ladder_i"] = i + 1
        if new <= cur:
            a["ladder_off"] = True
            note(s, f"🪜 {a['name']}: CPM {cur:g} — потолок, показов нет")
            continue
        await set_cpm(new, f"{dry:.0f} мин без показов", quiet=True)
        await asyncio.sleep(0.2)
    if ups:
        lo, hi = min(x[1] for x in ups), max(x[1] for x in ups)
        note(s, f"🪜 Разведка: показов пока нет — поднял CPM у {len(ups)} ботов на +{cfg(s, 'cpm_step'):g} "
                f"(теперь {lo:g}" + (f"–{hi:g}" if hi != lo else "") + ")")


async def rotate(s: dict, cl) -> None:
    if time.time() - s.get("last_rotate", 0) < cfg(s, "rotate_h") * 3600:
        return
    s["last_rotate"] = time.time()
    cand = [(i, a) for i, a in live(s)
            if time.time() - a["created"] > 6 * 3600 and a.get("text") != best_text(s, a.get("cls"))]
    if not cand:
        return

    def score(a):
        st = a["s"]
        return st["regs"] / st["spent"] if st["spent"] else 0
    cand.sort(key=lambda x: score(x[1]))
    for aid, a in cand[:max(1, len(cand) * 3 // 10)]:
        best = best_text(s, a.get("cls"))  # пачке — лучший текст её класса
        try:
            await cl.edit_ad(int(aid), text=_text(s, best))
            note(s, f"✍️ {a['name']}: текст №{a.get('text', 0) + 1} → №{best + 1} (лучший сейчас)")
            a["text"] = best
        except Exception as e:  # noqa: BLE001
            note(s, f"⚠️ {a['name']}: текст не сменился — {e}")
        await asyncio.sleep(0.3)


async def cleanup(s: dict, cl) -> None:
    for aid, a in list(s["ads"].items()):
        if a.get("state") == "retiring" and time.time() - a.get("retired", 0) > 11 * 60 and cfg(s, "autodelete"):
            try:
                if a.pop("refund", None):
                    await refund(cl, aid)
                await cl.delete_ad(int(aid))
                await ad_gone(s, aid, a.get("why") or "удалено автопилотом")
            except Exception as e:  # noqa: BLE001
                if time.time() - a.get("retired", 0) > 6 * 3600:
                    a["state"] = "gone"
                    note(s, f"⚠️ {a['name']}: не удалилось ({e}) — оставил на паузе")


async def tick(s: dict, cl, force: bool = False) -> list[str]:
    n0 = len(s.get("log", []))
    try:
        from . import tonrate
        r = await tonrate.get()
        s["rate"] = {k_: r.get(k_) for k_ in ("usd", "rub", "src", "t", "err")}
    except Exception:  # noqa: BLE001
        pass
    if time.time() - s.get("_last_sync", 0) > 900:  # сверка с Ads и чистка дублей — сами, раз в 15 минут
        s["_last_sync"] = time.time()
        try:
            await dedupe(s, cl)
        except Exception as e:  # noqa: BLE001
            note(s, f"⚠️ сверка с Ads: {e}")
    now_ = time.time()
    for u, b in s["bots"].items():  # холд закончился — бот снова в очередь разведки
        if b.get("cool_until") and b["cool_until"] < now_:
            for f in ("cool_until", "cls", "found", "done", "scout", "parked", "rechecked"):
                b.pop(f, None)
            b["bad"] = 0
            if u not in (s.get("queue") or []):
                s.setdefault("queue", []).append(u)
            note(s, f"🧊 @{u}: холд закончился — снова в разведку")
    s["mode"] = "budget"
    await adtexts.load_rules()
    if s.get("bd") and time.time() - s.get("_tt_ts", 0) > 6 * 3600:  # тексты из тарифов Bedolaga — раз в 6 ч
        s["_tt_ts"] = time.time()
        try:
            await tariff_texts(s)
        except Exception as e:  # noqa: BLE001
            if not s.get("_tt_err"):
                note(s, f"⚠️ Тексты из тарифов Bedolaga не собрал: {e} (нужен SSH к серверу бота — 🤖 Bedolaga)")
            s["_tt_err"] = str(e)[:100]
        else:
            s.pop("_tt_err", None)
    _bad_texts_off(s)
    queue_rechecks(s)
    pack_farm_check(s)
    queue_rescout(s)
    if not s.get("queue") and not s.get("wave_ads"):  # очередь пуста — добрать непроверенных ботов пресета
        p = await ap.get(s["k"]) or {}
        busy = {u for a_ in s["ads"].values() if a_.get("state") in ("live", "parked") for u in a_["bots"]}
        fresh = [u for u in preset_bots(p) if u not in busy and not s["bots"].get(u, {}).get("cls")
                 and s["bots"].get(u, {}).get("bad", 0) < 2 and not s["bots"].get(u, {}).get("removed")]
        if fresh:
            s["queue"] = list(dict.fromkeys(fresh))
            note(s, f"🌊 В очереди было пусто — добавил {len(s['queue'])} непроверенных ботов пресета")
    await retry_later(s, cl)
    await collect(s, cl)
    await pack_ladder(s, cl)
    if s.get("mode") == "budget":
        await budget_step(s, cl)
    await decide(s, cl)
    await rotate(s, cl)
    await cleanup(s, cl)
    s["last_tick"] = time.time()
    return [x[1] for x in s["log"][n0:]]


_LOCKS: dict[str, asyncio.Lock] = {}


def lock(k: str) -> asyncio.Lock:
    """Один автопилот — одна запись состояния за раз (иначе повторные нажатия плодят дубли объявлений)."""
    return _LOCKS.setdefault(str(k), asyncio.Lock())


async def _prof_of(s: dict, k: str):
    """Профиль Ads автопилота. Профиль удалили/пересоздали (новый токен) — переезжаем на единственный оставшийся."""
    p = await db.get(db.AdsProfile, int(s["pid"]))
    if p:
        return p
    rest = await db.all_(db.AdsProfile)
    if len(rest) == 1:
        note(s, f"🔄 Профиль Ads #{s['pid']} удалён — работаю через «{rest[0].name}»")
        s["pid"] = rest[0].id
        await save(k, s)
        return rest[0]
    if s.get("on"):
        s["on"] = False
        note(s, "⏸ Профиль Ads удалён — автопилот на паузе. Открой его из нужного профиля и включи.")
        await save(k, s)
    raise AdsError("Профиль не найден")


async def loop(bot: Bot) -> None:
    from . import dest
    from .handlers.ads import client
    await asyncio.sleep(90)
    while True:
        try:
            for k in list((await ap.all_()).keys()):
                async with lock(k):  # кнопки и автопилот не пишут состояние одновременно
                    s = await load(k)
                    if s and (s.get("purge") or (not s.get("on") and any(a.get("state") == "retiring"
                                                                             for a in s["ads"].values()))) \
                            and time.time() - s.get("_last_clean", 0) > 120:
                        s["_last_clean"] = time.time()  # выключенный автопилот всё равно доудаляет выключенные объявления
                        try:
                            cl_ = client(await _prof_of(s, k))
                            await purge_tick(s, cl_)
                            await cleanup(s, cl_)
                        except Exception:  # noqa: BLE001
                            log.exception("чистка %s", k)
                        await save(k, s)
                    if not s or not s.get("on"):
                        continue
                    full = time.time() - s.get("last_tick", 0) >= cfg(s, "interval_min") * 60 - 5
                    climbing = any(not a.get("locked") and not a.get("ladder_off")
                                   for _, a in live(s) if a["kind"] == "scout" or a.get("ladder"))
                    if not full and not climbing:
                        continue
                    try:
                        from .tgads import Cached, flood_left
                        from .handlers.ads import load_gap
                        await load_gap()
                        raw = client(await _prof_of(s, k))
                        if flood_left(raw.token) > 30:  # Telegram попросил подождать — вообще не стучимся
                            continue
                        cl = Cached(raw)
                        await cl.prefetch([x for x, a in s["ads"].items() if a.get("state") in ("live", "parked")])
                        n0 = len(s.get("log", []))
                        await ladder(s, cl)
                        lines = [x[1] for x in s["log"][n0:]]
                        if full:
                            lines += await tick(s, cl)
                    except Exception as e:  # noqa: BLE001
                        log.exception("автопилот %s", k)
                        note(s, f"⚠️ сбой тика: {e}")
                        s["last_tick"] = time.time()
                        lines = []
                    await save(k, s)
                lines = [x for x in lines if not x.startswith(("🏷", "🪜", "🎯"))]  # мелочь — только в лог
                if lines:
                    p = await ap.get(k)
                    try:
                        d = await dest.get("ads")
                        from .ui import h
                        await bot.send_message(d["chat"], f"🤖 <b>Автопилот Ads · {h((p or {}).get('name', k))}</b>\n"
                                               + "\n".join(h(x) for x in lines[:30]), message_thread_id=d["thread"],
                                               disable_notification=not any(x.startswith("📦 Пачка") for x in lines))
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            log.exception("цикл автопилота")
        await asyncio.sleep(TICK)


# ------------------------------------------------------------------ 🔗 слияние двух автопилотов
_BOT_RANK = ("pack", "cls", "found", "scout", "parked")


def _richer(a: dict, b: dict) -> dict:
    """Из двух записей об одном боте — та, где больше узнали (в пачке > с классом > с ценой > в разведке)."""
    def score(x):
        return tuple(bool(x.get(f)) for f in _BOT_RANK) + (x.get("views") or 0,)
    best, other = (a, b) if score(a) >= score(b) else (b, a)
    return {**other, **best}


async def merge(into: str, frm: str) -> str:
    """Слить пресет и автопилот frm в into: новые боты добавляются, у общих — сохраняется лучшее, объявления,
    пачки, статистика, тексты и очередь переезжают; frm удаляется. Дубли объявлений потом убирает сверка."""
    pa, pb = await ap.get(into), await ap.get(frm)
    if not pa or not pb:
        raise ValueError("пресета нет")
    sa, sb = await load(into), await load(frm)
    if sa and sb and sa.get("bd") and sb.get("bd") and sa["bd"] != sb["bd"]:
        raise ValueError("у автопилотов разные боты Bedolaga — статистика кампаний не сойдётся, слить нельзя")
    # пресет: боты и резерв
    pa["banned"] = list(dict.fromkeys((pa.get("banned") or []) + (pb.get("banned") or [])))
    bans = {x.lower() for x in pa["banned"]}  # кого убрали в одном — нет и в общем
    have = {b["u"].lower() for g in pa["groups"] for b in g["bots"]}
    new_bots = [b["u"] for g in pb["groups"] for b in g["bots"] if b["u"].lower() not in have | bans]
    common = len({b["u"].lower() for g in pb["groups"] for b in g["bots"]} & have)
    keep_banned = list(pa["banned"])
    ap.add_bots(pa, new_bots)
    pa["banned"] = keep_banned
    for g in pa["groups"]:
        g["bots"] = [b for b in g["bots"] if b["u"].lower() not in bans]
    pa["groups"] = [g for g in pa["groups"] if g["bots"]]
    used = {b["u"].lower() for g in pa["groups"] for b in g["bots"]}
    pa["reserve"] = [r for r in (pa.get("reserve") or []) + (pb.get("reserve") or []) if r["u"].lower() not in used]
    await ap.save(into, pa)
    moved_ads = 0
    if sb:
        if not sa:  # у основного автопилота ещё нет — переносим целиком
            sb["k"] = into
            await save(into, sb)
        else:
            # тексты: новые id, ссылки объявлений — на новые id
            seen = {t["text"].strip(): t["id"] for t in sa["texts"]}
            nid = max([t["id"] for t in sa["texts"]] + [-1]) + 1
            remap = {}
            for t in sb.get("texts") or []:
                tk = t["text"].strip()
                if tk in seen:
                    remap[t["id"]] = seen[tk]
                    continue
                remap[t["id"]] = nid
                sa["texts"].append({**t, "id": nid})
                seen[tk], nid = nid, nid + 1
            for aid, a in (sb.get("ads") or {}).items():
                if aid in sa["ads"]:
                    continue
                if a.get("text") in remap:
                    a["text"] = remap[a["text"]]
                sa["ads"][aid] = a
                moved_ads += 1
            for u, b in (sb.get("bots") or {}).items():
                sa["bots"][u] = _richer(sa["bots"][u], b) if u in sa["bots"] else b
            busy = {u for a in sa["ads"].values() if a.get("state") in ("live", "parked") for u in a["bots"]}
            q = list(dict.fromkeys((sa.get("queue") or []) + (sb.get("queue") or [])))
            sa["queue"] = [u for u in q if u not in busy and not sa["bots"].get(u, {}).get("cls")]
            sa["wave_ads"] = list(dict.fromkeys((sa.get("wave_ads") or []) + (sb.get("wave_ads") or [])))
            for k_, v in (sb.get("hist") or {}).items():
                sa.setdefault("hist", {}).setdefault(k_, v)
            sa.setdefault("purge", {}).update(sb.get("purge") or {})
            sa["total_bots"] = (sa.get("total_bots") or 0) + (sb.get("total_bots") or 0) - common
            sa["checked"] = (sa.get("checked") or 0) + (sb.get("checked") or 0)
            sa["log"] = sorted((sa.get("log") or []) + (sb.get("log") or []))[-300:]
            sa["bd"] = sa.get("bd") or sb.get("bd")
            sa["on"] = bool(sa.get("on") or sb.get("on"))
            sa["_last_sync"] = 0  # при следующей проверке — сверка с Ads и чистка дублей
            note(sa, f"🔗 Слит с «{pb['name']}»: новых ботов {len(new_bots)}, общих {common}, объявлений перенесено {moved_ads}")
            await save(into, sa)
        await db.set_setting(key(frm), None)
    await ap.remove(frm)
    return (f"🔗 «{pb['name']}» → «{pa['name']}»: новых ботов {len(new_bots)}, общих {common}"
            + (f", объявлений и пачек перенесено {moved_ads}" if sb and sa else "") + ". Второй пресет удалён.")


def reset_stats(s: dict) -> str:
    """Обнулить статистику (показы/клики/траты/регистрации/доход). Объявления, классы и цены остаются."""
    z = {f: 0 for f in ("spent", "views", "clicks", "regs", "paid", "revenue")}
    for a in s["ads"].values():
        a["base"] = {**(a.get("base") or {}), **{f: (a.get("base") or {}).get(f, 0) + (a["s"].get(f) or 0) for f in z}}
        a["s"] = dict(z)
    for t in s.get("texts") or []:
        t.update(z)
    for b in s.get("bots", {}).values():
        for f in ("spent", "views", "clicks", "regs"):
            b.pop(f, None)
    s["hist"], s["log"] = {}, []
    note(s, "📉 Статистика обнулена — считаю заново")
    return "📉 Статистика обнулена: объявления, пачки и найденные цены на месте, цифры — с нуля."


# ------------------------------------------------------------------ 💲 цены ботов и ручная сборка пачки
def price_groups(s: dict, step: float = 0.05) -> list[tuple[float, list[str]]]:
    """Боты по найденной цене (CPM, при которой пошли показы), округлённой до step: [(цена, [боты])], дешёвые сверху."""
    g: dict[float, list[str]] = {}
    for u, b in s["bots"].items():
        if b.get("found") and not b.get("removed") and b.get("bad", 0) < 2:
            g.setdefault(round(round(float(b["found"]) / step) * step, 2), []).append(u)
    return sorted(g.items())


async def make_pack(s: dict, cl, bots: list[str], cpm: float | None = None) -> str:
    """Собрать пачку вручную из выбранных ботов (обычно — одной цены). Класс — по цене, бюджет — по классу."""
    bots = [u for u in bots if not s["bots"].get(u, {}).get("pack")]
    if len(bots) < 2:
        return "Свободных ботов (не в пачке) меньше двух — собирать нечего."
    cpm = max(MIN_CPM, round(cpm or max(float(s["bots"][u].get("found") or MIN_CPM) for u in bots), 2))
    c = _cls_by_found(s, cpm)
    nums = [int(m_.group(1)) for a in s["ads"].values() if a["kind"] == "pack"
            for m_ in [re.search(r"#(\d+)", a.get("name") or "")]
            if m_ and (a.get("cls") == c or (a.get("name") or "").startswith(CLS[c]))]
    n = max(nums, default=0) + 1
    want = class_budget(s, c)
    try:
        money = float((await cl.me()).get("remaining_budget") or 0)
    except Exception:  # noqa: BLE001
        money = 0.0
    pb = want if money >= want else (math.floor(money * 100) / 100 if money >= MIN_BUDGET else 0)
    aid = await _create(s, cl, f"{CLS[c]} #{n}", bots, cpm, pb, "pack", best_text(s, c), s.get("uname"))
    if not aid:
        return "❌ Пачку не создал — причина в логе."
    s["ads"][aid].update({"cls": c, "want": want, "ladder": True, "found": cpm, "manual": True})
    for u in bots:
        b = s["bots"].setdefault(u, {})
        b["pack"], b["cls"] = aid, c
        sc = b.get("scout")
        if sc and s["ads"].get(sc, {}).get("state") == "live":
            await retire(s, cl, sc, "бот переехал в пачку")
    note(s, f"📦 Пачка {CLS[c]} #{n} (собрана вручную): {len(bots)} ботов, CPM {cpm:g}, бюджет {pb:g}"
            + (f" из {want:g}" if pb < want else "") + " — " + ", ".join("@" + u for u in bots))
    return f"📦 Собрал {CLS[c]} #{n}: {len(bots)} ботов, CPM {cpm:g}, бюджет {pb:g} TON" + \
        (f" (доложу до {want:g}, как появятся деньги)" if pb < want else "")
