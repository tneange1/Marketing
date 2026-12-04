"""Курс TON → USD и RUB.

Основной источник — P2P-рынок Wallet (https://docs.walt.io/p2p): POST /p2p/integration-api/v1/item/online
с ключом X-API-Key (ключ создаётся в Wallet: P2P Маркет → Мой профиль → API-ключи), цены обновляются ~раз в 30 с.
Берём объявления продажи TON (side=SELL) и медиану 5 самых дешёвых — сколько реально стоит купить TON.
Без ключа или при ошибке — запасной источник (CoinGecko) плюс наценка P2P из настроек (по умолчанию +5 ₽).
"""
import json
import statistics
import time

import httpx

from . import crypto, db

P2P_URLS = ("https://p2p.walletbot.me", "https://p2p.walt.io")
PATH = "/p2p/integration-api/v1/item/online"
TTL = 300
_cache: dict = {}


async def key() -> str | None:
    raw = await db.setting("wallet_p2p_key")
    return crypto.dec(raw) if raw else None


async def set_key(k: str | None) -> None:
    await db.set_setting("wallet_p2p_key", crypto.enc(k) if k else None)


async def markup() -> float:
    try:
        return float(await db.setting("ton_rub_markup") or 5)
    except ValueError:
        return 5.0


async def _p2p(fiat: str, api_key: str) -> float:
    body = {"cryptoCurrency": "TON", "fiatCurrency": fiat, "side": "SELL", "page": 1, "pageSize": 20}
    err = None
    for base in P2P_URLS:
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.post(base + PATH, json=body, headers={"X-API-Key": api_key, "accept": "application/json"})
            if r.status_code == 401:
                raise RuntimeError("Wallet P2P: неверный API-ключ")
            d = r.json()
            items = d.get("data") or []
            prices = sorted(float(i["price"]) for i in items if i.get("price") and i.get("isOnline", True))
            if not prices:
                raise RuntimeError(f"Wallet P2P: нет объявлений TON/{fiat} ({d.get('status') or r.status_code})")
            return statistics.median(prices[:5])
        except (httpx.HTTPError, ValueError, KeyError) as e:
            err = e
    raise RuntimeError(f"Wallet P2P недоступен: {err}")


async def _gecko() -> tuple[float, float]:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get("https://api.coingecko.com/api/v3/simple/price",
                        params={"ids": "the-open-network", "vs_currencies": "usd,rub"})
    d = r.json()["the-open-network"]
    return float(d["usd"]), float(d["rub"])


async def get(force: bool = False) -> dict:
    """{"usd", "rub", "src", "t", "err"?} — кэш 5 минут; последний удачный курс хранится в базе."""
    if not force and _cache and time.time() - _cache.get("t", 0) < TTL:
        return _cache
    out, errs = None, []
    k = await key()
    if k:
        try:
            rub = await _p2p("RUB", k)
            try:
                usd = await _p2p("USD", k)
            except RuntimeError:
                usd = None
            out = {"usd": usd, "rub": rub, "src": "Wallet P2P", "t": time.time()}
        except RuntimeError as e:
            errs.append(str(e))
    if not out:
        try:
            usd, rub = await _gecko()
            m = await markup()
            out = {"usd": usd, "rub": rub + m, "src": f"CoinGecko + наценка {m:g} ₽", "t": time.time()}
        except Exception as e:  # noqa: BLE001
            errs.append(f"CoinGecko: {e}")
    if not out:  # совсем нет сети — последний сохранённый
        raw = await db.setting("ton_rate_last")
        out = json.loads(raw) if raw else {"usd": None, "rub": None, "src": "нет данных", "t": 0}
        out["stale"] = True
    else:
        await db.set_setting("ton_rate_last", json.dumps(out))
    if errs:
        out["err"] = "; ".join(errs)
    _cache.clear()
    _cache.update(out)
    return out


def roi(spent_ton: float, revenue_rub: float, rate_rub: float | None) -> dict:
    """Траты в ₽, прибыль и окупаемость (%)."""
    if not rate_rub or not spent_ton:
        return {"spent_rub": None, "profit": None, "roi": None}
    sr = spent_ton * rate_rub
    return {"spent_rub": sr, "profit": revenue_rub - sr, "roi": (revenue_rub - sr) / sr * 100}
