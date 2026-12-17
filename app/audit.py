"""System audit log: what happened (activity), who connected (access) and what changed (update).

Kept for `audit.retention_days` (30). The dashboard's Audit tab also shows the pipeline's own history
(the `events` table: approvals, uploads, failures, power actions) as activity, so nothing is recorded twice.
Recording never raises: the audit trail must not break the request or job it describes."""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import timedelta

from . import __version__, config, db
from .config import ROOT, settings

log = logging.getLogger("ytm.audit")
CATEGORIES = ("activity", "access", "update")
_lock = threading.Lock()
_seen: dict[tuple, float] = {}          # de-duplication of access records (ip, kind) -> last time
_last_purge = 0.0


def retention_days() -> int:
    return max(1, int(settings.get("audit.retention_days", 30) or 30))


def record(category: str, action: str, detail: str = "", actor: str = "system", ip: str | None = None,
           level: str = "info") -> None:
    if category not in CATEGORIES:
        category = "activity"
    try:
        db.ex("INSERT INTO audit_log(created_at, category, action, detail, actor, ip, level) VALUES (?,?,?,?,?,?,?)",
              (db.now_iso(), category, action[:200], (detail or "")[:2000], actor[:80], ip, level))
        _maybe_purge()
    except Exception as e:  # noqa: BLE001
        log.debug("audit record failed: %s", e)


def _maybe_purge() -> None:
    global _last_purge
    if time.time() - _last_purge > 6 * 3600:
        _last_purge = time.time()
        purge()


def purge(days: int | None = None) -> int:
    cutoff = (db.now_utc() - timedelta(days=days or retention_days())).isoformat()
    try:
        cur = db.conn().execute("DELETE FROM audit_log WHERE created_at < ?", (cutoff,))
        return cur.rowcount or 0
    except Exception:  # noqa: BLE001
        return 0


# ----------------------------------------------------------------------------------------- state (version, config)
def _get_state(key: str) -> str | None:
    row = db.one("SELECT value FROM app_state WHERE key=?", (key,))
    return row["value"] if row else None


def _set_state(key: str, value: str) -> None:
    db.ex("INSERT INTO app_state(key, value, updated_at) VALUES (?,?,?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at", (key, value, db.now_iso()))


WATCHED = {"settings.yaml": lambda: config.CONFIG_DIR / "settings.yaml", "channels.yaml": lambda: config.CONFIG_DIR / "channels.yaml",
           ".env": lambda: ROOT / ".env"}


def check_changes(actor: str = "system") -> list[str]:
    """Record a new app version and changed config files (contents are never stored, only that they changed)."""
    changed = []
    try:
        old = _get_state("version")
        if old != __version__:
            if old:
                record("update", "App updated", f"YouTube AI Manager {old} → {__version__}", actor)
            else:
                record("update", "App installed", f"YouTube AI Manager {__version__} - audit log started", actor)
            _set_state("version", __version__)
            changed.append("version")
        for name, path_fn in WATCHED.items():
            p = path_fn()
            digest = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "missing"
            old = _get_state(f"hash:{name}")
            if old is None:
                _set_state(f"hash:{name}", digest)
            elif old != digest:
                what = "removed" if digest == "missing" else "changed"
                record("update", f"{name} {what}", "secrets file - contents not recorded" if name == ".env" else
                       "configuration file edited on the server", actor, level="warn" if name == ".env" else "info")
                _set_state(f"hash:{name}", digest)
                changed.append(name)
    except Exception as e:  # noqa: BLE001
        log.debug("audit change check failed: %s", e)
    return changed


def startup() -> None:
    purge()
    check_changes()
    record("activity", "Service started", f"YouTube AI Manager {__version__} API and worker started")


# ----------------------------------------------------------------------------------------- HTTP requests
ROUTES = [
    (r"^/api/videos/(\d+)/approve$", "activity", "Approved video #{0}"),
    (r"^/api/videos/(\d+)/reject$", "activity", "Rejected / sent back video #{0}"),
    (r"^/api/videos/(\d+)/retry$", "activity", "Retried video #{0}"),
    (r"^/api/videos/(\d+)$", "activity", "Edited video #{0}"),
    (r"^/api/research/run$", "activity", "Started research"),
    (r"^/api/pipeline/tick$", "activity", "Ran a pipeline tick"),
    (r"^/api/analytics/sync$", "activity", "Started analytics sync"),
    (r"^/api/jobs/(\d+)/cancel$", "activity", "Cancelled job #{0}"),
    (r"^/api/channels/sync$", "update", "Reloaded channels.yaml"),
]
SKIP = {"/api/system/power"}                 # already in the pipeline history (power_* events)


