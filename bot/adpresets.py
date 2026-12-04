"""Пресеты таргета Telegram Ads: списки @ботов, разбитые на группы по 10 (xlsx / json / текст).

Формат хранения (Setting "ads_presets"):
{id: {"name", "created", "tiers": {tier: cpm|None},
      "groups": [{"name", "tier", "bots": [{"u", "mau"}]}], "reserve": [{"u", "mau"}],
      "launch": {...}, "runs": [{"group", "ad_id", "camp_id", "param", "cpm", "bots"}]}}
"""
import io
import json
import re
import time

from . import db

KEY = "ads_presets"
CHUNK = 10
_U = re.compile(r"(?:https?://)?(?:t\.me/|telegram\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,31})/?$")


def norm(x) -> str | None:
    x = re.sub(r"[?#].*$", "", str(x or "").strip().strip(".,;()[]<>«»\"'"))  # t.me/bot?start=… → t.me/bot
    m = _U.match(x)
    return m.group(1) if m else None


async def all_() -> dict:
    raw = await db.setting(KEY)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


async def get(pid: str) -> dict | None:
    return (await all_()).get(str(pid))


async def save(pid: str, preset: dict) -> None:
    allp = await all_()
    allp[str(pid)] = preset
    await db.set_setting(KEY, json.dumps(allp, ensure_ascii=False))


async def remove(pid: str) -> None:
    allp = await all_()
    allp.pop(str(pid), None)
    await db.set_setting(KEY, json.dumps(allp, ensure_ascii=False))


async def new_id() -> str:
    allp = await all_()
    i = 1
    while str(i) in allp:
        i += 1
    return str(i)


def _build(name: str, rows: list[dict], reserve: list[dict]) -> dict:
    """rows: {u, mau, group, sub, cpm} → группы по ≤10. Подгруппа (или группа) — одна кампания."""
    seen, clean = set(), []
    for r in rows:
        if r["u"] and r["u"].lower() not in seen:
            seen.add(r["u"].lower())
            clean.append(r)
    if not clean:
        raise ValueError("не нашёл ни одного @бота")
    has_groups = any(r.get("group") or r.get("sub") for r in clean)
    if not has_groups:  # без групп: по аудитории сверху вниз, по 10
        clean.sort(key=lambda r: -(r.get("mau") or 0))
        for i, r in enumerate(clean):
            r["group"] = f"Группа {i // CHUNK + 1}"
    buckets: dict[str, list] = {}
    tiers: dict[str, float | None] = {}
    for r in clean:
        tier = str(r.get("group") or r.get("sub") or "—").strip()
        key = str(r.get("sub") or tier).strip()
        buckets.setdefault(key, []).append(r)
        if tier not in tiers or (tiers[tier] is None and r.get("cpm")):
            tiers[tier] = r.get("cpm")
    groups = []
    for key, items in buckets.items():
        tier = str(items[0].get("group") or items[0].get("sub") or "—").strip()
        for n in range(0, len(items), CHUNK):
            part = items[n:n + CHUNK]
            gname = key if len(items) <= CHUNK else f"{key} ({n // CHUNK + 1})"
            groups.append({"name": gname, "tier": tier,
                           "bots": [{"u": r["u"], "mau": r.get("mau"), **({"title": r["title"]} if r.get("title") else {})}
                                    for r in part]})
    used = {r["u"].lower() for r in clean}
    res = [r for r in reserve if r["u"] and r["u"].lower() not in used]
    return {"name": name[:80], "created": time.time(), "tiers": tiers, "groups": groups,
            "reserve": [{"u": r["u"], "mau": r.get("mau")} for r in res], "runs": []}


