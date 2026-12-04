"""🤖 Авто-CPM для Telegram Ads.

Каждые interval_min минут бот смотрит, сколько показов набрало объявление с прошлой проверки
(разница счётчика views из getAdsById):
  • показов ≤ low_views  → CPM + step_up   (не выше max_cpm);
  • показов ≥ high_views → CPM − step_down (не ниже min_cpm; high_views = 0 — не снижать);
  • между ними — CPM не трогаем.
Шаг — в валюте аккаунта или в процентах от текущего CPM. Пропускаем проверку, если объявление
не активно (пауза, модерация, отклонено), кончился бюджет или выбран дневной лимит — иначе 0 показов
поднимали бы CPM зря.
"""
import asyncio
import json
import logging
import time

from aiogram import Bot

from . import config, crypto, db
from .tgads import PREC, Ads, AdsError, money

log = logging.getLogger("adsauto")
TICK = 60
HISTORY = 40


def hist(r: db.AdsAuto) -> list[dict]:
    try:
        return json.loads(r.history) if r.history else []
    except ValueError:
        return []


def _push(r: db.AdsAuto, ev: dict) -> None:
    h = hist(r)
    h.append({"t": int(time.time()), **ev})
    r.history = json.dumps(h[-HISTORY:], ensure_ascii=False)


def _round(v: float, cur: str | None) -> float:
    return round(v, PREC.get(cur or "", 2))


def decide(r: db.AdsAuto, cpm: float, views: int, cur: str | None) -> tuple[float, str]:
    """→ (новый CPM, причина). Новый == старый — ничего не меняем."""
    step = 10 ** -PREC.get(cur or "", 2)
    if views <= r.low_views:
        delta = cpm * r.step_up / 100 if r.pct else r.step_up
        new = _round(cpm + max(delta, step), cur)
        if r.max_cpm and new > r.max_cpm:
            new = _round(r.max_cpm, cur)
        why = f"за {r.interval_min} мин {views} показов (≤ {r.low_views}) → поднимаю"
        if new <= cpm:
            return cpm, f"{views} показов — поднял бы, но упёрся в максимум {r.max_cpm}"
        return new, why
    if r.high_views and views >= r.high_views:
        delta = cpm * r.step_down / 100 if r.pct else r.step_down
        new = _round(cpm - max(delta, step), cur)
        if new < r.min_cpm:
            new = _round(r.min_cpm, cur)
        if new >= cpm:
            return cpm, f"{views} показов — снизил бы, но упёрся в минимум {r.min_cpm}"
        return new, f"за {r.interval_min} мин {views} показов (≥ {r.high_views}) → снижаю"
    return cpm, f"{views} показов — в норме, CPM не трогаю"


async def run_rule(r: db.AdsAuto, bot: Bot | None = None, force: bool = False) -> str:
    """Одна проверка правила. Возвращает строку-итог (она же в r.state)."""
    p = await db.get(db.AdsProfile, r.profile_id)
    if not p:
        r.enabled, r.state = False, "профиль удалён — выключено"
        await db.save(r)
        return r.state
    cl = Ads(crypto.dec(p.token_enc), p.account_id)
    now = time.time()
    try:
        a = await cl.ad(r.ad_id, target=False)
    except AdsError as e:
        if "NOT_FOUND" in str(e):  # объявление удалили в Ads — правило убираем
            await db.delete(r)
            return "объявления больше нет — правило удалено"
        r.last_check, r.state = now, f"⚠️ API: {e}"
        await db.save(r)
        return r.state
    prev_state = r.state or ""
    cur, cpm, total = a.get("currency"), float(a.get("cpm") or 0), int(a.get("views") or 0)
    prev = r.last_views
    r.last_check, r.last_views = now, total
    skip = None
    if a.get("is_paused") or a.get("status") != "active":
        skip = f"объявление не активно ({a.get('status')}{', пауза' if a.get('is_paused') else ''}) — жду"
    elif float(a.get("remaining_budget") or 0) <= 0:
        skip = "бюджет объявления кончился — жду пополнения"
    elif a.get("daily_budget_limit") and float(a.get("daily_spent_budget") or 0) >= float(a["daily_budget_limit"]) * 0.98:
        skip = "дневной лимит выбран — до завтра не трогаю"
    elif prev is None or prev > total:
        skip = f"первая проверка: запомнил {total} показов, сравню через {r.interval_min} мин"
    if skip:
        r.state = skip
        await db.save(r)
        return skip
    views = total - prev
    new, why = decide(r, cpm, views, cur)
    if new == cpm:
        r.state = why
        _push(r, {"views": views, "cpm": cpm, "note": why})
        await db.save(r)
        if bot and r.notify in ("all", "limits") and "упёрся" in why and "упёрся" not in prev_state:
            await _notify(bot, p, a, why)
        return why
    try:
        a2 = await cl.edit_ad(r.ad_id, cpm=new)
    except AdsError as e:
        r.state = f"⚠️ не смог сменить CPM: {e}"
        _push(r, {"views": views, "cpm": cpm, "note": r.state})
        await db.save(r)
        return r.state
    line = f"{why}: {money(cpm, cur)} → {money(new, cur)}"
    if a2 and a2.get("status") in ("in_review", "ready_for_review"):
        line += f" (Telegram отправил объявление на модерацию: {a2.get('status')})"
    r.state = line
    _push(r, {"views": views, "cpm": cpm, "new": new, "note": why})
    await db.save(r)
    if bot and r.notify == "all":
        await _notify(bot, p, a, line)
    return line


async def _notify(bot: Bot, p: db.AdsProfile, a: dict, text: str) -> None:
    from .ui import h, kb
    try:
        await bot.send_message(config.OWNER_ID, f"🤖 <b>Авто-CPM</b> · {h(p.name)} · {h(a.get('title', ''))}\n{h(text)}",
                               reply_markup=kb([("📢 Объявление", f"ads:a:{p.id}:{a['ad_id']}")]),
                               disable_notification=True)
    except Exception:  # noqa: BLE001
        log.exception("уведомление авто-CPM")


async def loop(bot: Bot) -> None:
    from . import runtime
    while True:
        if runtime.mode in ("switching", "migrated") or runtime.is_migrated():
            await asyncio.sleep(TICK)  # бот переезжает/переехал — CPM правит новый экземпляр
            continue
        try:
            now = time.time()
            for r in await db.all_(db.AdsAuto, db.AdsAuto.enabled.is_(True)):
                if r.last_check is None or now - r.last_check >= r.interval_min * 60 - 5:
                    try:
                        await run_rule(r, bot)
                    except Exception:  # noqa: BLE001
                        log.exception("правило авто-CPM %s", r.id)
        except Exception:  # noqa: BLE001
            log.exception("цикл авто-CPM")
        await asyncio.sleep(TICK)
