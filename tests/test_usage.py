"""v1.3: quota utilization record - YouTube quota units and AI tokens used by each job."""
from __future__ import annotations

from conftest import new_video
from test_api_cli import H, client  # noqa: F401 - fixture
from test_pipeline import ready_video, yt  # noqa: F401 - fixture


def make_job(kind, vid=None, channel_id=None):
    from app import db
    return db.ex("INSERT INTO jobs(kind, video_id, channel_id, status, created_at, started_at) VALUES (?,?,?,'running',?,?)",
                 (kind, vid, channel_id, db.now_iso(), db.now_iso()))


def run_as_job(kind, vid=None, channel_id=None):
    """Run a stage exactly like the worker does: progress.begin -> pipeline.run_job -> progress.finish."""
    from app import pipeline, progress
    jid = make_job(kind, vid, channel_id)
    progress.begin(jid)
    try:
        res = pipeline.run_job({"id": jid, "kind": kind, "video_id": vid, "channel_id": channel_id})
        progress.finish(jid, True)
    except Exception:
        progress.finish(jid, False)
        raise
    return jid, res


def test_upload_job_records_its_youtube_quota(env, yt):
    from app import db, usage
    vid = ready_video(env, "long")
    jid, res = run_as_job("upload", vid)
    led = {r["operation"]: r for r in usage.ledger(jid)}
    assert led["videos.insert"]["units"] == 1600 and led["thumbnails.set"]["units"] == 50 and led["captions.insert"]["units"] == 400
    assert sum(r["units"] for r in led.values()) == db.quota_used() == 2050      # same numbers as the daily quota
    assert usage.current_job() is None                                            # released when the job ended


def test_script_job_records_ai_tokens(env):
    from app import db, usage
    vid = new_video("short", status="idea_approved")
    jid, _ = run_as_job("script", vid)
    led = usage.ledger(jid)
    assert led and all(r["resource"] == "llm" for r in led)
    r = led[0]
    from app.config import settings
    assert r["operation"].startswith("Writing the script") and settings.get("llm.model") in r["operation"]
    assert r["prompt_tokens"] > 50 and r["output_tokens"] > 10 and r["seconds"] >= 1.5
    assert db.quota_used() == 0                                                   # the local AI uses no YouTube quota


def test_uses_outside_a_job_are_not_tagged(env):
    from app import db, usage
    usage.set_job(None)
    db.record_quota("channels.list", 1)                                           # e.g. ./ytm.sh auth
    assert db.quota_used() == 1
    assert db.one("SELECT COUNT(*) AS n FROM job_usage")["n"] == 0


def test_metering_is_per_thread(env):
    """Only the worker thread's uses belong to the running job, not a dashboard request running at the same time."""
    import threading
    from app import db, usage
    jid = make_job("upload")
    usage.set_job(jid)
    t = threading.Thread(target=lambda: db.record_quota("search.list", 100))
    t.start(); t.join()
    db.record_quota("videos.insert", 1600)
    usage.set_job(None)
    assert [r["operation"] for r in usage.ledger(jid)] == ["videos.insert"]


def test_metering_never_breaks_quota_or_ai(env, monkeypatch):
    from app import db, llm, usage
    usage.set_job(make_job("research"))
    monkeypatch.setattr(usage, "_add", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    db.record_quota("videos.list", 1)                                             # still recorded in the daily quota
    assert db.quota_used() == 1
    assert isinstance(llm.chat_json("You are a YouTube SEO specialist.", "title for: passkeys"), dict)
    usage.set_job(None)


def test_usage_api_summary_and_ledger(client, env, yt):
    from app import db
    vid = ready_video(env, "short")
    jid, _ = run_as_job("upload", vid)
    sid, _ = run_as_job("script", new_video("short", status="idea_approved"))
    assert client.get("/api/usage").status_code == 401
    u = client.get("/api/usage", headers=H).json()
    assert u["youtube"]["used"] == 1650 and u["youtube"]["by_jobs"] == 1650 and u["youtube"]["outside_jobs"] == 0
    assert u["youtube"]["limit"] == 10000 and u["youtube"]["remaining"] == 8350
    jobs = {j["id"]: j for j in u["jobs"]}
    assert jobs[jid]["youtube_units"] == 1650 and jobs[jid]["tokens"] == 0
    assert jobs[sid]["llm_calls"] >= 1 and jobs[sid]["tokens"] == jobs[sid]["prompt_tokens"] + jobs[sid]["output_tokens"] > 0
    kinds = {k["kind"]: k for k in u["by_kind"]}
    assert kinds["upload"]["avg_youtube_units"] == 1650 and kinds["script"]["avg_tokens"] > 0
    assert u["llm"]["last24h"]["tokens"] == u["period"]["tokens"] > 0
    led = client.get(f"/api/jobs/{jid}/usage", headers=H).json()
    assert {r["operation"] for r in led} == {"videos.insert", "thumbnails.set"}
    assert client.get("/api/jobs/999999/usage", headers=H).status_code == 404
    db.record_quota("channels.list", 1)
    assert client.get("/api/usage", headers=H).json()["youtube"]["outside_jobs"] == 1


def test_jobs_tab_has_the_quota_section(client):
    html = client.get("/").text
    assert html.index('id="jobs-progress"') < html.index('id="jobs-usage"') < html.index('id="jobs-body"')
    js = client.get("/static/activity.js").text
    assert "Quota utilization" in js and "/api/usage" in js