def _client(ua: str) -> str:
    u = (ua or "").lower()
    if "n8n" in u or "axios" in u or "node" in u:
        return "n8n"
    if "python" in u or "curl" in u or "httpx" in u:
        return "script"
    if "iphone" in u or "android" in u or "mobile" in u:
        return "phone browser"
    return "browser" if "mozilla" in u else "API client"


def _once(key: tuple, minutes: float) -> bool:
    now = time.time()
    with _lock:
        if now - _seen.get(key, 0) < minutes * 60:
            return False
        _seen[key] = now
        if len(_seen) > 5000:
            _seen.clear()
        return True


def http(method: str, path: str, status: int, ip: str | None, ua: str = "") -> None:
    """Called by the API middleware after every request."""
    if not (path.startswith("/api/") or path.startswith("/media/")) or path in SKIP:
        return
    client = _client(ua)
    if 300 <= status < 400:                  # e.g. sent on from http:// to https:// - the next request is the real one
        return
    if status == 401:
        if _once(("denied", ip), 1):
            record("access", "Access denied", f"wrong or missing API key on {method} {path} ({client})", "unknown", ip, "warn")
        return
    if status < 400 and _once(("session", ip, client), float(settings.get("audit.session_minutes", 30))):
        record("access", "Signed in" if client in ("browser", "phone browser") else "API access",
               f"{client} with a valid API key", client, ip)
    if method in ("POST", "PATCH", "PUT", "DELETE") and path.startswith("/api/"):
        cat, label = "activity", f"{method} {path}"
        for rx, c, tpl in ROUTES:
            m = re.match(rx, path)
            if m:
                cat, label = c, tpl.format(*m.groups())
                break
        level = "info" if status < 400 else "warn"
        record(cat, label, "" if status < 400 else f"refused: HTTP {status}", client, ip, level)
        if path == "/api/channels/sync" and status < 400:
            check_changes(client)


# ----------------------------------------------------------------------------------------- reading
def _level_sql() -> str:
    return ("CASE WHEN action IN ('failed') OR action LIKE '%error%' THEN 'error' "
            "WHEN action LIKE '%skipped%' OR action LIKE '%fallback%' OR action LIKE '%deferred%' THEN 'warn' ELSE 'info' END")


def query(category: str = "", q: str = "", days: int = 30, limit: int = 100, offset: int = 0, tz_minutes: int = 0) -> dict:
    days = max(1, min(int(days or 30), retention_days()))
    since = (db.now_utc() - timedelta(days=days)).isoformat()
    union = (f"SELECT 'audit' AS source, id, created_at, category, action, detail, actor, ip, level, NULL AS video_id "
             f"FROM audit_log WHERE created_at >= ? "
             f"UNION ALL SELECT 'pipeline', id, created_at, 'activity', action, detail, actor, NULL, {_level_sql()}, video_id "
             f"FROM events WHERE created_at >= ?")
    where, params = [], [since, since]
    if category in CATEGORIES:
        where.append("category = ?")
        params.append(category)
    if q:
        where.append("(action LIKE ? OR detail LIKE ? OR actor LIKE ? OR ip LIKE ? OR CAST(video_id AS TEXT) = ?)")
        like = f"%{q}%"
        params += [like, like, like, like, q.lstrip("#")]
    cond = f"WHERE {' AND '.join(where)}" if where else ""
    base = f"SELECT * FROM ({union}) {cond}"
    items = db.q(f"{base} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?", (*params, min(int(limit), 2000), max(0, int(offset))))
    total = db.one(f"SELECT COUNT(*) AS n FROM ({base})", params)["n"]
    counts = {r["category"]: r["n"] for r in db.q(f"SELECT category, COUNT(*) AS n FROM ({union}) GROUP BY category", (since, since))}
    shift = f"{int(tz_minutes):+d} minutes"
    daily = db.q(f"SELECT date(created_at, ?) AS day, category, COUNT(*) AS n FROM ({union}) GROUP BY day, category ORDER BY day",
                 (shift, since, since))
    by_day: dict[str, dict] = {}
    for r in daily:
        by_day.setdefault(r["day"], {"day": r["day"], "activity": 0, "access": 0, "update": 0})[r["category"]] = r["n"]
    problems = db.one(f"SELECT COUNT(*) AS n FROM ({union}) WHERE level IN ('warn','error')", (since, since))["n"]
    return {"items": items, "total": total, "counts": {c: counts.get(c, 0) for c in CATEGORIES}, "problems": problems,
            "daily": list(by_day.values()), "days": days, "retention_days": retention_days()}
