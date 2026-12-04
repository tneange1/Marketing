"""Web API бота Bedolaga (X-API-Key = WEB_API_DEFAULT_TOKEN): рекламные кампании для отслеживания.
Сначала по HTTPS через домен вебхуков (там весь :8080 бота), если не вышло — через SSH изнутри контейнера."""
import json
import shlex

import httpx

from . import crypto, db, proxy, ssh


class BdError(Exception):
    pass


async def _via_ssh(b: db.Bedolaga, method: str, path: str, body: dict | None):
    s = await db.get(db.Server, b.server_id) if b.server_id else None
    if not s:
        raise BdError("у бота Bedolaga не привязан сервер")
    ct = (await proxy.containers(s)).get("bot", "remnawave_bot")
    py = ("import json,sys,urllib.request as u;"
          "r=u.Request('http://127.0.0.1:8080'+sys.argv[1],data=(sys.argv[3].encode() if sys.argv[3] else None),"
          "method=sys.argv[2],headers={'X-API-Key':sys.argv[4],'Content-Type':'application/json'});"
          "\ntry:\n print(u.urlopen(r,timeout=20).read().decode())\n"
          "except u.HTTPError as e:\n print(json.dumps({'_status':e.code,'_body':e.read().decode()[:500]}))")
    cmd = (f"docker exec {shlex.quote(ct)} python -c {shlex.quote(py)} {shlex.quote(path)} {method} "
           f"{shlex.quote(json.dumps(body) if body else '')} {shlex.quote(crypto.dec(b.web_api_token_enc))}")
    code, out = await ssh.run(s, cmd, timeout=60)
    if code == 0 and not out.strip():
        return {}  # 204 No Content
    try:
        d = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise BdError(f"нет ответа от Web API Bedolaga: {out.strip()[-200:]}") from None
    if isinstance(d, dict) and "_status" in d:
        raise BdError(f"HTTP {d['_status']}: {d['_body'][:200]}")
    return d


async def call(b: db.Bedolaga, method: str, path: str, body: dict | None = None):
    if not b.web_api_token_enc:
        raise BdError("у бота Bedolaga нет токена Web API (WEB_API_DEFAULT_TOKEN)")
    if b.hooks_domain:
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.request(method, f"https://{b.hooks_domain}{path}", json=body,
                                    headers={"X-API-Key": crypto.dec(b.web_api_token_enc)})
            if r.status_code == 204:
                return {}
            if r.status_code < 500 and r.headers.get("content-type", "").startswith("application/json"):
                if r.status_code >= 400:
                    raise BdError(f"HTTP {r.status_code}: {r.text[:200]}")
                return r.json()
        except httpx.HTTPError:
            pass
    return await _via_ssh(b, method, path, body)


async def create_campaign(b: db.Bedolaga, name: str, param: str) -> dict:
    try:
        return await call(b, "POST", "/campaigns", {"name": name[:255], "start_parameter": param, "bonus_type": "none"})
    except BdError as e:
        if "already exists" not in str(e):
            raise
    # Bedolaga пишет в created_by id API-токена (внешний ключ на users) → IntegrityError, и отвечает
    # «start_parameter already exists», хотя дубля нет. Если метка правда занята — берём ту кампанию,
    # иначе создаём кампанию их же кодом внутри контейнера бота, с created_by = NULL.
    for c in (await campaigns(b)).values():
        if c.get("start_parameter") == param:
            return c
    return await _create_inside(b, name, param)


async def _create_inside(b: db.Bedolaga, name: str, param: str) -> dict:
    s = await db.get(db.Server, b.server_id) if b.server_id else None
    if not s:
        raise BdError("Web API Bedolaga не создаёт кампанию (их баг с created_by), а сервер бота не привязан")
    ct = (await proxy.containers(s)).get("bot", "remnawave_bot")
    py = ("import asyncio,json,sys\n"
          "from app.database.database import AsyncSessionLocal\n"
          "from app.database.crud.campaign import create_campaign\n"
          "async def m():\n"
          " async with AsyncSessionLocal() as d:\n"
          "  c=await create_campaign(d,name=sys.argv[1],start_parameter=sys.argv[2],bonus_type='none')\n"
          "  print(json.dumps({'id':c.id,'start_parameter':c.start_parameter,'name':c.name}))\n"
          "asyncio.run(m())\n")
    cmd = (f"docker exec -w /app {shlex.quote(ct)} python -c {shlex.quote(py)} "
           f"{shlex.quote(name[:255])} {shlex.quote(param)} 2>&1 | tail -n 3")
    _, out = await ssh.run(s, cmd, timeout=90)
    for line in reversed(out.strip().splitlines()):
        try:
            d = json.loads(line)
            if isinstance(d, dict) and d.get("id"):
                return d
        except ValueError:
            continue
    raise BdError("не создал кампанию в Bedolaga: " + out.strip()[-200:])


async def delete_campaign(b: db.Bedolaga, cid: int) -> None:
    try:
        await call(b, "DELETE", f"/campaigns/{int(cid)}")
    except BdError as e:
        if "404" not in str(e):
            raise


async def campaigns(b: db.Bedolaga) -> dict[int, dict]:
    out, off = {}, 0
    while True:
        r = await call(b, "GET", f"/campaigns?limit=200&offset={off}")
        for c in r.get("items") or []:
            out[c["id"]] = c
        off += 200
        if off >= (r.get("total") or 0):
            return out


async def bot_username(b: db.Bedolaga) -> str:
    tok = crypto.dec(b.bot_token_enc) if b.bot_token_enc else ""
    if not tok:
        raise BdError("нет токена бота Bedolaga")
    async with httpx.AsyncClient(timeout=15) as c:
        r = (await c.get(f"https://api.telegram.org/bot{tok}/getMe")).json()
    if not r.get("ok"):
        raise BdError("Telegram не принял токен бота Bedolaga")
    return r["result"]["username"]


