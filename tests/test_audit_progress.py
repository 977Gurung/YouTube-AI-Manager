"""v1.2: job progress, the system audit log and the dashboard additions."""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import new_video
from test_agents import scripted
from test_api_cli import H, KEY, client  # noqa: F401 - fixture


# =========================================================================== progress
def test_produce_ranges_cover_0_to_100_in_order():
    from app import progress
    r = progress.produce_ranges()
    assert list(r) == ["voice", "media", "animate", "captions", "video", "thumbnail", "seo"]
    assert r["voice"][1] == 0 and r["seo"][2] == pytest.approx(100)
    assert all(a[2] == pytest.approx(b[1]) for a, b in zip(r.values(), list(r.values())[1:]))


def test_progress_steps_sub_and_finish(env):
    from app import db, progress
    jid = db.ex("INSERT INTO jobs(kind, status, created_at) VALUES ('produce','running',?)", (db.now_iso(),))
    row = lambda: db.one("SELECT * FROM job_progress WHERE job_id=?", (jid,))
    progress.begin(jid)
    assert row()["percent"] == 0 and row()["stage"] == "Starting"
    progress.step("AI animation", 40, 80)
    assert row()["percent"] == 40 and row()["stage"] == "AI animation"
    progress.sub(1, 4, "clip 1 of 4")
    assert row()["percent"] == 50 and row()["detail"] == "clip 1 of 4"
    progress.sub(9, 4)                                            # clamped to the step's end
    assert row()["percent"] == 80
    progress.finish(jid, False, "boom")
    assert row()["percent"] == 80 and row()["stage"] == "Failed at: AI animation"
    progress.begin(jid)
    progress.finish(jid, True)
    assert row()["percent"] == 100 and row()["stage"] == "Finished"
    progress.sub(1, 2)                                            # no job attached any more: nothing happens
    assert row()["percent"] == 100


