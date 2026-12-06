"""Telegram Ads API (https://ads.telegram.org/docs/api): https://promoteapi.telegram.org/<method>,
Authorization: Bearer <token>, ответ {ok, result | error}. Денежные методы — с Idempotency-Key."""
import json
import re
import uuid

import httpx

BASE = "https://promoteapi.telegram.org"
CUR = {"EUR": "€", "TON": "💎", "XTR": "⭐️"}
PREC = {"EUR": 2, "TON": 2, "XTR": 0}  # точность cpm и бюджетов
STATUS = {"active": "🟢 активно", "on_hold": "⏸ на паузе", "stopped": "⏹ остановлено", "in_review": "🔎 на модерации",
          "declined": "⛔️ отклонено", "ready_for_review": "📨 готово к модерации"}
PLACEMENT = {"channel_post": "📢 в каналах", "bot_banner": "🤖 в ботах", "search_result": "🔍 в поиске",
             "video_banner": "🎬 видео-баннер"}
BUTTONS = ["subscribe", "view", "read", "learn_more", "download", "open", "sign_up", "buy", "order", "play", "try",
           "leave_request"]
DEVICES = {"ios": "iOS", "android": "Android", "mobile": "мобильные", "desktop": "десктоп"}
ERRORS = {
    "UNAUTHORIZED": "токен неверный или отозван — выпусти новый на ads.telegram.org/account/api",
    "NOT_ENOUGH_BUDGET": "не хватает бюджета",
    "CHANNEL_ID_UNKNOWN": "канал не найден — укажи @username",
    "BOT_ID_UNKNOWN": "бот не найден — укажи @username",
    "AD_TITLE_REQUIRED": "нужно название",
}
IDEMPOTENT = {"createAccount", "increaseAccountBudget", "decreaseAccountBudget", "createAd", "increaseAdBudget",
              "decreaseAdBudget", "createAudience"}


class AdsError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"{code}: {ERRORS[code]}" if code in ERRORS else code)


def money(v, cur: str | None) -> str:
    if v is None:
        return "—"
    p = PREC.get(cur or "", 2)
    v = float(v)
    return ("−" if v < 0 else "") + f"{CUR.get(cur or '', '')}{abs(v):,.{p}f}".replace(",", " ")


FLOOD_UNTIL: dict[str, float] = {}
MIN_GAP = 1.0  # сек между запросами одного токена (меняется в 📣 Telegram Ads → ⏱ Пауза API)
_LAST: dict[str, float] = {}
_LOCKS: dict = {}  # токен → до какого времени Telegram просит не ходить в API


def flood_left(token: str) -> int:
    import time as _t
    return max(0, int(FLOOD_UNTIL.get(token, 0) - _t.time()))


