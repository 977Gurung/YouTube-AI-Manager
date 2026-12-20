"""Quota and token usage per job (Jobs tab: "Quota utilization").

Two resources are metered while a job runs:
  youtube - YouTube Data API quota units (videos.insert 1600, thumbnails.set 50, ...), from db.record_quota
  llm     - local AI (Ollama) calls: prompt tokens, output tokens and generation time, from llm.chat_json
Each use is one ledger row in `job_usage`, tagged with the job that was running in this thread (the worker
thread, or the child process that produces a video). Uses outside a job (e.g. `./ytm.sh auth`) are not tagged
but still count towards the daily YouTube quota as before. Recording never raises."""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

from . import db

log = logging.getLogger("ytm.usage")
_local = threading.local()


def set_job(job_id) -> None:
    _local.job = int(job_id) if job_id else None


def current_job():
    return getattr(_local, "job", None)


def _stage() -> str:
    try:
        from . import progress
        return progress._cur.get("stage") or ""
    except Exception:  # noqa: BLE001
        return ""


def _add(resource: str, operation: str, units: int = 0, prompt: int = 0, output: int = 0, seconds: float = 0.0) -> None:
    job = current_job()
    if not job:
        return
    try:
        db.ex("INSERT INTO job_usage(job_id, resource, operation, units, prompt_tokens, output_tokens, seconds, created_at) "
              "VALUES (?,?,?,?,?,?,?,?)", (job, resource, operation[:120], int(units), int(prompt), int(output),
                                         round(float(seconds), 2), db.now_iso()))
    except Exception as e:  # noqa: BLE001 - metering must never break the job
        log.debug("usage record failed: %s", e)


def youtube(operation: str, units: int) -> None:
    _add("youtube", operation, units=units)


def llm(reply: dict, model: str = "") -> None:
    """Ollama /api/chat reply: prompt_eval_count, eval_count, total_duration (ns)."""
    try:
        prompt = int(reply.get("prompt_eval_count") or 0)
        output = int(reply.get("eval_count") or 0)
        secs = float(reply.get("total_duration") or 0) / 1e9
    except (TypeError, ValueError, AttributeError):
        return
    label = _stage() or "AI call"
    _add("llm", f"{label} ({model})" if model else label, prompt=prompt, output=output, seconds=secs)


# ----------------------------------------------------------------------------------------- reading
SUMS = ("COALESCE(SUM(CASE WHEN resource='youtube' THEN units END),0) AS youtube_units, "
        "COALESCE(SUM(CASE WHEN resource='llm' THEN 1 END),0) AS llm_calls, "
        "COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, COALESCE(SUM(output_tokens),0) AS output_tokens, "
        "COALESCE(SUM(prompt_tokens + output_tokens),0) AS tokens, COALESCE(SUM(CASE WHEN resource='llm' THEN seconds END),0) AS llm_seconds")


def ledger(job_id: int) -> list[dict]:
    return db.q("SELECT resource, operation, COUNT(*) AS calls, SUM(units) AS units, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(output_tokens) AS output_tokens, ROUND(SUM(seconds),1) AS seconds, MIN(created_at) AS first_at "
                "FROM job_usage WHERE job_id=? GROUP BY resource, operation ORDER BY first_at", (job_id,))


def summary(days: int = 30, limit: int = 50) -> dict:
    from .config import settings
    days = max(1, min(int(days or 30), 365))
    since = (db.now_utc() - timedelta(days=days)).isoformat()
    day_start = (db.now_utc() - timedelta(hours=24)).isoformat()
    jobs = db.q(f"SELECT j.id, j.kind, j.status, j.video_id, j.channel_id, c.slug AS channel_slug, j.created_at, j.started_at, "
                f"j.finished_at, {SUMS} FROM jobs j LEFT JOIN channels c ON c.id=j.channel_id "
                f"LEFT JOIN job_usage u ON u.job_id=j.id WHERE j.created_at >= ? GROUP BY j.id ORDER BY j.id DESC LIMIT ?",
                (since, min(int(limit), 500)))
    period = db.one(f"SELECT {SUMS} FROM job_usage WHERE created_at >= ?", (since,))
    last24 = db.one(f"SELECT {SUMS} FROM job_usage WHERE created_at >= ?", (day_start,))
    by_kind = db.q(f"SELECT j.kind, COUNT(DISTINCT j.id) AS jobs, {SUMS} FROM job_usage u JOIN jobs j ON j.id=u.job_id "
                   f"WHERE u.created_at >= ? GROUP BY j.kind ORDER BY tokens DESC", (since,))
    for k in by_kind:
        k["avg_tokens"] = round(k["tokens"] / k["jobs"]) if k["jobs"] else 0
        k["avg_youtube_units"] = round(k["youtube_units"] / k["jobs"]) if k["jobs"] else 0
    today_units = db.quota_used()
    tagged_today = db.one("SELECT COALESCE(SUM(units),0) AS u FROM job_usage WHERE resource='youtube' AND created_at >= ?",
                          (_quota_day_start(),))["u"]
    return {"days": days,
            "youtube": {"quota_day": db.quota_day(), "reset_at": quota_reset_at(), "used": today_units, "limit": int(settings.get("youtube.daily_quota", 10000)),
                        "remaining": db.quota_remaining(), "by_jobs": tagged_today, "outside_jobs": max(0, today_units - tagged_today)},
            "llm": {"model": settings.get("llm.model", ""), "last24h": {k: last24[k] for k in ("tokens", "llm_calls", "llm_seconds")}},
            "period": period, "by_kind": by_kind, "jobs": jobs}


def _quota_day_start() -> str:
    """UTC time of the last midnight Pacific Time (the YouTube quota day)."""
    try:
        from zoneinfo import ZoneInfo
        pt = db.now_utc().astimezone(ZoneInfo("America/Los_Angeles")).replace(hour=0, minute=0, second=0, microsecond=0)
        return pt.astimezone(db.now_utc().tzinfo).isoformat()
    except Exception:  # noqa: BLE001
        return (db.now_utc() - timedelta(hours=24)).isoformat()


def quota_reset_at() -> str:
    """UTC time of the next midnight Pacific Time, when YouTube resets the daily quota."""
    try:
        from zoneinfo import ZoneInfo
        pt = db.now_utc().astimezone(ZoneInfo("America/Los_Angeles"))
        nxt = (pt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return nxt.astimezone(db.now_utc().tzinfo).isoformat()
    except Exception:  # noqa: BLE001
        return (db.now_utc() + timedelta(hours=24)).isoformat()