def test_progress_never_raises_without_a_job_or_table(env, monkeypatch):
    from app import db, progress
    progress.attach(None)
    progress.step("x", 0, 10)
    progress.sub(1, 2)
    monkeypatch.setattr(db, "ex", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    progress.begin(123)                                           # swallowed


def test_worker_reports_progress_through_a_real_production(env):
    """The worker runs produce in a child process; the progress row ends at 100 % with every step seen."""
    from app import db, pipeline, worker
    vid = scripted("short")
    stages = []
    orig = pipeline.progress.step
    pipeline.progress.step = lambda stage, lo, hi, detail="": (stages.append((stage, round(lo))), orig(stage, lo, hi, detail))[1]
    try:
        jid = pipeline.enqueue("produce", vid)
        job = worker.claim()
        assert job["id"] == jid
        worker.progress.begin(jid)
        res = pipeline.run_job(job)                               # same code path as the child process
        worker.finish(job, "done", res)
        worker.progress.finish(jid, True)
    finally:
        pipeline.progress.step = orig
    assert [s for s, _ in stages] == ["Voice-over", "Visuals and AI images", "AI animation", "Captions and story beats",
                                      "Rendering the video", "Thumbnail", "Title, description and tags"]
    assert [p for _, p in stages] == sorted(p for _, p in stages)
    p = db.one("SELECT * FROM job_progress WHERE job_id=?", (jid,))
    assert p["percent"] == 100 and p["stage"] == "Finished"


def test_jobs_api_includes_progress(client, env):
    from app import db
    jid = db.ex("INSERT INTO jobs(kind, status, created_at, started_at) VALUES ('research','running',?,?)", (db.now_iso(), db.now_iso()))
    db.ex("INSERT INTO job_progress(job_id, percent, stage, detail, updated_at) VALUES (?,?,?,?,?)", (jid, 42.5, "Researching ideas", "", db.now_iso()))
    j = next(x for x in client.get("/api/jobs", headers=H).json() if x["id"] == jid)
    assert j["progress"] == 42.5 and j["progress_stage"] == "Researching ideas" and "progress_at" in j
    old = db.ex("INSERT INTO jobs(kind, status, created_at) VALUES ('analytics','done',?)", (db.now_iso(),))
    j2 = next(x for x in client.get("/api/jobs", headers=H).json() if x["id"] == old)
    assert j2["progress"] is None                                 # jobs from before v1.2 simply have none


# =========================================================================== audit
def test_audit_api_requires_key_and_returns_30_days(client, env):
    from app import audit, db
    assert client.get("/api/audit").status_code == 401
    old = (db.now_utc() - timedelta(days=40)).isoformat()
    db.ex("INSERT INTO audit_log(created_at, category, action, actor) VALUES (?,?,?,?)", (old, "access", "ancient", "x"))
    db.log_event(None, "approved", "video looked good", actor="dashboard")
    r = client.get("/api/audit", headers=H).json()
    acts = [x["action"] for x in r["items"]]
    assert "ancient" not in acts and "approved" in acts                       # pipeline history included
    assert any(x["action"] == "App installed" for x in r["items"])            # first start
    assert any(x["action"] == "Service started" for x in r["items"])
    assert set(r["counts"]) == {"activity", "access", "update"} and r["retention_days"] == 30
    assert r["daily"] and {"day", "activity", "access", "update"} <= set(r["daily"][0])
    assert audit.purge() >= 1                                                 # the 40-day-old record is deleted
    assert db.one("SELECT COUNT(*) AS n FROM audit_log WHERE action='ancient'")["n"] == 0


def test_access_records_sign_in_once_and_denied_keys(client, env):
    from app import audit, db
    audit._seen.clear()
    for _ in range(5):
        client.get("/api/stats", headers=H)
    client.get("/api/stats", headers={"X-API-Key": "nope"})
    rows = db.q("SELECT * FROM audit_log WHERE category='access' ORDER BY id")
    signed = [r for r in rows if r["action"] in ("Signed in", "API access")]
    denied = [r for r in rows if r["action"] == "Access denied"]
    assert len(signed) == 1 and signed[0]["ip"] == "testclient"                # once per device per 30 minutes
    assert len(denied) == 1 and denied[0]["level"] == "warn" and "/api/stats" in denied[0]["detail"]
    assert KEY not in str(rows) and "nope" not in str(rows)                    # keys are never written down


def test_actions_and_config_changes_are_recorded(client, env):
    from app import audit, db
    vid = new_video(status="idea_pending")
    client.post(f"/api/videos/{vid}/approve", headers=H, json={})
    client.post("/api/pipeline/tick", headers=H)
    client.post("/api/videos/99999/approve", headers=H, json={})              # refused -> warning
    (env.cfg_dir / "channels.yaml").write_text((env.cfg_dir / "channels.yaml").read_text() + "\n# edited\n")
    client.post("/api/channels/sync", headers=H)
    rows = {r["action"]: r for r in db.q("SELECT * FROM audit_log")}
    assert rows[f"Approved video #{vid}"]["category"] == "activity"
    assert "Ran a pipeline tick" in rows and rows["Approved video #99999"]["level"] == "warn"
    assert rows["Reloaded channels.yaml"]["category"] == "update"
    assert rows["channels.yaml changed"]["category"] == "update"
    # search and filter
    r = client.get("/api/audit?category=update&q=channels", headers=H).json()
    assert r["items"] and all(x["category"] == "update" for x in r["items"])
    assert client.get(f"/api/audit?q=%23{vid}", headers=H).json()["total"] >= 1


def test_version_change_is_recorded_once(env, monkeypatch):
    from app import audit, db
    audit.check_changes()
    db.ex("UPDATE app_state SET value='1.1.0' WHERE key='version'")
    assert "version" in audit.check_changes()
    assert audit.check_changes() == []
    row = db.one("SELECT * FROM audit_log WHERE action='App updated'")
    assert row and "1.1.0 →" in row["detail"]


def test_env_change_recorded_without_contents(env):
    from app import audit, db
    from app.config import ROOT
    audit.check_changes()
    db.ex("UPDATE app_state SET value='different' WHERE key='hash:.env'")
    audit.check_changes()
    row = db.one("SELECT * FROM audit_log WHERE action LIKE '.env%'")
    assert row and row["level"] == "warn" and "not recorded" in row["detail"]


def test_worker_jobs_appear_in_the_audit_log(env):
    from app import db, pipeline, worker
    vid = new_video(status="idea_approved")
    pipeline.enqueue("script", vid)
    w = worker.Worker()
    job = worker.claim()
    worker.progress.begin(job["id"])
    try:
        worker.finish(job, "done", pipeline.run_job(job))
        worker.audit.record("activity", f"Job #{job['id']} {job['kind']} finished", worker._target(job), "worker")
    finally:
        del w
    assert db.one("SELECT * FROM audit_log WHERE action LIKE 'Job #% script finished'")["detail"] == f"video #{vid}"


def test_cli_commands_are_audited(env):
    from test_api_cli import cli
    r = cli(env, "sync-channels")
    assert r.returncode == 0
    from app import db
    row = db.one("SELECT * FROM audit_log WHERE action='Reloaded channels.yaml' AND actor='server console'")
    assert row and row["category"] == "update"


# =========================================================================== dashboard files
def test_dashboard_has_audit_tab_footer_and_scripts(client):
    html = client.get("/").text
    assert 'data-tab="audit"' in html and 'id="tab-audit"' in html and 'id="jobs-progress"' in html
    assert "Developed by <b>Yubaraj Gurung</b>" in html and "https://github.com/977Gurung/YouTube-AI-Manager" in html
    assert html.index("/static/app.js") < html.index("/static/activity.js") < html.index("/static/system.js")
    assert client.get("/static/activity.js").status_code == 200