def _num(v):
    try:
        return float(str(v).replace(" ", "").replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


def parse_xlsx(data: bytes, name: str) -> dict:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    rows, reserve, loose, skipped = [], [], [], []
    for ws in wb.worksheets:
        is_res = bool(re.search(r"резерв|reserve|запас", ws.title, re.I))
        cols, header_done = {}, False
        for r in ws.iter_rows(values_only=True):
            cells = ["" if v is None else str(v).strip() for v in r]
            if not header_done:
                low = [c.lower() for c in cells]
                ui = next((i for i, c in enumerate(low)  # заголовок — короткая ячейка, не строка-пояснение
                           if len(c) <= 30 and re.search(r"юзернейм|username|^бот|^bot|логин", c)), None)
                if ui is not None:
                    cols = {"u": ui}
                    for i, c in enumerate(low):
                        if re.search(r"подгрупп|subgroup|кампан", c):
                            cols["sub"] = i
                        elif re.search(r"^групп|^group|^tier|^сегмент", c):
                            cols["group"] = i
                        elif re.search(r"\bmau\b|аудитор|юзеров|пользоват", c):
                            cols["mau"] = i
                        elif re.search(r"\bcpm\b|цена", c):
                            cols["cpm"] = i
                        elif re.search(r"^название|^title|^имя", c):
                            cols["title"] = i
                        elif re.search(r"пометк|примечан|исключ|^note|^skip|^comment", c):
                            cols["note"] = i
                    header_done = True
                    continue
                for c in cells:  # строки вида «@a, @b, …» (лист «для вставки»)
                    for x in re.split(r"[,\s]+", c):
                        if x.startswith("@") and norm(x):
                            loose.append({"u": norm(x)})
                continue
            u = norm(cells[cols["u"]]) if cols["u"] < len(cells) else None
            if not u:
                continue
            g = lambda k: cells[cols[k]] if k in cols and cols[k] < len(cells) else ""  # noqa: E731
            item = {"u": u, "mau": _num(g("mau")), "group": g("group"), "sub": g("sub"), "cpm": _num(g("cpm")),
                    "title": g("title")[:64]}
            if g("note"):  # строка с пометкой («иранская аудитория», «не VPN»…) — не берём
                skipped.append(f"@{u} — {g('note')[:40]}")
                continue
            (reserve if is_res else rows).append(item)
    p = _build(name, rows or loose, reserve)
    if skipped:
        p["skipped"] = skipped
    return p


def parse_json(data: bytes, name: str) -> dict:
    j = json.loads(data.decode("utf-8-sig"))
    if isinstance(j, dict) and isinstance(j.get("groups"), list):
        rows = []
        for g in j["groups"]:
            for b in g.get("bots") or []:
                u = norm(b.get("username") if isinstance(b, dict) else b)
                rows.append({"u": u, "mau": _num(b.get("mau")) if isinstance(b, dict) else None,
                             "group": g.get("tier") or g.get("group") or g.get("name"), "sub": g.get("name"),
                             "cpm": _num(g.get("cpm"))})
        res = [{"u": norm(b.get("username") if isinstance(b, dict) else b)} for b in j.get("reserve") or []]
        return _build(j.get("name") or name, rows, res)
    items = j if isinstance(j, list) else j.get("bots") or []
    rows = []
    for b in items:
        if isinstance(b, dict):
            rows.append({"u": norm(b.get("username") or b.get("bot") or b.get("u")), "mau": _num(b.get("mau")),
                         "group": b.get("group") or b.get("tier"), "sub": b.get("subgroup") or b.get("campaign"),
                         "cpm": _num(b.get("cpm"))})
        else:
            rows.append({"u": norm(b)})
    return _build(name, rows, [])


def parse_text(text: str, name: str) -> dict:
    return _build(name, [{"u": norm(x)} for x in re.split(r"[,\s]+", text) if norm(x)], [])


def parse(data: bytes, filename: str) -> dict:
    base = re.sub(r"\.[^.]+$", "", filename or "Пресет")
    if filename.lower().endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        return parse_xlsx(data, base)
    if filename.lower().endswith(".json") or data.lstrip()[:1] in (b"{", b"["):
        return parse_json(data, base)
    return parse_text(data.decode("utf-8", "replace"), base)


EXAMPLE_JSON = {
    "name": "VPN-боты, декабрь",
    "groups": [
        {"name": "1.1", "tier": "Дешёвые", "cpm": 1, "bots": ["@bot_one", "@bot_two"]},
        {"name": "3.1", "tier": "Дорогие", "cpm": 10, "bots": [{"username": "@big_bot", "mau": 250000}]},
    ],
    "reserve": ["@spare_bot"],
}


def add_bots(p: dict, names: list[str]) -> list[str]:
    """Добавить ботов в пресет (в неполные группы, потом новые по 10). Возвращает реально добавленных."""
    have = {b["u"].lower() for g in p.get("groups") or [] for b in g["bots"]}
    new = []
    for x in names:
        u = norm(x)
        if u and u.lower() not in have:
            have.add(u.lower())
            new.append(u)
    p["banned"] = [x for x in p.get("banned") or [] if x.lower() not in {u.lower() for u in new}]
    tier = next(iter(p.get("tiers") or {"—": None}))
    for u in new:
        g = next((g for g in p.setdefault("groups", []) if len(g["bots"]) < CHUNK), None)
        if not g:
            g = {"name": f"Группа {len(p['groups']) + 1}", "tier": tier, "bots": []}
            p["groups"].append(g)
            p.setdefault("tiers", {}).setdefault(tier, None)
        g["bots"].append({"u": u, "mau": None})
    return new


def remove_bot(p: dict, u: str) -> bool:
    """Убрать бота из пресета (и из резерва); он попадает в чёрный список пресета."""
    lu, hit = u.lower(), False
    for g in p.get("groups") or []:
        n = len(g["bots"])
        g["bots"] = [b for b in g["bots"] if b["u"].lower() != lu]
        hit |= len(g["bots"]) != n
    p["groups"] = [g for g in p.get("groups") or [] if g["bots"]]
    p["reserve"] = [r for r in p.get("reserve") or [] if r["u"].lower() != lu]
    if lu not in {x.lower() for x in p.get("banned") or []}:
        p.setdefault("banned", []).append(u)
    return hit
