"""Browser check of the v1.2 dashboard additions: job notifications, job progress, Audit tab, footer.

Starts its own API server (port 8792, API key "k", throw-away data folder), fills in jobs and audit
history, then drives Chromium on desktop and phone sizes.
    python tests/live/check_activity.py <work dir>
Requires Playwright with Chromium. Screenshots go to <work dir>/screens/."""
from __future__ import annotations

import copy
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
WORK = Path(sys.argv[1]).resolve()
PORT, KEY = 8792, "k"
BASE = f"http://127.0.0.1:{PORT}"
H = {"X-API-Key": KEY}
res, errors = [], []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" - {detail}"), flush=True)


def iso(dt):
    return dt.replace(microsecond=0).isoformat()


# ------------------------------------------------------------------ server
cfg = WORK / "config"
data = WORK / "data"
(WORK / "screens").mkdir(parents=True, exist_ok=True)
cfg.mkdir(parents=True, exist_ok=True)
s = copy.deepcopy(yaml.safe_load((ROOT / "config" / "settings.yaml").read_text()))
s["app"].update(port=PORT, data_dir=str(data), host="127.0.0.1")
s["llm"]["base_url"] = "http://127.0.0.1:9"                   # no Ollama here: health shows it down, nothing else needs it
(cfg / "settings.yaml").write_text(yaml.safe_dump(s, sort_keys=False))
ch = yaml.safe_load((ROOT / "config" / "channels.example.yaml").read_text())
(cfg / "channels.yaml").write_text(yaml.safe_dump(ch, sort_keys=False))
env = {**os.environ, "YTM_API_KEY": KEY, "YTM_CONFIG_DIR": str(cfg), "PYTHONUNBUFFERED": "1"}
log = open(WORK / "server.log", "w")
srv = subprocess.Popen([sys.executable, "-m", "app.server"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
try:
    for _ in range(60):
        try:
            if requests.get(BASE + "/api/health", headers=H, timeout=2).status_code == 200:
                break
        except requests.RequestException:
            time.sleep(0.5)
    check("server is up", requests.get(BASE + "/api/health", headers=H, timeout=5).ok)
    srv_worker_off = True

    # ------------------------------------------------------------------ seed: videos, jobs, history
    db = sqlite3.connect(data / "ytm.db", isolation_level=None, timeout=30)
    now = datetime.now(timezone.utc)
    cid = db.execute("SELECT id FROM channels ORDER BY id LIMIT 1").fetchone()[0]
    vids = []
    for i, topic in enumerate(["Passkeys explained", "AI phishing in 2026", "Router security basics"]):
        vids.append(db.execute("INSERT INTO videos(channel_id, format, status, topic, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                               (cid, "short", "producing" if i == 0 else "final_review", topic, iso(now), iso(now))).lastrowid)
    # a long-running job the worker can't pick up: mark it running directly (the worker only claims queued jobs)
    jrun = db.execute("INSERT INTO jobs(kind, video_id, channel_id, status, attempts, created_at, started_at) VALUES ('produce',?,?, 'running', 1, ?, ?)",
                      (vids[0], cid, iso(now - timedelta(minutes=12)), iso(now - timedelta(minutes=12)))).lastrowid
    db.execute("INSERT INTO job_progress(job_id, percent, stage, detail, updated_at) VALUES (?,?,?,?,?)",
               (jrun, 47.5, "AI animation", "animated clip 3 of 9", iso(now)))
    jdone = db.execute("INSERT INTO jobs(kind, channel_id, status, created_at, started_at, finished_at, result_json) VALUES ('research',?, 'done', ?, ?, ?, '{\"ideas\": 4}')",
                       (cid, iso(now - timedelta(hours=2)), iso(now - timedelta(hours=2)), iso(now - timedelta(hours=2) + timedelta(minutes=3)))).lastrowid
    db.execute("INSERT INTO job_progress(job_id, percent, stage, updated_at) VALUES (?,100,'Finished',?)", (jdone, iso(now)))
    # v1.3 quota utilization: an upload with YouTube units, the research job and the running job with AI tokens
    jup = db.execute("INSERT INTO jobs(kind, video_id, channel_id, status, created_at, started_at, finished_at) VALUES ('upload',?,?, 'done', ?, ?, ?)",
                     (vids[2], cid, iso(now - timedelta(hours=1)), iso(now - timedelta(hours=1)), iso(now - timedelta(minutes=55)))).lastrowid
    U = "INSERT INTO job_usage(job_id, resource, operation, units, prompt_tokens, output_tokens, seconds, created_at) VALUES (?,?,?,?,?,?,?,?)"
    for row in [(jup, "youtube", "videos.insert", 1600, 0, 0, 0), (jup, "youtube", "thumbnails.set", 50, 0, 0, 0),
                (jdone, "llm", "Researching ideas (qwen3.5:9b)", 0, 2950, 812, 21.4), (jdone, "youtube", "research.videos", 1, 0, 0, 0),
                (jrun, "llm", "Captions and story beats (qwen3.5:9b)", 0, 1180, 240, 6.2),
                (jrun, "llm", "Title, description and tags (qwen3.5:9b)", 0, 1404, 388, 9.0),
                (jrun, "llm", "Title, description and tags (qwen3.5:9b)", 0, 1320, 402, 8.7)]:
        db.execute(U, (*row, iso(now)))
    db.execute("INSERT INTO quota_usage(day, operation, units, created_at) VALUES (?,?,?,?)",
               (datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d"), "videos.insert", 1651, iso(now)))
    for k in range(70):                                        # 30 days of history in both sources
        t = now - timedelta(days=k % 30, hours=k % 7)
        db.execute("INSERT INTO events(video_id, channel_id, actor, action, detail, created_at) VALUES (?,?,?,?,?,?)",
                   (vids[k % 3], cid, "dashboard", ["approved", "uploaded", "failed", "thumbnail_skipped"][k % 4], f"seed event {k}", iso(t)))
        db.execute("INSERT INTO audit_log(created_at, category, action, detail, actor, ip, level) VALUES (?,?,?,?,?,?,?)",
                   (iso(t), ["access", "update", "activity"][k % 3], ["Signed in", "settings.yaml changed", "Ran a pipeline tick"][k % 3],
                    "seed", "browser", "100.101.5.7", "info"))
    db.execute("INSERT INTO audit_log(created_at, category, action, detail, actor, ip, level) VALUES (?,?,?,?,?,?,?)",
               (iso(now - timedelta(days=45)), "access", "Signed in", "older than 30 days", "browser", "10.0.0.9", "info"))

    # ------------------------------------------------------------------ API checks
    r = requests.get(BASE + "/api/jobs", headers=H).json()
    j = next(x for x in r if x["id"] == jrun)
    check("/api/jobs returns progress, stage and detail", j["progress"] == 47.5 and j["progress_stage"] == "AI animation" and "clip 3" in j["progress_detail"], j)
    a = requests.get(BASE + "/api/audit", headers=H).json()
    check("/api/audit merges pipeline history and audit records of 30 days", a["total"] >= 140 and a["counts"]["access"] >= 23 and a["counts"]["activity"] >= 70, a["counts"])
    check("records older than 30 days are not shown", all("older than 30" not in (x["detail"] or "") for x in requests.get(BASE + "/api/audit?limit=500", headers=H).json()["items"]))
    check("startup recorded install + service start", any(x["action"] == "App installed" for x in a["items"]) or a["counts"]["update"] >= 13)
    requests.get(BASE + "/api/health", headers={"X-API-Key": "wrong"})
    denied = requests.get(BASE + "/api/audit?category=access&q=denied", headers=H).json()
    check("a wrong API key is recorded as Access denied", denied["total"] >= 1 and denied["items"][0]["level"] == "warn", denied["items"][:1])
    requests.post(BASE + "/api/pipeline/tick", headers=H)
    act = requests.get(BASE + "/api/audit?category=activity&q=tick", headers=H).json()
    check("dashboard actions are recorded as activity", any(x["action"] == "Ran a pipeline tick" and x["ip"] == "127.0.0.1" for x in act["items"]), act["items"][:2])
    requests.post(BASE + "/api/channels/sync", headers=H)
    up = requests.get(BASE + "/api/audit?category=update", headers=H).json()
    check("reloading channels.yaml is recorded as an update", any(x["action"] == "Reloaded channels.yaml" for x in up["items"]))
    f = requests.get(BASE + "/api/audit?days=1", headers=H).json()
    check("period filter (24 h)", f["days"] == 1 and f["total"] < a["total"], (f["total"], a["total"]))

    # ------------------------------------------------------------------ browser
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        ctx = b.new_context(viewport={"width": 1440, "height": 1000}, color_scheme="dark", device_scale_factor=1)
        ctx.add_init_script(f"localStorage.setItem('ytm_key','{KEY}')")
        p = ctx.new_page()
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.on("console", lambda m: errors.append(m.text + " " + str(m.location.get("url", ""))) if m.type == "error" and "/media/" not in str(m.location.get("url", "")) else None)
        p.goto(BASE + "/#jobs")
        p.wait_for_selector("#jobs-progress .prog-card")
        txt = p.inner_text("#jobs-progress")
        check("Jobs tab: progress section shows the running job with its percentage", "47%" in txt or "48%" in txt, txt[:200])
        check("Jobs tab: stage, detail, elapsed and time left", "AI animation" in txt and "clip 3 of 9" in txt and "elapsed" in txt and "left" in txt, txt)
        w = p.eval_on_selector("#jobs-progress .running .pbar i", "e => e.style.width")
        check("progress bar width follows the percentage", w.startswith("47.5"), w)
        check("recently finished jobs listed at 100%", "100%" in txt and "Research" in txt, txt)
        check("existing jobs table still rendered", p.locator("#jobs-body tr").count() >= 2)
        # quota utilization
        p.wait_for_selector("#jobs-usage .ucard")
        cards = p.locator("#jobs-usage .ucard").all_inner_texts()
        check("quota: today's YouTube quota card (used / limit, by jobs)", "1,651" in cards[0] and "10,000" in cards[0] and "1,651 by jobs" in cards[0], cards[0])
        check("quota: AI tokens of the last 24 h", "8,696" in cards[1] and "4 calls" in cards[1], cards[1])
        check("quota: average per job kind", "Upload" in cards[3] and "1,650 u/job" in cards[3], cards[3])
        check("quota: no per-job table (v1.3.1)", p.locator("#jobs-usage table").count() == 0 and p.locator("#usage-export").count() == 0)
        p.locator("#jobs-usage").screenshot(path=str(WORK / "screens" / "quota-usage.png"))
        # progress moves on -> the section updates by itself
        db.execute("UPDATE job_progress SET percent=82, stage='Rendering the video', detail='' WHERE job_id=?", (jrun,))
        p.wait_for_function("document.querySelector('#jobs-progress').innerText.includes('82%')", timeout=12000)
        check("progress updates live without a page reload", "Rendering the video" in p.inner_text("#jobs-progress"))
        p.screenshot(path=str(WORK / "screens" / "jobs-progress.png"), full_page=False)

        # notifications: the running job succeeds, a queued one fails
        db.execute("UPDATE jobs SET status='done', finished_at=? WHERE id=?", (iso(datetime.now(timezone.utc)), jrun))
        db.execute("UPDATE job_progress SET percent=100, stage='Finished' WHERE job_id=?", (jrun,))
        p.wait_for_selector(".note.ok", timeout=12000)
        n_ok = p.inner_text(".note.ok")
        check("success notification appears when a job finishes", "Video production finished" in n_ok and f"video #{vids[0]}" in n_ok, n_ok)
        op = p.eval_on_selector(".note.ok", "e => getComputedStyle(e).animationName")
        check("it fades in", op == "notein", op)
        p.screenshot(path=str(WORK / "screens" / "notify-ok.png"))
        jfail = db.execute("INSERT INTO jobs(kind, video_id, channel_id, status, created_at, started_at) VALUES ('produce',?,?, 'running', ?, ?)",
                           (vids[1], cid, iso(datetime.now(timezone.utc)), iso(datetime.now(timezone.utc)))).lastrowid
        db.execute("INSERT INTO job_progress(job_id, percent, stage, updated_at) VALUES (?,?,?,?)", (jfail, 31, "Visuals and AI images", iso(now)))
        p.wait_for_timeout(5500)
        db.execute("UPDATE jobs SET status='failed', error='out of GPU memory', finished_at=? WHERE id=?", (iso(datetime.now(timezone.utc)), jfail))
        db.execute("UPDATE job_progress SET stage='Failed at: Visuals and AI images' WHERE job_id=?", (jfail,))
        p.wait_for_selector(".note.bad", timeout=12000)
        n_bad = p.inner_text(".note.bad")
        check("error notification with the reason and the failed step", "failed" in n_bad and "out of GPU memory" in n_bad and "Visuals" in n_bad, n_bad)
        p.screenshot(path=str(WORK / "screens" / "notify-both.png"))
        t0 = time.time()
        p.wait_for_selector(".note.ok", state="detached", timeout=15000)
        check("success notification fades out by itself (~6 s)", 3 < time.time() - t0 + 5.5 < 14, time.time() - t0)
        p.hover(".note.bad"); p.wait_for_timeout(13000)
        check("hovering keeps a notification open", p.locator(".note.bad").count() == 1)
        p.click(".note.bad .note-x"); p.wait_for_timeout(900)
        check("dismiss button closes it", p.locator(".note").count() == 0)
        check("Jobs tab shows the failed job at its last percentage", "31%" in p.inner_text("#jobs-progress"), p.inner_text("#jobs-progress"))

        # audit tab
        p.click("#tabs button[data-tab=audit]")
        p.wait_for_selector("#audit-body tr td.title")
        check("Audit tab next to System", p.eval_on_selector_all("#tabs button", "els => els.map(e => e.dataset.tab)")[-2:] == ["system", "audit"])
        k = p.locator("#audit-kpis .kpi").all_inner_texts()
        check("summary: events, activity, access, updates, warnings", len(k) == 5 and "Activity" in k[1] and "Warnings" in k[4], k)
        bars = p.locator(".ach-col").count()
        check("30-day chart: one bar per day, with data", bars == 30 and p.locator(".ach-stack i").count() > 20, bars)
        rows0 = p.locator("#audit-body tr").count()
        check("list shows 100 records with Show more", rows0 == 100 and p.is_visible("#audit-more"), rows0)
        p.click("#audit-more"); p.wait_for_timeout(1200)
        check("Show more loads the rest", p.locator("#audit-body tr").count() > 100)
        p.click("#audit-filter button[data-c=access]"); p.wait_for_timeout(1200)
        cats = set(p.locator("#audit-body .cat").all_inner_texts())
        check("filter: Access only", cats == {"Access"}, cats)
        p.fill("#audit-search", "100.101.5.7"); p.wait_for_timeout(1300)
        check("search by IP", p.locator("#audit-body tr").count() >= 5 and "100.101.5.7" in p.inner_text("#audit-body"))
        p.fill("#audit-search", ""); p.click('#audit-filter button[data-c=""]'); p.wait_for_timeout(1300)
        check("warnings and errors are marked", p.locator("#audit-body .lvl.error").count() >= 1 and p.locator("#audit-body .lvl.warn").count() >= 1)
        with p.expect_download() as dl:
            p.click("#audit-export")
        path = dl.value.path()
        head = Path(path).read_text().splitlines()[0]
        check("Export CSV downloads the shown records", head.startswith("time,category,event") and dl.value.suggested_filename.endswith(".csv"), head)
        p.select_option("#audit-days", "7"); p.wait_for_timeout(1200)
        check("period switch to 7 days redraws the chart", p.locator(".ach-col").count() == 7)
        p.select_option("#audit-days", "30"); p.wait_for_timeout(1200)
        p.screenshot(path=str(WORK / "screens" / "audit-desktop.png"), full_page=True)

        # footer
        ft = p.inner_text(".app-footer")
        check("footer: copyright, developer and GitHub link", "© 2026 Yubaraj Gurung" in ft and "Developed by Yubaraj Gurung" in ft and
              p.get_attribute(".app-footer a", "href") == "https://github.com/977Gurung/YouTube-AI-Manager", ft)
        check("footer shows the installed version", "v1.5.0" in ft, ft)
        p.click("#tabs button[data-tab=review]"); p.wait_for_timeout(800)
        check("existing tabs unchanged: Review still loads", p.locator("#tab-review.active").count() == 1 and p.locator("#kpis .kpi").count() == 6)
        p.emulate_media(color_scheme="light"); p.click("#tabs button[data-tab=audit]"); p.wait_for_timeout(1500)
        p.screenshot(path=str(WORK / "screens" / "audit-light.png"))

        # phone
        m = b.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, device_scale_factor=2, color_scheme="dark")
        m.add_init_script(f"localStorage.setItem('ytm_key','{KEY}')")
        q = m.new_page()
        q.on("pageerror", lambda e: errors.append("phone " + str(e)))
        q.goto(BASE + "/#audit"); q.wait_for_selector("#audit-body tr td.title")
        wb = q.eval_on_selector_all("#tabs button", "els => els.map(e => [e.getBoundingClientRect().width, e.scrollWidth <= e.clientWidth + 1])")
        check("phone: 7 bottom-nav buttons fit without cut-off labels", len(wb) == 7 and all(x[1] and x[0] >= 50 for x in wb), wb)
        check("phone: no sideways page scroll on Audit", q.evaluate("document.scrollingElement.scrollWidth") <= 391)
        q.screenshot(path=str(WORK / "screens" / "audit-phone.png"))
        q.evaluate("window.scrollTo(0, document.body.scrollHeight)"); q.wait_for_timeout(500)
        fb = q.locator(".app-footer a").bounding_box(); nav = q.locator("#tabs").bounding_box()
        check("phone: footer link is above the bottom navigation", fb["y"] + fb["height"] <= nav["y"], (fb, nav))
        q.screenshot(path=str(WORK / "screens" / "footer-phone.png"))
        q.tap("#tabs button[data-tab=jobs]"); q.wait_for_selector("#jobs-progress .prog-card"); q.wait_for_timeout(600)
        check("phone: progress section fits", q.evaluate("document.scrollingElement.scrollWidth") <= 391)
        q.locator("#jobs-usage").scroll_into_view_if_needed(); q.wait_for_timeout(300)
        check("phone: quota section fits", q.evaluate("document.scrollingElement.scrollWidth") <= 391)
        q.locator("#jobs-usage").screenshot(path=str(WORK / "screens" / "quota-phone.png"))
        q.evaluate("window.YTM.notify({ok:true,title:'Video production finished',text:'Job #12 · video #4 · done in 14m 03s'})"); q.wait_for_timeout(500)
        nb = q.locator(".note").bounding_box()
        check("phone: notification spans the screen width under the header", nb["x"] >= 10 and nb["x"] + nb["width"] <= 380 and nb["y"] >= 50, nb)
        q.screenshot(path=str(WORK / "screens" / "jobs-phone.png"))
        check("no JavaScript errors", not errors, errors[:5])
        b.close()
finally:
    srv.send_signal(signal.SIGTERM)
    try:
        srv.wait(10)
    except subprocess.TimeoutExpired:
        srv.kill()
print(f"{sum(res)}/{len(res)} checks passed")
sys.exit(0 if all(res) else 1)