_OFFER_PY = """
import asyncio, json
from app.config import settings
from app.database.database import AsyncSessionLocal
async def m():
    out = {"mode": getattr(settings, "SALES_MODE", "classic"), "tariffs": [], "classic": {}, "promo": None}
    dis = str(getattr(settings, "TRIAL_DISABLED_FOR", "none"))
    if dis not in ("telegram", "all") and int(getattr(settings, "TRIAL_DURATION_DAYS", 0) or 0) > 0 \\
            and not getattr(settings, "TRIAL_PAYMENT_ENABLED", False):
        out["trial"] = {"days": settings.TRIAL_DURATION_DAYS, "gb": getattr(settings, "TRIAL_TRAFFIC_LIMIT_GB", None),
                        "devices": getattr(settings, "TRIAL_DEVICE_LIMIT", None)}
    for d in (14, 30, 60, 90, 180, 360):
        v = getattr(settings, f"PRICE_{d}_DAYS", None)
        if v:
            out["classic"][str(d)] = v / 100
    out["classic_gb"] = getattr(settings, "DEFAULT_TRAFFIC_LIMIT_GB", None)
    out["classic_devices"] = getattr(settings, "DEFAULT_DEVICE_LIMIT", None)
    async with AsyncSessionLocal() as db:
        default = None
        try:  # промо-группа, в которую попадает новый пользователь (из рекламы)
            from app.database.crud.promo_group import get_default_promo_group
            default = await get_default_promo_group(db)
        except Exception as e:
            out["promo_error"] = str(e)[:150]
        def disc(d):
            try:
                return int(default.get_discount_percent("period", int(d))) if default else 0
            except Exception:
                return 0
        if default:
            out["promo"] = {"id": default.id, "name": default.name}
        out["classic_disc"] = {d: disc(d) for d in out["classic"]}
        try:
            from app.database.crud.tariff import get_all_tariffs
            try:
                ts = await get_all_tariffs(db, include_inactive=False)
            except TypeError:
                ts = await get_all_tariffs(db)
            for t in ts:
                if not getattr(t, "is_active", True):
                    continue
                allowed = [g.id for g in (getattr(t, "allowed_promo_groups", None) or [])]
                if allowed and default and default.id not in allowed:
                    continue  # новому пользователю этот тариф не виден
                prices = {k: v / 100 for k, v in (t.period_prices or {}).items() if v}
                out["tariffs"].append({"name": t.name, "desc": (t.description or "")[:200], "gb": t.traffic_limit_gb,
                                       "devices": t.device_limit, "prices": prices,
                                       "disc": {k: disc(k) for k in prices},
                                       "trial": bool(getattr(t, "is_trial_available", False))})
        except Exception as e:
            out["tariffs_error"] = str(e)[:200]
    print("##OFFER " + json.dumps(out, ensure_ascii=False))
asyncio.run(m())
"""


async def offer(b: db.Bedolaga) -> dict:
    """Тарифы и пробный период бота Bedolaga — из его же кода внутри контейнера (в Web API тарифов нет)."""
    s = await db.get(db.Server, b.server_id) if b.server_id else None
    if not s:
        raise BdError("у бота Bedolaga не привязан сервер — тарифы читать неоткуда")
    ct = (await proxy.containers(s)).get("bot", "remnawave_bot")
    _, out = await ssh.run(s, f"docker exec -w /app {shlex.quote(ct)} python -c {shlex.quote(_OFFER_PY)} 2>&1 | tail -n 5",
                           timeout=90)
    for line in out.splitlines():
        if line.startswith("##OFFER "):
            return json.loads(line[8:])
    raise BdError("не прочитал тарифы: " + out.strip()[-200:])


_STATS_PY = """
import asyncio, json, sys
from app.database.database import AsyncSessionLocal
from app.database.crud.campaign import get_campaign_statistics
async def m():
    out = {}
    async with AsyncSessionLocal() as db:
        for cid in [int(x) for x in sys.argv[1].split(",") if x]:
            try:
                st = await get_campaign_statistics(db, cid)
            except Exception as e:
                out[cid] = {"error": str(e)[:100]}
                continue
            out[cid] = {"regs": st.get("registrations") or 0, "paid": st.get("paid_users_count") or 0,
                        "conv": st.get("conversion_count") or 0, "rate": st.get("conversion_rate") or 0,
                        "revenue": (st.get("total_revenue_kopeks") or 0) / 100,
                        "trials": st.get("trial_users_count") or 0}
    print("##STATS " + json.dumps(out))
asyncio.run(m())
"""


async def stats(b: db.Bedolaga, ids: list[int]) -> dict[int, dict]:
    """Полная статистика кампаний их же кодом: регистрации, покупки (paid), конверсия, доход ₽, триалы."""
    ids = sorted({int(i) for i in ids if i})
    if not ids:
        return {}
    s = await db.get(db.Server, b.server_id) if b.server_id else None
    if not s:
        raise BdError("у бота Bedolaga не привязан сервер")
    ct = (await proxy.containers(s)).get("bot", "remnawave_bot")
    _, out = await ssh.run(s, f"docker exec -w /app {shlex.quote(ct)} python -c {shlex.quote(_STATS_PY)} "
                              f"{','.join(map(str, ids))} 2>&1 | tail -n 3", timeout=120)
    for line in out.splitlines():
        if line.startswith("##STATS "):
            return {int(k): v for k, v in json.loads(line[8:]).items()}
    raise BdError("не прочитал статистику кампаний: " + out.strip()[-200:])
