"""Бэкап самого бота: pg_dump всей БД + master.key → tar.gz. Восстановление обратно."""
import asyncio
import io
import os
import shutil
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import config, crypto


def _pg_url() -> str:
    return config.DATABASE_URL.replace("+asyncpg", "")


async def _run(*args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return proc.returncode, out.decode(errors="replace")


async def make(extra: dict[str, bytes] | None = None) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mkbak-"))
    dump = tmp / "dump.sql"
    code, out = await _run("pg_dump", "--clean", "--if-exists", "--no-owner", "--no-privileges",
                           "-f", str(dump), _pg_url())
    if code != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"pg_dump: {out[-500:]}")
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive = config.DATA_DIR / "backups" / f"marketing-{ts}.tar.gz"
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(dump, arcname="dump.sql")
        tar.add(crypto.key_path(), arcname="master.key")
        for name, data in (extra or {}).items():  # бэкапы Link Extractor и т.п.
            ti = tarfile.TarInfo(f"extractors/{name}")
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
        info = tarfile.TarInfo("VERSION")
        data = b"marketing-backup 1\n"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    shutil.rmtree(tmp, ignore_errors=True)
    return archive


def prune(files: list[Path], keep: int = 0, days: float = 0) -> list[Path]:
    """Политика хранения: оставить последние keep (0 — без ограничения) и не старше days дней (0 — без).
    Самый свежий не удаляется никогда. Возвращает удалённые."""
    import time
    files = sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)
    gone = []
    for i, f in enumerate(files):
        if i == 0:
            continue
        old = days and time.time() - f.stat().st_mtime > days * 86400
        if (keep and i >= keep) or old:
            f.unlink(missing_ok=True)
            gone.append(f)
    return gone


async def keep_policy(key: str, default_keep: int = 10) -> dict:
    import json
    from . import db
    raw = await db.setting(key)
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    return {"keep": int(d.get("keep", default_keep)), "days": float(d.get("days", 0))}


async def set_keep_policy(key: str, **kw) -> dict:
    import json
    from . import db
    d = await keep_policy(key)
    d.update(kw)
    await db.set_setting(key, json.dumps(d))
    return d


def policy_text(pol: dict) -> str:
    k = f"последние {pol['keep']}" if pol.get("keep") else "все"
    d = f", не старше {pol['days']:g} дн." if pol.get("days") else ""
    return k + d


async def restore(archive: Path) -> str:
    tmp = Path(tempfile.mkdtemp(prefix="mkres-"))
    try:
        with tarfile.open(archive, "r:gz") as tar:
            names = set(tar.getnames())
            if not {"dump.sql", "master.key"} <= names:
                raise RuntimeError("это не бэкап Marketing (нет dump.sql / master.key)")
            for n in ("dump.sql", "master.key"):
                tar.extract(n, tmp, filter="data")
        code, out = await _run("psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(tmp / "dump.sql"), _pg_url())
        if code != 0:
            raise RuntimeError(f"psql: {out[-600:]}")
        shutil.copyfile(tmp / "master.key", crypto.key_path())
        os.chmod(crypto.key_path(), 0o600)
        crypto.load()
        return out[-300:]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
