// v1.2 additions: job notifications, job progress (Jobs tab), the Audit tab and the footer.
// Loaded after app.js and before system.js; it only adds to the dashboard and leaves existing behaviour as it is.
(() => {
  const { $, $$, esc, api, state, loaders, setHTML } = window.YTM;
  const KIND = { produce: "Video production", script: "Script", research: "Research", upload: "Upload", analytics: "Analytics sync" };
  const kindName = (k) => KIND[k] || k;
  const target = (j) => j.video_id ? `video #${j.video_id}` : (j.channel_slug || "all channels");
  const dur = (s) => {
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h ? `${h}h ${m}m` : m ? `${m}m ${String(r).padStart(2, "0")}s` : `${r}s`;
  };
  const secsBetween = (a, b) => (new Date(b || Date.now()) - new Date(a)) / 1000;
  const fmt = (iso) => new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "medium" });

  // ================================================================ notifications (fade in, fade out)
  const stack = $("#notify");
  function notify({ ok, title, text, onOpen }) {
    if (!stack) return;
    const n = document.createElement("div");
    n.className = "note " + (ok ? "ok" : "bad");
    n.setAttribute("role", ok ? "status" : "alert");
    n.innerHTML = `<span class="note-ic"><svg><use href="#${ok ? "i-check" : "i-alert"}"/></svg></span>
      <div class="note-body"><b>${esc(title)}</b><span>${esc(text)}</span></div>
      <button class="note-x" aria-label="Dismiss"><svg><use href="#i-close"/></svg></button>
      <i class="note-time" style="animation-duration:${ok ? 6 : 12}s"></i>`;
    let timer = null, left = ok ? 6000 : 12000, startedAt = 0;
    const close = () => {
      if (n.classList.contains("out")) return;
      clearTimeout(timer); n.classList.add("out");
      n.addEventListener("animationend", () => n.remove(), { once: true });
      setTimeout(() => n.remove(), 600);
    };
    const run = () => { startedAt = Date.now(); timer = setTimeout(close, left); };
    n.onmouseenter = () => { clearTimeout(timer); left -= Date.now() - startedAt; n.classList.add("paused"); };
    n.onmouseleave = () => { n.classList.remove("paused"); run(); };
    $(".note-x", n).onclick = (e) => { e.stopPropagation(); close(); };
    if (onOpen) { n.classList.add("click"); n.onclick = () => { close(); onOpen(); }; }
    stack.prepend(n);
    while (stack.children.length > 4) stack.lastElementChild.remove();
    run();
  }
  window.YTM.notify = notify;

  const seen = new Map();          // job id -> last status
  let first = true, lastJobs = [];
  async function watchJobs() {
    if (document.hidden || !window.YTM.key()) return;
    let rows;
    try { rows = await api("/api/jobs?limit=30"); } catch (e) { return; }
    lastJobs = rows;
    let finished = 0;
    for (const j of rows.slice().reverse()) {
      const before = seen.get(j.id);
      seen.set(j.id, j.status);
      if (first || !["done", "failed"].includes(j.status)) continue;
      if (before === undefined ? true : ["queued", "running"].includes(before)) {
        if (before === undefined && j.finished_at && secsBetween(j.finished_at) > 60) continue;   // old history, not news
        finished++;
        const took = j.started_at && j.finished_at ? ` in ${dur(secsBetween(j.started_at, j.finished_at))}` : "";
        notify(j.status === "done"
          ? { ok: true, title: `${kindName(j.kind)} finished`, text: `Job #${j.id} · ${target(j)} · done${took}`,
              onOpen: j.video_id ? () => window.openVideo(j.video_id) : null }
          : { ok: false, title: `${kindName(j.kind)} failed`, text: `Job #${j.id} · ${target(j)}${j.progress_stage ? " · " + j.progress_stage.replace(/^Failed at: /, "at ") : ""} — ${(j.error || "see the Jobs tab").slice(0, 160)}`,
              onOpen: j.video_id ? () => window.openVideo(j.video_id) : () => window.YTM.switchTab("jobs") });
      }
    }
    first = false;
    if (finished && $("#btn-refresh")) $("#btn-refresh").click();          // fresh lists everywhere
    if (state.tab === "jobs") renderProgress(rows);
  }

  // ================================================================ Jobs tab: progress section
  function bar(p, status) {
    const pct = Math.max(0, Math.min(100, Number(p) || 0));
    return `<div class="pbar ${status}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct.toFixed(0)}">
      <i style="width:${pct}%"></i></div>`;
  }
  function renderProgress(rows) {
    const el = $("#jobs-progress");
    if (!el) return;
    const running = rows.filter((j) => j.status === "running");
    const queued = rows.filter((j) => j.status === "queued").sort((a, b) => a.id - b.id);
    const recent = rows.filter((j) => ["done", "failed"].includes(j.status)).slice(0, 3);
    let html = "";
    for (const j of running) {
      const p = Number(j.progress) || 0, el_s = j.started_at ? secsBetween(j.started_at) : 0;
      const eta = p >= 3 && p < 100 ? el_s * (100 - p) / p : null;
      html += `<div class="prog-card running">
        <div class="prog-head"><span class="st producing">running</span><b>${esc(kindName(j.kind))}</b>
          <span class="muted">${j.video_id ? `<a href="#" onclick="openVideo(${j.video_id});return false">${esc(target(j))}</a>` : esc(target(j))} · job #${j.id}</span>
          <span class="prog-pct">${p.toFixed(0)}%</span></div>
        ${bar(p, "running")}
        <div class="prog-meta"><span>${esc(j.progress_stage || "Starting")}${j.progress_detail ? ` · <span class="muted">${esc(j.progress_detail)}</span>` : ""}</span>
          <span class="muted">${dur(el_s)} elapsed${eta !== null ? ` · about ${dur(eta)} left` : ""}</span></div></div>`;
    }
    if (!running.length) html += `<div class="prog-card idle"><span class="muted">No job is running right now.</span></div>`;
    if (queued.length) html += `<div class="prog-queue"><b>${queued.length} waiting</b> ${queued.slice(0, 6).map((j) =>
      `<span class="chip">${esc(kindName(j.kind))} · ${esc(target(j))} · 0%</span>`).join("")}${queued.length > 6 ? `<span class="muted">+${queued.length - 6} more</span>` : ""}</div>`;
    if (recent.length) html += `<div class="prog-recent">${recent.map((j) => {
      const ok = j.status === "done", p = ok ? 100 : Number(j.progress) || 0;
      return `<div class="prog-row"><span class="st ${ok ? "published" : "failed"}">${j.status}</span>
        <span class="prog-name">${esc(kindName(j.kind))} · ${esc(target(j))}</span>${bar(p, ok ? "done" : "failed")}
        <span class="prog-pct small">${p.toFixed(0)}%</span><span class="muted small hide-m">${j.finished_at ? fmtAgo(j.finished_at) : ""}</span></div>`;
    }).join("")}</div>`;
    setHTML(el, `<h3 class="sec">Progress</h3>${html}`);
  }
  const fmtAgo = (iso) => { const s = secsBetween(iso); return s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)}m ago` : s < 86400 ? `${Math.round(s / 3600)}h ago` : fmt(iso); };

  const origJobs = loaders.jobs;
  loaders.jobs = async () => {
    await origJobs();
    try { renderProgress(await api("/api/jobs?limit=30")); } catch (e) { /* the table above already shows the error */ }
    try { await loadUsage(); } catch (e) { /* idem */ }
  };
  setInterval(watchJobs, 5000);
  window.addEventListener("load", () => setTimeout(watchJobs, 800));
  document.addEventListener("visibilitychange", () => { if (!document.hidden) watchJobs(); });

  // ================================================================ Jobs tab: quota utilization (v1.3)
  const usage = { days: 30, data: null };
  const num = (n) => Number(n || 0).toLocaleString();
  const short = (n) => { n = Number(n || 0); return n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e4 ? Math.round(n / 1e3) + "k" : n.toLocaleString(); };
  const secs = (s) => s ? (s >= 90 ? `${Math.round(s / 60)} min` : `${Number(s).toFixed(1)} s`) : "—";
  // time left until YouTube resets the daily quota (midnight Pacific time), ticking every 30 s
  function resetText(iso) {
    if (!iso) return "resets daily";
    const at = new Date(iso), left = Math.max(0, (at - Date.now()) / 1000);
    const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60);
    const when = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return left < 60 ? "resets now" : `resets in ${h ? h + " h " : ""}${m} min (${when} your time)`;
  }
  setInterval(() => $$(".quota-reset").forEach((el) => (el.textContent = resetText(el.dataset.reset))), 30000);
  async function loadUsage() {
    const el = $("#jobs-usage");
    if (!el) return;
    const u = usage.data = await api(`/api/usage?days=${usage.days}&limit=1`);
    const yt = u.youtube, pct = yt.limit ? Math.min(100, (yt.used / yt.limit) * 100) : 0;
    const level = pct >= 90 ? "failed" : pct >= 70 ? "warn" : "done";
    const kinds = u.by_kind.map((k) => `<div class="uk-row"><span>${esc(kindName(k.kind))}</span><span class="muted">${k.jobs} job${k.jobs === 1 ? "" : "s"}</span>
      <span title="average AI tokens per job">${short(k.avg_tokens)} tok/job</span><span title="average YouTube quota units per job">${num(k.avg_youtube_units)} u/job</span></div>`).join("")
      || `<span class="muted small">No usage recorded yet. Jobs started from v1.3 on are metered.</span>`;
    setHTML(el, `<h3 class="sec">Quota utilization</h3>
      <div class="usage-cards">
        <div class="ucard"><span class="ulabel">YouTube API quota · today</span><b>${num(yt.used)} <small>/ ${num(yt.limit)} units</small></b>
          ${bar(pct, level)}<span class="muted small">${num(yt.remaining)} left · ${num(yt.by_jobs)} by jobs${yt.outside_jobs ? `, ${num(yt.outside_jobs)} outside jobs` : ""} · <span class="quota-reset" data-reset="${esc(yt.reset_at || "")}">${resetText(yt.reset_at)}</span></span></div>
        <div class="ucard"><span class="ulabel">AI tokens · last 24 h</span><b>${num(u.llm.last24h.tokens)}</b>
          <span class="muted small">${num(u.llm.last24h.llm_calls)} calls · ${secs(u.llm.last24h.llm_seconds)} of AI time · ${esc(u.llm.model)} (local, no cost)</span></div>
        <div class="ucard"><span class="ulabel">Last ${u.days} days</span><b>${short(u.period.tokens)} <small>tokens</small> · ${num(u.period.youtube_units)} <small>units</small></b>
          <span class="muted small">${num(u.period.prompt_tokens)} prompt + ${num(u.period.output_tokens)} output tokens · ${num(u.period.llm_calls)} AI calls</span></div>
        <div class="ucard kinds"><span class="ulabel">Average per job</span>${kinds}</div>
      </div>`);
  }

  // ================================================================ Audit tab
  const audit = { cat: "", q: "", days: 30, items: [], limit: 100, total: 0 };
  const CAT = { activity: "Activity", access: "Access", update: "Update" };
  // the list keeps how many rows you opened ("Show more") across the automatic refresh
  async function loadAudit(reset = false) {
    if (reset) audit.limit = 100;
    const qs = new URLSearchParams({ category: audit.cat, q: audit.q, days: audit.days, limit: audit.limit, offset: 0,
                                     tz: String(-new Date().getTimezoneOffset()) });
    const r = await api("/api/audit?" + qs);
    audit.items = r.items;
    audit.total = r.total;
    const all = r.counts.activity + r.counts.access + r.counts.update;
    const k = (cls, n, label, cat) => `<button class="kpi ${cls} ${audit.cat === cat ? "sel" : ""}" onclick="auditCat('${cat}')"><b>${n.toLocaleString()}</b><span>${label}</span></button>`;
    setHTML($("#audit-kpis"), [k("", all, `Events · ${r.days} days`, ""), k("info", r.counts.activity, "Activity", "activity"),
      k("ok", r.counts.access, "Access", "access"), k("hot", r.counts.update, "Updates", "update"),
      `<div class="kpi ${r.problems ? "bad" : ""}"><b>${r.problems.toLocaleString()}</b><span>Warnings / errors</span></div>`].join(""));
    renderChart(r.daily, r.days);
    renderAuditRows();
    $("#audit-sub").textContent = `System activity, access and updates of the last ${r.days} days. Records older than ${r.retention_days} days are deleted automatically.`;
  }
  function renderChart(daily, days) {
    const map = Object.fromEntries(daily.map((d) => [d.day, d]));
    const out = [], today = new Date();
    for (let i = days - 1; i >= 0; i--) {
      const d = new Date(today); d.setDate(today.getDate() - i);
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      out.push({ key, d, ...(map[key] || { activity: 0, access: 0, update: 0 }) });
    }
    const max = Math.max(1, ...out.map((x) => x.activity + x.access + x.update));
    const seg = (n, cls) => n ? `<i class="${cls}" style="height:${(n / max) * 100}%"></i>` : "";
    setHTML($("#audit-chart"), `<div class="ach-bars">${out.map((x, i) => {
      const tot = x.activity + x.access + x.update;
      const label = x.d.toLocaleDateString([], { day: "numeric", month: "short" });
      return `<div class="ach-col" title="${esc(label)}: ${tot} events (${x.activity} activity, ${x.access} access, ${x.update} updates)">
        <div class="ach-stack">${seg(x.update, "update")}${seg(x.access, "access")}${seg(x.activity, "activity")}</div>
        <span class="ach-x">${(out.length - 1 - i) % Math.ceil(days / (window.innerWidth < 600 ? 4 : 7)) === 0 ? esc(label) : ""}</span></div>`;
    }).join("")}</div>
    <div class="ach-legend"><span><i class="activity"></i>Activity</span><span><i class="access"></i>Access</span><span><i class="update"></i>Updates</span>
      <span class="muted">Peak ${max} / day</span></div>`);
  }
  function renderAuditRows() {
    const rows = audit.items;
    setHTML($("#audit-body"), rows.map((e) => `<tr class="lvl-${e.level}">
      <td class="muted nowrap hide-m" title="${esc(e.created_at)}">${esc(fmt(e.created_at))}</td>
      <td class="hide-m"><span class="cat ${e.category}">${CAT[e.category] || esc(e.category)}</span></td>
      <td class="title">${e.level !== "info" ? `<span class="lvl ${e.level}">${e.level === "error" ? "error" : "warning"}</span> ` : ""}${esc(NICE(e.action))}${e.video_id ? ` · <a href="#" onclick="openVideo(${e.video_id});return false">video #${e.video_id}</a>` : ""}
        ${e.detail ? `<div class="muted small detail">${esc(e.detail.slice(0, 400))}</div>` : ""}
        <div class="m-only muted small"><span class="cat ${e.category}">${CAT[e.category] || ""}</span> ${esc(fmt(e.created_at))} · ${esc(e.actor || "")}${e.ip ? " · " + esc(e.ip) : ""}</div></td>
      <td class="muted hide-m">${esc(e.actor || "")}</td><td class="muted mono hide-m">${esc(e.ip || "")}</td></tr>`).join("") ||
      `<tr class="emptyrow"><td colspan="5" class="muted">${audit.q || audit.cat ? "Nothing matches this filter." : "No records yet."}</td></tr>`);
    const more = $("#audit-more");
    more.style.display = audit.items.length < audit.total ? "" : "none";
    more.textContent = `Show more (${(audit.total - audit.items.length).toLocaleString()} left)`;
    $("#audit-count").textContent = audit.total ? `${audit.items.length.toLocaleString()} of ${audit.total.toLocaleString()}` : "";
  }
  const NICE = (s) => { s = String(s || "").replace(/_/g, " "); return s.charAt(0).toUpperCase() + s.slice(1); };
  window.auditCat = (c) => {
    audit.cat = c; $$("#audit-filter button").forEach((x) => x.classList.toggle("active", x.dataset.c === c));
    loadAudit(true).catch((e) => window.YTM.toast(e.message, true));
  };
  function exportCsv() {
    const cell = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
    const lines = [["time", "category", "event", "detail", "by", "ip", "level", "video"].join(",")]
      .concat(audit.items.map((e) => [e.created_at, e.category, e.action, e.detail, e.actor, e.ip, e.level, e.video_id].map(cell).join(",")));
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv" }));
    a.download = `ytm-audit-${new Date().toISOString().slice(0, 10)}.csv`;
    a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }
  if ($("#tab-audit")) {
    loaders.audit = () => loadAudit();
    $$("#audit-filter button").forEach((b) => (b.onclick = () => window.auditCat(b.dataset.c)));
    let t = null;
    $("#audit-search").oninput = (e) => { clearTimeout(t); t = setTimeout(() => { audit.q = e.target.value.trim(); loadAudit(true).catch(() => {}); }, 300); };
    $("#audit-days").onchange = (e) => { audit.days = +e.target.value; loadAudit(true).catch((er) => window.YTM.toast(er.message, true)); };
    $("#audit-more").onclick = () => { audit.limit = Math.min(audit.limit + 100, 2000); loadAudit().catch((e) => window.YTM.toast(e.message, true)); };
    $("#audit-export").onclick = exportCsv;
  }

  // ================================================================ footer
  const yr = $("#footer-year");
  if (yr) { const y = new Date().getFullYear(); yr.textContent = y > 2026 ? `2026–${y}` : "2026"; }
  const fv = $("#footer-version");
  if (fv) new MutationObserver(() => (fv.textContent = $("#app-version").textContent)).observe($("#app-version"), { childList: true, characterData: true, subtree: true });
})();
