"""Job progress (0-100 %) for the Jobs tab. The job's process reports its current step; long steps
(AI images, animation clips, long scripts) also report how far they are inside the step.

    progress.attach(job_id)                 # the process now works on this job
    progress.step("Voice-over", 0, 14)      # this step covers 0-14 % of the job
    progress.sub(3, 10, "image 3/10")       # 30 % through the current step
Writes are throttled and never raise."""
from __future__ import annotations

import logging
import time

from . import db

log = logging.getLogger("ytm.progress")
_cur = {"job": None, "lo": 0.0, "hi": 100.0, "stage": "", "pct": 0.0, "t": 0.0}

# share of a production job's time per step (a step whose output already exists is skipped instantly)
PRODUCE = [("voice", "Voice-over", 14), ("media", "Visuals and AI images", 26), ("animate", "AI animation", 30),
           ("captions", "Captions and story beats", 8), ("video", "Rendering the video", 14),
           ("thumbnail", "Thumbnail", 4), ("seo", "Title, description and tags", 4)]


def produce_ranges() -> dict[str, tuple[str, float, float]]:
    out, lo, total = {}, 0.0, sum(w for _, _, w in PRODUCE)
    for key, label, w in PRODUCE:
        hi = lo + 100.0 * w / total
        out[key] = (label, lo, hi)
        lo = hi
    return out


def _write(job_id, pct: float, stage: str, detail: str = "", force: bool = False) -> None:
    if not job_id:
        return
    now = time.time()
    if not force and stage == _cur["stage"] and abs(pct - _cur["pct"]) < 1.0 and now - _cur["t"] < 3:
        return
    _cur.update(pct=pct, stage=stage, t=now)
    try:
        db.ex("INSERT INTO job_progress(job_id, percent, stage, detail, updated_at) VALUES (?,?,?,?,?) "
              "ON CONFLICT(job_id) DO UPDATE SET percent=excluded.percent, stage=excluded.stage, detail=excluded.detail, "
              "updated_at=excluded.updated_at", (int(job_id), round(max(0.0, min(100.0, pct)), 1), stage[:120], (detail or "")[:200], db.now_iso()))
    except Exception as e:  # noqa: BLE001 - progress is cosmetic
        log.debug("progress write failed: %s", e)


def attach(job_id) -> None:
    _cur.update(job=job_id, lo=0.0, hi=100.0, stage="", pct=0.0, t=0.0)
    from . import usage
    usage.set_job(job_id)                  # quota and tokens used from now on belong to this job


def begin(job_id, stage: str = "Starting") -> None:
    attach(job_id)
    _write(job_id, 0.0, stage, force=True)


def step(stage: str, lo: float, hi: float, detail: str = "") -> None:
    _cur.update(lo=lo, hi=hi)
    _write(_cur["job"], lo, stage, detail, force=True)


def sub(done: float, total: float, detail: str = "") -> None:
    if not _cur["job"] or not total:
        return
    frac = max(0.0, min(1.0, done / total))
    _write(_cur["job"], _cur["lo"] + (_cur["hi"] - _cur["lo"]) * frac, _cur["stage"], detail)


def finish(job_id, ok: bool, note: str = "") -> None:
    try:
        row = db.one("SELECT percent, stage FROM job_progress WHERE job_id=?", (int(job_id),))
    except Exception:  # noqa: BLE001
        row = None
    if ok:
        _write(job_id, 100.0, "Finished", note, force=True)
    else:
        _write(job_id, row["percent"] if row else 0.0, f"Failed at: {row['stage']}" if row and row["stage"] else "Failed", note, force=True)
    if _cur["job"] == job_id:
        _cur["job"] = None
    from . import usage
    if usage.current_job() == job_id:
        usage.set_job(None)