class Ads:
    def __init__(self, token: str, account_id: str | None = None, timeout: float = 30):
        self.token, self.account_id, self.timeout = token, account_id, timeout

    async def call(self, method: str, *, account: bool = True, **params):
        """FLOOD_WAIT_N: до N≤30 сек — ждём и повторяем; больше — сразу ошибка, и до конца ожидания
        к API этого токена не ходим вовсе (иначе Telegram продлевает бан)."""
        import asyncio
        import time as _t
        for attempt in range(2):
            left = FLOOD_UNTIL.get(self.token, 0) - _t.time()
            if left > 30:
                raise AdsError(f"FLOOD_WAIT_{int(left)}")
            if left > 0:
                await asyncio.sleep(left + 1)
            try:
                return await self._call(method, account=account, **params)
            except AdsError as e:
                m = re.match(r"FLOOD_WAIT_(\d+)", str(e.code))
                if not m:
                    raise
                FLOOD_UNTIL[self.token] = _t.time() + int(m.group(1))
                if int(m.group(1)) > 30 or attempt:
                    raise

    async def _call(self, method: str, *, account: bool = True, **params):
        import asyncio
        import time as _t
        lk = _LOCKS.setdefault(self.token, asyncio.Lock())
        async with lk:  # не чаще MIN_GAP между запросами одного токена — иначе Telegram даёт FLOOD_WAIT
            wait = _LAST.get(self.token, 0) + MIN_GAP - _t.time()
            if wait > 0:
                await asyncio.sleep(wait)
            _LAST[self.token] = _t.time()
        params = {k: v for k, v in params.items() if v is not None}
        if account and self.account_id and "account_id" not in params:
            params["account_id"] = self.account_id
        headers = {"Authorization": f"Bearer {self.token}"}
        if method in IDEMPOTENT:
            headers["Idempotency-Key"] = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=self.timeout) as c:
            r = await c.post(f"{BASE}/{method}", json=params, headers=headers)
        return self._result(r)

    async def upload(self, method: str, data: bytes, filename: str, mime: str):
        files = {"file": (filename, data, mime)}
        form = {"account_id": self.account_id} if self.account_id else {}
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(f"{BASE}/{method}", data=form, files=files,
                             headers={"Authorization": f"Bearer {self.token}"})
        return self._result(r)

    @staticmethod
    def _result(r: httpx.Response):
        try:
            d = r.json()
        except json.JSONDecodeError:
            if r.status_code == 401:
                raise AdsError("UNAUTHORIZED") from None
            raise AdsError(f"HTTP {r.status_code}") from None
        if not d.get("ok"):
            raise AdsError(str(d.get("error") or f"HTTP {r.status_code}"))
        return d.get("result")

    # ---- аккаунт
    async def me(self):
        if self.account_id:
            res = await self.call("getAccountsById", account=False, account_ids=[self.account_id])
            if res:
                return res[0]
        return await self.call("getCurrentAccount", account=False)

    async def main_account(self):
        return await self.call("getCurrentAccount", account=False)

    async def info(self):
        return await self.call("getAccountInfo")

    async def related(self):
        return await self.call("getRelatedAccountsList", account=False)

    async def move_budget(self, account_id: str, amount: float, up: bool):
        return await self.call("increaseAccountBudget" if up else "decreaseAccountBudget", account=False,
                               account_id=account_id, amount=amount)

    async def transactions(self, limit: int = 20, offset: int | None = None):
        return await self.call("getAccountTransactionsList", limit=limit, offset=offset)

    async def account_stats(self, frm: int, to: int, interval: int = 86400):
        return await self.call("getAccountStats", from_time=frm, to_time=to, interval=interval)

    async def report(self, year: int, month: int):
        return await self.call("getAccountReport", year=year, month=month)

    # ---- объявления
    async def ads(self, offset: str | None = None, limit: int = 10, target: bool = False):
        return await self.call("getAdsList", offset=offset, limit=limit, return_target=target or None)

    async def ads_by_ids(self, ids: list[int], target: bool = True) -> list[dict]:
        out = []
        for i in range(0, len(ids), 50):
            out += await self.call("getAdsById", ad_ids=[int(x) for x in ids[i:i + 50]], return_target=target or None) or []
        return out

    async def ad(self, ad_id: int, target: bool = True):
        res = await self.call("getAdsById", ad_ids=[int(ad_id)], return_target=target or None)
        if not res:
            raise AdsError("AD_NOT_FOUND")
        return res[0]

    async def create_ad(self, **p):
        return await self.call("createAd", return_target=True, **p)

    async def edit_ad(self, ad_id: int, **p):
        return await self.call("editAd", ad_id=int(ad_id), return_target=True, **p)

    async def ad_budget(self, ad_id: int, amount: float, up: bool):
        return await self.call("increaseAdBudget" if up else "decreaseAdBudget", ad_id=int(ad_id), amount=amount)

    async def submit(self, ad_id: int):
        return await self.call("submitAdForReview", ad_id=int(ad_id))

    async def delete_ad(self, ad_id: int):
        return await self.call("deleteAd", ad_id=int(ad_id))

    async def ad_stats(self, ad_id: int, frm: int, to: int, interval: int = 86400):
        return await self.call("getAdStats", ad_id=int(ad_id), from_time=frm, to_time=to, interval=interval)

    async def ad_transactions(self, ad_id: int, limit: int = 20):
        return await self.call("getAdTransactionsList", ad_id=int(ad_id), limit=limit)

    # ---- аудитории
    async def audiences(self):
        return await self.call("getAudiencesList")

    async def create_audience(self, title: str, phones: list[str]):
        return await self.call("createAudience", title=title, add_phones=phones or None)

    async def edit_audience(self, audience_id: int, **p):
        return await self.call("editAudience", audience_id=int(audience_id), **p)

    async def delete_audience(self, audience_id: int):
        return await self.call("deleteAudience", audience_id=int(audience_id))

    # ---- справочники
    async def languages(self):
        return await self.call("getTargetLanguagesList", account=False)

    async def topics(self):
        return await self.call("getTargetTopicsList", account=False)

    async def countries(self):
        return await self.call("getTargetCountriesList", account=False)

    async def channel(self, ref: str):
        return await self.call("getTargetChannel", account=False, channel_id=ref)

    async def bot(self, ref: str):
        return await self.call("getTargetBot", account=False, bot_id=ref)


class Cached:
    """Обёртка клиента для автопилота: состояние объявлений одним пакетным запросом на 50 штук,
    а не по запросу на каждое (иначе сотня разведок = сотни запросов в минуту и FLOOD_WAIT)."""

    def __init__(self, cl: "Ads", ttl: float = 45):
        self._cl, self._ttl, self._snap, self._t = cl, ttl, {}, 0.0

    def __getattr__(self, n):
        return getattr(self._cl, n)

    async def prefetch(self, ids) -> None:
        import time as _t
        ids = [int(x) for x in ids]
        if not ids:
            return
        res = await self._cl.ads_by_ids(ids)
        self._snap = {int(a.get("ad_id") or a.get("id") or 0): a for a in res}
        self._missing = set(ids) - set(self._snap)
        self._t = _t.time()

    async def ad(self, ad_id: int, target: bool = True):
        import time as _t
        i = int(ad_id)
        if _t.time() - self._t < self._ttl:
            if i in self._snap:
                return dict(self._snap[i])
            if i in getattr(self, "_missing", ()):
                raise AdsError("AD_NOT_FOUND")
        return await self._cl.ad(i, target)

    def _drop(self, ad_id) -> None:
        self._snap.pop(int(ad_id), None)

    async def edit_ad(self, ad_id, **p):
        self._drop(ad_id)
        return await self._cl.edit_ad(ad_id, **p)

    async def ad_budget(self, ad_id, *a, **p):
        self._drop(ad_id)
        return await self._cl.ad_budget(ad_id, *a, **p)
