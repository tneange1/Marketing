"""Перенос из vpn-master: файл ads-export-*.json (его делает vpn-master: 📣 Telegram Ads → 📦 Перенос в Marketing).
Секреты в файле открытым текстом — здесь шифруем своим ключом. id сохраняем: автопилоты ссылаются на них."""
from . import crypto, db

AUTO_FIELDS = ("profile_id", "ad_id", "enabled", "interval_min", "low_views", "high_views", "pct", "step_up",
               "step_down", "min_cpm", "max_cpm", "notify", "last_check", "last_views", "state", "history")
SECRET_SETTINGS = {"wallet_p2p_key"}  # в файле открытым текстом, в базе — зашифровано


def _enc(v):
    return crypto.enc(v) if v else None


async def import_(d: dict) -> list[str]:
    if d.get("format") != "vpn-master-ads-export":
        raise ValueError("это не файл переноса из vpn-master (нужен ads-export-*.json)")
    out = []
    for k in d.get("ssh_keys") or []:
        await db.save(db.SshKey(id=k["id"], name=k["name"], private_enc=_enc(k.get("private")), public=k.get("public") or ""))
    for s in d.get("servers") or []:
        await db.save(db.Server(id=s["id"], name=s["name"], host=s["host"], port=s.get("port") or 22,
                                username=s.get("username") or "root", auth=s.get("auth") or "password",
                                password_enc=_enc(s.get("password")), key_id=s.get("key_id"),
                                host_key=s.get("host_key"), proxy=s.get("proxy")))
    for b in d.get("bedolaga") or []:
        await db.save(db.Bedolaga(id=b["id"], name=b["name"], server_id=b.get("server_id"),
                                  hooks_domain=b.get("hooks_domain"), web_api_token_enc=_enc(b.get("web_api_token")),
                                  bot_token_enc=_enc(b.get("bot_token")),
                                  install_dir=b.get("install_dir") or "/opt/remnawave-bedolaga-telegram-bot"))
    bad = []
    for p in d.get("ads_profiles") or []:
        if not p.get("token"):  # в vpn-master токен не расшифровался — профиль без токена не нужен
            bad.append(p["name"])
            continue
        await db.save(db.AdsProfile(id=p["id"], name=p["name"], token_enc=crypto.enc(p["token"]),
                                    account_id=p.get("account_id")))
    pids = {p["id"] for p in d.get("ads_profiles") or [] if p.get("token")}
    for r in d.get("ads_auto") or []:
        if r.get("profile_id") not in pids:
            continue
        await db.save(db.AdsAuto(id=r["id"], **{f: r.get(f) for f in AUTO_FIELDS if f in r}))
    n_set = 0
    for key, val in (d.get("settings") or {}).items():
        if key in SECRET_SETTINGS:
            val = _enc(val)
        await db.set_setting(key, val)
        n_set += 1
    await db.fix_sequences()
    pilots = sum(1 for k in (d.get("settings") or {}) if k.startswith("adspilot:"))
    out.append(f"профилей Telegram Ads: {len(pids)}" + (f" (без токена, пропущены: {', '.join(bad)})" if bad else ""))
    out.append(f"автопилотов: {pilots}")
    import json
    try:
        presets = len(json.loads((d.get("settings") or {}).get("ads_presets") or "{}"))
    except ValueError:
        presets = 0
    out.append(f"пресетов ботов: {presets}")
    out.append(f"подключений Bedolaga: {len(d.get('bedolaga') or [])}"
               + (f" (SSH к серверам: {len(d.get('servers') or [])})" if d.get("servers") else ""))
    if d.get("ads_auto"):
        out.append(f"правил авто-CPM: {len(d['ads_auto'])}")
    out.append(f"настроек: {n_set}")
    return out
