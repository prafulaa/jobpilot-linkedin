/* JobPilot dashboard logic */
"use strict";

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

const app = {
  view: "dashboard",
  filter: "all",
  q: "",
  offset: 0,
  limit: 50,
  jobsTotal: 0,
  jobsRequest: 0,
  jobRequest: 0,
  renderedIds: new Set(),
  jobsLoading: false,
  stateRequest: 0,
  logSeq: 0,
  running: false,
  state: null,
  cfgCache: null,
  threshold: 45,
  modalJobId: null,
  searchTimer: null,
};

/* ---------------- utils ---------------- */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g,
    (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

async function api(path, opts = {}) {
  if (opts.body && !(opts.body instanceof FormData)) {
    opts.headers = {"Content-Type": "application/json", ...(opts.headers || {})};
    opts.body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, opts);
  let data = {};
  try { data = await r.json(); } catch { /* non-json */ }
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

function toast(msg, type = "") {
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

function fmtWhen(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const mins = Math.floor((Date.now() - d.getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  if (mins < 1440) return `${Math.floor(mins / 60)}h ago`;
  return d.toLocaleDateString();
}

/* ---------------- navigation ---------------- */
function goto(view, filter) {
  app.view = view;
  $$(".nav-item").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  $$(".view").forEach((v) => v.classList.toggle("hidden", v.id !== `view-${view}`));
  if (view === "jobs") {
    if (filter) { app.filter = filter; $$("#statusChips .chip").forEach((c) => c.classList.toggle("active", c.dataset.status === filter)); }
    loadJobs(true);
  }
  if (view === "answers") { loadAnswers(); }
  if (view === "settings") { loadConfig(); loadSecrets(); loadAutomation(); }
  if (view === "logs") { pollLogs(true); loadRunHistory(); }
}

/* ---------------- state polling ---------------- */
function renderHero(s) {
  const h = new Date().getHours();
  const greet = h < 5 ? "Working late" : h < 12 ? "Good morning" :
                h < 18 ? "Good afternoon" : "Good evening";
  const name = s.user_name || "there";
  $("#heroGreeting").textContent = `${greet}, ${name}`;
  const total = s.stats.applied || 0;
  $("#heroSub").textContent = total
    ? `${total} applications recorded. Review your queue and employer responses below.`
    : "Review matches, applications, and questions that need attention.";
  const el = $("#nextRun");
  if (s.running) {
    el.innerHTML = `<b>Running:</b> ${esc((s.action || "").replace("_", " "))}…`;
  } else if (app.autoRun && app.autoRun.enabled) {
    el.innerHTML = `Auto-run daily at <b>${app.autoRun.run_hour}:00</b>`;
  } else {
    el.textContent = "Auto-run off";
  }
}

let _lastApplied = null;
function watchForSubmissions(s) {
  const n = s.stats.applied || 0;
  if (_lastApplied !== null && n > _lastApplied) {
    const newest = s.recent_applied && s.recent_applied[0];
    toast(`Application submitted: ${newest ? (newest.title || "job").slice(0, 48) : "job"}`, "ok");
  }
  _lastApplied = n;
}

async function pollState() {
  const requestId = ++app.stateRequest;
  let s;
  try { s = await api("/api/state"); }
  catch {
    $("#runLabel").textContent = "Dashboard disconnected";
    $("#runDot").classList.remove("running");
    $("#runDot").classList.add("error");
    $("#btnRunAll").disabled = true;
    $$(".quick-actions button").forEach((button) => { button.disabled = true; });
    return;
  }
  if (requestId !== app.stateRequest) return;   // a newer poll already landed
  app.state = s;
  app.running = s.running;

  // LinkedIn throttle hold: runs finish instantly while a hold in
  // data/search_block.json pauses searches -- keep it visible, not only
  // in the scrolling log.
  const hold = s.search_hold_minutes || 0;
  $("#throttleCard").hidden = hold <= 0;
  if (hold > 0) {
    $("#throttleMsg").textContent =
      `LinkedIn throttle hold: ${hold} min — searches and applies paused`;
  }

  // topbar
  const dot = $("#runDot"), label = $("#runLabel");
  dot.classList.toggle("running", s.running);
  dot.classList.toggle("error", !!s.error && !s.running);
  label.textContent = s.running ? `Running: ${s.action.replace("_", " ")}…`
    : s.error ? "Last run errored" : "Idle";

  // topbar Stop button: visible only while a run is active
  const stopBtn = $("#btnStopRun");
  if (s.running) {
    stopBtn.hidden = false;
    stopBtn.disabled = s.stop_armed;
    $("#btnStopRunLabel").textContent = s.stop_armed ? "Stopping…" : "Stop run";
  } else {
    stopBtn.hidden = true;
  }

  // action buttons: Run all / login / find wait their turn; Score and
  // Apply stay clickable while a search runs (scoring is concurrent,
  // apply queues itself)
  const busy = s.running || s.cli_lock_held;
  $("#modeLive").disabled = s.first_run_dry_run;
  if (s.first_run_dry_run && app.mode !== "dry") setMode("dry", false);
  $("#modeLive").title = s.first_run_dry_run ? "Practice only is enabled in Safety settings" : "";
  $("#btnRunAll").disabled = busy || s.stop_armed;
  $$(".quick-actions .btn").forEach((b) => {
    const a = b.dataset.action;
    b.disabled = busy && a && !["triage", "apply"].includes(a);
  });
  if (s.cli_lock_held && !s.running)
    label.textContent = "CLI run in progress";

  // badges
  $("#badgeQueued").textContent = s.stats.queued || "";
  $("#badgeNeeded").textContent = s.answers_needed.length || "";

  // stop button
  $("#btnStop").classList.toggle("armed", s.stop_armed);
  $("#btnStopLabel").textContent = s.stop_armed ? "STOP armed" : "Arm STOP";
  $("#btnStop").setAttribute("aria-label", s.stop_armed ? "Disarm STOP" : "Arm STOP");

  if (app.view === "dashboard") renderDashboard(s);
  if (app.view === "answers") renderNeededFull(s);
  renderChromeStatus();
  renderHero(s);
  watchForSubmissions(s);
}

function renderDashboard(s) {
  $("#careerReview").hidden = !s.has_career_review;
  // stats
  $("#statToday").textContent = s.today;
  $("#statCap").textContent = `/ ${s.cap}`;
  $("#capBar").style.width = `${Math.min(100, (s.today / Math.max(1, s.cap)) * 100)}%`;
  $("#capNote").textContent = s.first_run_dry_run
    ? "dry mode: nothing submits yet"
    : s.warmup_days < 2 ? `Warm-up day ${s.warmup_days + 1}` : "Daily limit";
  $("#statQueued").textContent = s.stats.queued || 0;
  $("#statNeeded").textContent = s.answers_needed.length;
  $("#statFailed").textContent = (s.stats.failed || 0) + (s.stats.skipped || 0);
  $("#statFailedNote").textContent = `${s.stats.failed || 0} failed · ${s.stats.skipped || 0} skipped`;
  $("#statTotal").textContent = s.stats.total || 0;
  $("#statDiscovered").textContent = `${s.stats.discovered || 0} awaiting scoring`;

  const reviewCount = s.stats.uncertain || 0;
  $("#reviewCard").hidden = reviewCount === 0;
  $("#reviewSummary").textContent = reviewCount === 1
    ? "Check platform history for 1 application before retrying."
    : `Check platform history for ${reviewCount} applications before retrying.`;

  // setup checklist
  const items = [
    [s.has_browser_profile ? "ok" : "todo", "Logged in to LinkedIn", s.has_browser_profile ? "" : "click “Log in to LinkedIn”"],
    [s.auto_login ? "ok" : "todo", "Auto-login configured (optional)", s.auto_login ? s.auto_login_email : "Settings → Auto-login"],
    [s.resume.exists ? "ok" : "todo", "Resume uploaded", s.resume.exists ? s.resume.name : "Settings → upload PDF/DOCX"],
    [s.answers_count >= 6 ? "ok" : "todo", "Answer bank reviewed", `${s.answers_count} answers`],
    [!s.first_run_dry_run ? "ok" : "todo", "Dry run reviewed & live mode enabled", s.first_run_dry_run ? "still in safe dry mode" : "live"],
  ];
  $("#setupList").innerHTML = items.map(([cls, txt, sub]) => `
    <li><span class="tick ${cls}">${cls === "ok" ? "✓" : "!"}</span>
    <span><strong>${esc(txt)}</strong>${sub ? ` <span class="muted small">— ${esc(sub)}</span>` : ""}</span></li>`).join("");
  const done = items.filter((i) => i[0] === "ok").length;
  $("#setupSummary").textContent = `${done} of ${items.length} done`;

  // queue top
  $("#queueTop").innerHTML = s.queue_top.length ? s.queue_top.map((j) => `
    <li>
      <span class="score-chip ${j.score >= 60 ? "hi" : ""}">${(j.score ?? 0).toFixed(0)}</span>
      <div class="job-mini-main" data-job="${esc(j.job_id)}">
        <div class="job-mini-title">${esc(j.title || "?")}</div>
        <div class="job-mini-sub">${esc(j.company || "?")} · ${esc(j.location || "")}</div>
      </div>
    </li>`).join("") : `<li class="muted">Nothing queued yet — run a search.</li>`;

  // recent applications
  $("#recentApplied").innerHTML = s.recent_applied.length ? s.recent_applied.map((j) => `
    <li>
      <span class="status-pill ${j.outcome ? "outcome " + esc(j.outcome) : "applied"}">${j.outcome ? esc(j.outcome) : "applied"}</span>
      <div class="job-mini-main" data-job="${esc(j.job_id)}">
        <div class="job-mini-title">${esc(j.title || "?")}</div>
        <div class="job-mini-sub">${esc(j.company || "?")} · ${fmtWhen(j.applied_at)}</div>
      </div>
    </li>`).join("") : `<li class="muted">No applications yet.</li>`;

  // needed preview
  $("#neededCard").hidden = !s.answers_needed.length;
  $("#neededPreview").innerHTML = s.answers_needed.slice(0, 3).map((n) => `
    <li><div class="needed-q">${esc(n.question)}</div>
    <div class="needed-sub">${n.job_count > 1 ? esc(n.job_count) + " jobs · e.g. " : ""}${esc(n.title)} @ ${esc(n.company)}</div></li>`).join("");

  // career tracks & outcomes feedback
  renderTracks(s);

  // mini log
  $("#miniLog").textContent = s.last_lines.map((l) => l.text).join("\n") || "— no activity yet —";
}

function renderTracks(s) {
  const grid = $("#tracksGrid");
  if (!grid) return;
  const statsByTrack = new Map();
  for (const row of (s.track_analytics || [])) {
    const key = row.track || "General";
    const prev = statsByTrack.get(key) || {applied: 0, viewed: 0, interview: 0, rejected: 0, resumes: new Set()};
    prev.applied += row.applied || 0;
    prev.viewed += row.viewed || 0;
    prev.interview += row.interview || 0;
    prev.rejected += row.rejected || 0;
    if (row.resume) prev.resumes.add(row.resume);
    statsByTrack.set(key, prev);
  }
  const defs = s.tracks_summary || [];
  const totalApplied = Array.from(statsByTrack.values()).reduce((a, b) => a + b.applied, 0);
  const sumEl = $("#tracksSummary");
  if (sumEl) sumEl.textContent = `${defs.length} tracks linked · ${totalApplied} applied`;

  const cards = defs.map((t) => {
    const st = statsByTrack.get(t.name) || {applied: 0, viewed: 0, interview: 0, rejected: 0};
    const pos = st.viewed + st.interview;
    const rate = st.applied ? ((100 * pos) / st.applied).toFixed(0) : null;
    const width = st.applied ? Math.min(100, (100 * pos) / st.applied) : 0;
    return `<div class="track-card">
      <div class="track-head">
        <span class="track-name">${esc(t.name)}</span>
        <span class="track-rate">${rate !== null ? `${rate}% resp` : `${t.keywords_count} titles`}</span>
      </div>
      <div class="track-meta">${esc(t.resume)} · ${st.applied} applied · ${st.viewed} viewed · ${st.interview} intv</div>
      <div class="track-skills">${(t.skills || []).map((k) => `<span class="skill-chip">${esc(k)}</span>`).join("")}</div>
      <div class="track-meter"><div class="track-bar" style="width:${width}%"></div></div>
    </div>`;
  });
  grid.innerHTML = cards.length ? cards.join("") : `<div class="muted small">Configure tracks in profile_base.yaml to link resumes, skills & outcomes.</div>`;
}

/* ---------------- jobs ---------------- */
const SKEL_ROWS = () => Array.from({length: 6}).map(() => `
  <tr class="skel-row">
    <td><div class="skel" style="width:34px"></div></td>
    <td><div class="skel" style="width:72%"></div></td>
    <td><div class="skel" style="width:55%"></div></td>
    <td><div class="skel" style="width:44%"></div></td>
    <td><div class="skel" style="width:32%"></div></td>
    <td><div class="skel" style="width:64px"></div></td>
    <td><div class="skel" style="width:40px"></div></td>
    <td></td>
  </tr>`).join("");

const EMPTY_ROW = (filter) => `
  <tr class="empty-row"><td colspan="8">
    <div class="empty-state">
      <span class="big">&#128188;</span>
      ${filter === "all" && !app.q
        ? "No jobs yet — hit <strong>Run all</strong> or <strong>Find jobs</strong> on the Dashboard."
        : "Nothing matches this filter."}
    </div>
  </td></tr>`;

async function loadJobs(reset, append = false) {
  if (!reset && app.jobsLoading) return;
  const requestId = ++app.jobsRequest;
  app.jobsLoading = true;
  const offset = append ? app.offset + app.limit : 0;
  if (reset) {
    app.offset = 0;
    app.renderedIds = new Set();
    $("#jobsBody").innerHTML = SKEL_ROWS();
  }
  let data;
  try {
    data = await api(`/api/jobs?status=${encodeURIComponent(app.filter)}&q=${encodeURIComponent(app.q)}&limit=${app.limit}&offset=${offset}`);
  } catch (e) {
    if (requestId === app.jobsRequest) toast(e.message, "err");
    return;
  } finally {
    if (requestId === app.jobsRequest) app.jobsLoading = false;
  }
  if (requestId !== app.jobsRequest) return;
  app.offset = offset;
  app.jobsTotal = data.total;
  const fresh = append ? data.jobs.filter((j) => !app.renderedIds.has(j.job_id)) : data.jobs;
  data.jobs.forEach((j) => app.renderedIds.add(j.job_id));
  const rows = fresh.length ? fresh.map((j) => `
    <tr data-job="${esc(j.job_id)}">
      <td><span class="score-chip ${(j.score ?? 0) >= 60 ? "hi" : (j.score ?? 0) < 30 ? "lo" : ""}">${j.score == null ? "—" : j.score.toFixed(0)}</span></td>
      <td class="job-cell-title" title="${esc(j.title)}"><button class="job-title-button" data-open-job="${esc(j.job_id)}">${esc(j.title || "?")}</button>${j.easy_apply ? "" : ' <span class="muted small">(ext.)</span>'}</td>
      <td class="job-cell-sub" title="${esc(j.company)}">${esc(j.company || "?")}</td>
      <td class="job-cell-sub">${esc(j.location || "")}</td>
      <td class="muted small">${esc(j.posted || "")}</td>
      <td><span class="status-pill ${esc(j.status)}">${esc(j.status.replace("_", " "))}</span>${j.outcome ? ` <span class="status-pill outcome ${esc(j.outcome)}">${esc(j.outcome)}</span>` : ""}</td>
      <td class="muted small">${j.applied_at ? fmtWhen(j.applied_at) : ""}</td>
      <td class="row-actions">
        ${["discovered", "skipped", "needs_answers", "failed"].includes(j.status) ? `<button class="btn small-btn" data-act="queue" data-id="${esc(j.job_id)}">Queue</button>` : ""}
        ${["discovered", "queued"].includes(j.status) ? `<button class="btn" data-act="skip" data-id="${esc(j.job_id)}">Skip</button>` : ""}
      </td>
    </tr>`).join("") : EMPTY_ROW(app.filter);
  const body = $("#jobsBody");
  const empty = !data.jobs.length && app.offset === 0;
  if (append && fresh.length) body.insertAdjacentHTML("beforeend", rows);
  if (!append) body.innerHTML = empty ? EMPTY_ROW(app.filter) : rows;
  $("#jobsCount").textContent = `${Math.min(app.offset + app.limit, app.jobsTotal)} of ${app.jobsTotal} jobs`;
  $("#btnMoreJobs").hidden = app.offset + app.limit >= app.jobsTotal;
}

async function openJob(id) {
  const requestId = ++app.jobRequest;
  let j;
  try { j = await api(`/api/jobs/${encodeURIComponent(id)}`); }
  catch (e) { if (requestId === app.jobRequest) toast(e.message, "err"); return; }
  if (requestId !== app.jobRequest) return;  // a newer click already won
  app.modalJobId = j.job_id;
  $("#mTitle").textContent = j.title || "(untitled)";
  $("#mMeta").innerHTML = [
    esc(j.company), esc(j.location), esc(j.posted), esc(j.salary),
    j.applicants ? `${esc(j.applicants)} applicants` : "",
    j.easy_apply ? "Easy Apply" : "external ATS",
  ].filter(Boolean).map((t) => `<span>${t}</span>`).join("");
  $("#mScore").textContent = j.score != null
    ? `Score ${j.score} — ${(j.score_detail || "").replace(/^Resume fit \| [a-f0-9]{16} \| /, "")}` : "Not scored yet";
  const reason = $("#mReason");
  if (j.status === "applied" && j.applied_at) {
    reason.hidden = false;
    reason.className = "m-reason ok";
    reason.textContent = `Applied ${fmtWhen(j.applied_at)} (${j.applied_at.replace("T", " ").slice(0, 16)} UTC)` + (j.outcome ? ` — response: ${j.outcome}` : "");
  } else if (j.error) {
    reason.hidden = false;
    reason.className = "m-reason";
    reason.textContent = `${j.status.replace("_", " ")}: ${j.error}`;
  } else {
    reason.hidden = true;
  }
  $("#mDesc").textContent = j.description || "(no description captured)";
  $("#mOpen").href = j.url || `https://www.linkedin.com/jobs/view/${j.job_id}/`;
  $("#mConfirmApplied").hidden = j.status !== "uncertain";
  $("#mConfirmMissing").hidden = j.status !== "uncertain";
  $("#outcomeField").hidden = j.status !== "applied";
  $("#mOutcome").value = j.outcome || "unknown";
  $("#mQueue").style.display = ["discovered", "skipped", "needs_answers", "failed"].includes(j.status) ? "" : "none";
  $("#mSkip").style.display = ["discovered", "queued"].includes(j.status) ? "" : "none";
  if (!$("#modalRoot").open) $("#modalRoot").showModal();
}

async function reviewSubmission(decision) {
  if (!app.modalJobId) return;
  const prompt = decision === "confirmed_applied"
    ? "Mark this job applied after verifying it in platform history?"
    : "Requeue only after verifying the application was not submitted. Requeue this job?";
  if (!window.confirm(prompt)) return;
  try {
    await api(`/api/jobs/${encodeURIComponent(app.modalJobId)}/submission-review`, {
      method: "POST", body: {decision},
    });
    $("#modalRoot").close();
    if (app.view === "jobs") loadJobs(true);
    pollState();
  } catch (e) {
    toast(e.message, "err");
  }
}

async function setJobStatus(id, status) {
  try {
    await api(`/api/jobs/${encodeURIComponent(id)}/status`, {method: "POST", body: {status}});
    toast(`Job ${status === "queued" ? "queued" : "skipped"}`, "ok");
    pollState();
    if (app.view === "jobs") loadJobs(true);
  } catch (e) { toast(e.message, "err"); }
}

/* ---------------- answers ---------------- */
async function loadAnswers() {
  let data;
  try { data = await api("/api/answers"); }
  catch (e) { toast(e.message, "err"); return; }
  const wrap = $("#answerRows");
  wrap.innerHTML = "";
  data.items.forEach((it) => addAnswerRow(it.question, it.answer, it.shared));
  if (!data.items.length) addAnswerRow("", "");
}

function addAnswerRow(q = "", a = "", shared = false) {
  const row = document.createElement("div");
  row.className = "answer-row";
  row.innerHTML = `
    <input class="aq" placeholder="Question as LinkedIn asks it" value="${esc(q)}">
    <input class="aa" placeholder="Your answer" value="${esc(a)}">
    ${shared ? '<span class="shared-tag" title="From answers_shared.yaml — shared by every site. Edit the answer to override it here; delete the override to fall back.">shared</span>'
             : '<button class="icon-btn" title="Remove">&times;</button>'}`;
  if (!shared) row.querySelector(".icon-btn").onclick = () => row.remove();
  $("#answerRows").appendChild(row);
}

async function saveAnswers() {
  const items = $$("#answerRows .answer-row").map((r) => ({
    question: r.querySelector(".aq").value.trim(),
    answer: r.querySelector(".aa").value.trim(),
  })).filter((it) => it.question && it.answer);
  if (!items.length) { toast("Nothing to save", "err"); return; }
  try {
    const r = await api("/api/answers", {method: "POST", body: {items}});
    toast(`Saved ${r.count} answers`, "ok");
    pollState();
  } catch (e) { toast(e.message, "err"); }
}

function renderNeededFull(s) {
  const list = s.answers_needed;
  $("#neededFull").innerHTML = list.length ? list.map((n) => `
    <li>
      <div class="needed-q">${esc(n.question)}</div>
      <div class="needed-sub">${n.job_count > 1 ? esc(n.job_count) + " jobs · e.g. " : ""}${esc(n.title)} @ ${esc(n.company)}${n.job_id ? ` · job ${esc(n.job_id)}` : ""}</div>
      ${n.options ? `<div class="needed-opts">${esc(n.options)}</div>` : ""}
      <button class="btn" data-addq="${esc(n.question)}">Add to answer bank</button>
    </li>`).join("")
    : `<li class="muted" style="border:0;padding:0">Nothing parked — no unknown questions so far.</li>`;
  $$("#neededFull [data-addq]").forEach((b) =>
    b.onclick = () => { addAnswerRow(b.dataset.addq, ""); b.closest("li").style.opacity = .45; toast("Added below — fill the answer and save"); });
}

/* ---------------- settings ---------------- */
function keywordGroups(value) {
  const groups = Object.create(null);
  let name = "Searches";
  for (const line of value.split("\n").map(term => term.trim()).filter(Boolean)) {
    if (/^\[.+\]$/.test(line)) {
      name = line.slice(1, -1).trim() || "Searches";
    } else {
      (groups[name] ??= []).push(line);
    }
  }
  return groups;
}

async function loadConfig() {
  let data;
  try { data = await api("/api/config"); }
  catch (e) { toast(e.message, "err"); return; }
  const c = data.config;
  app.cfgCache = JSON.parse(JSON.stringify(c));
  app.threshold = c.scoring?.threshold ?? 45;
  const s = c.search || {}, p = c.profile || {}, sc = c.scoring || {},
        sf = c.safety || {}, br = c.browser || {}, ap = c.apply || {};
  $("#cfgRealChrome").checked = br.use_real_chrome !== false;
  $("#cfgWorkers").value = ap.workers || 3;
  $("#cfgLocation").value = (s.locations || []).join(", ") || s.location || "";
  $("#cfgGeoId").value = s.geoId || "";
  $("#cfgDatePosted").value = s.date_posted || "week";
  $("#cfgSort").value = s.sort_by || "recent";
  $("#cfgPages").value = s.max_pages_per_search ?? 2;
  $("#cfgEasyApply").checked = s.easy_apply_only !== false;
  $("#cfgFast").checked = s.fast_mode !== false;
  document.querySelectorAll(".cfgLevel").forEach((cb) => {
    cb.checked = (s.experience_levels || []).map(Number).includes(parseInt(cb.value));
  });
  $("#cfgRemote").checked = !!s.remote_only;
  $("#cfgKeywords").value = Object.entries(s.keyword_groups || {})
    .map(([name, terms]) => ["[" + name + "]", ...terms].join("\n")).join("\n\n");
  $("#cfgCompanyBl").value = (s.company_blacklist || []).join(", ");
  $("#cfgTitleBl").value = (s.title_blacklist || []).join(", ");
  $("#cfgPhone").value = p.phone || "";
  $("#cfgCity").value = p.city || "";
  $("#cfgThreshold").value = sc.threshold ?? 45;
  $("#cfgSkills").value = (sc.skills || []).join(", ");
  $("#cfgCap").value = sf.daily_cap ?? 15;
  $("#cfgDelayMin").value = sf.delay_min_seconds ?? 60;
  $("#cfgDelayMax").value = sf.delay_max_seconds ?? 180;
  $("#cfgFirstDry").checked = sf.first_run_dry_run !== false;
  const r = data.resume;
  $("#resumeStatus").textContent = r.exists
    ? `${r.name} (${(r.size / 1024).toFixed(0)} KB)` : "no file — upload a PDF or DOCX";
}

async function saveConfig() {
  if (!app.cfgCache) return;
  // Re-fetch the live config: the cached snapshot predates any schedule,
  // resume, or credential saves made this session, and posting it
  // wholesale would silently revert them.
  let c;
  try { c = (await api("/api/config")).config; }
  catch (e) { toast(e.message, "err"); return; }
  const turningLive = app.state?.first_run_dry_run && !$("#cfgFirstDry").checked;
  if (turningLive &&
      !confirm("Enable LIVE applying?\n\nMake sure you reviewed the dry-run screenshots (data/dry_run_*.png) and corrected answers.yaml. Live runs submit real applications (warm-up: 5 on day 1).")) {
    $("#cfgFirstDry").checked = true;
    return;
  }
  const locList = $("#cfgLocation").value.split(",").map((x) => x.trim()).filter(Boolean);
  c.search = {
    ...c.search,
    locations: locList,
    location: locList[0] || "United States",
    geoId: $("#cfgGeoId").value.trim(),
    date_posted: $("#cfgDatePosted").value,
    sort_by: $("#cfgSort").value,
    max_pages_per_search: parseInt($("#cfgPages").value) || 2,
    easy_apply_only: $("#cfgEasyApply").checked,
    fast_mode: $("#cfgFast").checked,
    experience_levels: Array.from(document.querySelectorAll(".cfgLevel"))
      .filter((cb) => cb.checked).map((cb) => parseInt(cb.value)),
    remote_only: $("#cfgRemote").checked,
    keyword_groups: keywordGroups($("#cfgKeywords").value),
    company_blacklist: $("#cfgCompanyBl").value.split(",").map((x) => x.trim()).filter(Boolean),
    title_blacklist: $("#cfgTitleBl").value.split(",").map((x) => x.trim()).filter(Boolean),
  };
  c.profile = {...c.profile, phone: $("#cfgPhone").value.trim(), city: $("#cfgCity").value.trim()};
  c.scoring = {
    ...c.scoring,
    threshold: ((n) => Number.isFinite(n) ? n : 45)(parseInt($("#cfgThreshold").value, 10)),
    skills: $("#cfgSkills").value.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean),
  };
  c.safety = {
    ...c.safety,
    daily_cap: parseInt($("#cfgCap").value) || 15,
    delay_min_seconds: parseInt($("#cfgDelayMin").value) || 60,
    delay_max_seconds: parseInt($("#cfgDelayMax").value) || 180,
    first_run_dry_run: $("#cfgFirstDry").checked,
  };
  c.browser = {...(c.browser || {}), use_real_chrome: $("#cfgRealChrome").checked};
  c.apply = {...(c.apply || {}),
             workers: Math.min(5, Math.max(1, parseInt($("#cfgWorkers").value) || 3))};
  try {
    await api("/api/config", {method: "POST", body: {config: c}});
    app.cfgCache = JSON.parse(JSON.stringify(c));
    app.threshold = c.scoring.threshold;
    $("#cfgSavedMsg").textContent = "saved " + new Date().toLocaleTimeString();
    toast("Settings saved", "ok");
    pollState();
  } catch (e) { toast(e.message, "err"); }
}

async function uploadResume(file) {
  const fd = new FormData();
  fd.append("file", file);
  try {
    const r = await api("/api/resume", {method: "POST", body: fd});
    $("#resumeStatus").textContent = `${r.resume.name} (${(r.resume.size / 1024).toFixed(0)} KB)`;
    toast("Resume uploaded", "ok");
  } catch (e) { toast(e.message, "err"); }
}

/* ---------------- logs ---------------- */
async function loadRunHistory() {
  const list = $("#runHistory");
  try {
    const {runs} = await api("/api/runs");
    const items = runs.map((run) => {
      const item = document.createElement("li");
      const error = run.error ? ` · ${run.error}` : "";
      item.textContent = `${fmtWhen(run.started_at)} · ${run.action.replaceAll("_", " ")} · ${run.status} · ${run.attempts} attempts${error}`;
      return item;
    });
    list.replaceChildren(...items);
    if (!items.length) list.textContent = "No recorded runs yet.";
  } catch {
    list.textContent = "Run history is temporarily unavailable.";
  }
}

async function pollLogs(force) {
  let data;
  try { data = await api(`/api/logs?after=${app.logSeq}`); }
  catch { return; }
  if (typeof data.latest_seq === "number" && data.latest_seq < app.logSeq) {
    app.logSeq = 0;
    $("#fullLog").innerHTML = "";
    try { data = await api("/api/logs?after=0"); }
    catch { return; }
  }
  if (!data.lines.length && !force) return;
  const el = $("#fullLog");
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  for (const l of data.lines) {
    if (l.seq <= app.logSeq) continue;   // already rendered (replayed batch)
    app.logSeq = Math.max(app.logSeq, l.seq);
    let cls = "";
    if (/ERROR|failed|stopped/i.test(l.text)) cls = "ln-err";
    else if (/SUBMITTED|finished|Login verified|^== .* ok/i.test(l.text)) cls = "ln-ok";
    const div = document.createElement("div");
    div.className = cls;
    div.textContent = `${l.ts.slice(11, 19)}  ${l.text}`;
    el.appendChild(div);
  }
  while (el.childNodes.length > 1500) el.removeChild(el.firstChild);
  if ($("#autoscroll").checked && (atBottom || force)) el.scrollTop = el.scrollHeight;
}

function renderChromeStatus() {
  const s = app.state;
  if (!s) return;
  const el = $("#chromeStatus");
  if (s.chrome_mode && s.chrome_running) {
    if (el) el.textContent = "Chrome is running right now -- close all Chrome windows before starting a run.";
    if (!s.running) $("#runLabel").textContent = "Close Chrome to run (real-Chrome mode)";
  } else if (el) {
    el.textContent = s.chrome_mode
      ? "Chrome is closed -- runs can start."
      : "Using the bot's own profile (may hit LinkedIn's bot checks).";
  }
}

async function loadAutomation() {
  try {
    const d = await api("/api/automation");
    app.autoRun = d;
    $("#auEnabled").checked = d.enabled;
    $("#auHour").value = d.run_hour;
    $("#auStatus").textContent = d.enabled
      ? `scheduled daily at ${d.run_hour}:00` : "off";
  } catch { /* server old? ignore */ }
}

async function saveAutomation() {
  try {
    const r = await api("/api/automation", {method: "POST", body: {
      enabled: $("#auEnabled").checked,
      run_hour: ((n) => Number.isFinite(n) ? n : 9)(parseInt($("#auHour").value, 10)),
    }});
    $("#auStatus").textContent = r.enabled
      ? `scheduled daily at ${r.run_hour}:00` : "off";
    toast(r.enabled ? `Daily auto-run enabled at ${r.run_hour}:00` : "Daily auto-run disabled", "ok");
  } catch (e) { toast(e.message, "err"); }
}

/* ---------------- secrets (auto-login) ---------------- */
async function loadSecrets() {
  let d;
  try { d = await api("/api/secrets"); }
  catch { return; }
  $("#secretsStatus").textContent = d.configured
    ? `saved: ${d.email}` : "not configured";
}

async function saveSecrets() {
  const email = $("#secEmail").value.trim();
  const password = $("#secPassword").value;
  if (!email || !password) { toast("Enter both email and password", "err"); return; }
  try {
    const r = await api("/api/secrets", {method: "POST", body: {email, password}});
    $("#secretsStatus").textContent = `saved: ${r.email}`;
    $("#secPassword").value = "";
    toast("Auto-login credentials saved", "ok");
    pollState();
  } catch (e) { toast(e.message, "err"); }
}

async function clearSecrets() {
  if (!app.state?.auto_login) { toast("Nothing saved"); return; }
  if (!confirm("Remove saved LinkedIn credentials? Auto-login will be disabled.")) return;
  try {
    await api("/api/secrets", {method: "POST", body: {clear: true}});
    $("#secretsStatus").textContent = "not configured";
    $("#secEmail").value = "";
    $("#secPassword").value = "";
    toast("Credentials removed", "ok");
    pollState();
  } catch (e) { toast(e.message, "err"); }
}

async function stopRun() {
  try {
    const r = await api("/api/run/stop", {method: "POST", body: {}});
    $("#btnStopRun").disabled = true;
    $("#btnStopRunLabel").textContent = "Stopping…";
    toast(r.ok ? "Stopping the current run…" : (r.message || "Nothing running"),
          r.ok ? "ok" : "err");
    pollState();
  } catch (e) { toast(e.message, "err"); }
}

function setMode(m, announce) {
  app.mode = m;
  localStorage.setItem("jp_run_mode", m);
  $("#modeDry").classList.toggle("active", m === "dry");
  $("#modeLive").classList.toggle("active", m === "live");
  $("#modeDry").setAttribute("aria-pressed", String(m === "dry"));
  $("#modeLive").setAttribute("aria-pressed", String(m === "live"));
  $("#modeHint").textContent = m === "dry"
    ? "fills forms, sends nothing" : "submits real applications";
  $("#btnRunAllLabel").textContent = m === "dry"
    ? "Run all (practice)" : "Run all — for real";
  if (announce) toast(m === "dry"
    ? "Practice mode: forms get filled, nothing is submitted"
    : "For real: applications will be submitted to employers", "ok");
}

/* ---------------- actions ---------------- */
async function runAction(action, extra = {}) {
  const dry = app.mode === "dry";
  const body = {action, dry_run: dry, ...extra};
  if ((action === "apply" || action === "run_all") && !dry && app.state?.first_run_dry_run) {
    toast("Settings still has Practice-only locked on — nothing will submit. Turn it off in Settings → Safety.");
  }
  try {
    const r = await api("/api/run", {method: "POST", body});
    toast(r.ok ? `Started: ${action.replace("_", " ")}` : r.message, r.ok ? "ok" : "err");
    pollState(); pollLogs(true);
  } catch (e) { toast(e.message, "err"); }
}

async function toggleStop() {
  const armed = !app.state?.stop_armed;
  if (!armed && !confirm("Disarm STOP? The bot will be allowed to apply again.")) return;
  try {
    await api("/api/stop", {method: "POST", body: {armed}});
    toast(armed ? "STOP armed — bot halts before next application" : "STOP disarmed", "ok");
    pollState();
  } catch (e) { toast(e.message, "err"); }
}

/* ---------------- wire up ---------------- */
function bind() {
  $$(".nav-item").forEach((b) => b.onclick = () => goto(b.dataset.view));
  document.addEventListener("click", (e) => {
    const g = e.target.closest("[data-goto]");
    if (g) goto(g.dataset.goto, g.dataset.filter);
    const title = e.target.closest("[data-open-job]");
    if (title) {
      openJob(title.dataset.openJob);
      return;
    }
    const row = e.target.closest("tr[data-job]");
    if (row && !e.target.closest("button")) openJob(row.dataset.job);
    const mini = e.target.closest(".job-mini-main");
    if (mini) { goto("jobs"); openJob(mini.dataset.job); }
    const act = e.target.closest("[data-act]");
    if (act) {
      e.stopPropagation();
      setJobStatus(act.dataset.id, act.dataset.act === "queue" ? "queued" : "skipped");
    }
    const qa = e.target.closest(".quick-actions .btn");
    if (qa) runAction(qa.dataset.action);
  });

  $("#btnRunAll").onclick = () => runAction("run_all");
  $("#btnStopRun").onclick = stopRun;
  $("#btnStop").onclick = toggleStop;
  $("#btnExport").onclick = () => toast("Preparing CSV…");

  $$("#statusChips .chip").forEach((c) => c.onclick = () => {
    $$("#statusChips .chip").forEach((x) => x.classList.remove("active"));
    c.classList.add("active");
    app.filter = c.dataset.status;
    loadJobs(true);
  });
  $("#jobSearch").oninput = (e) => {
    clearTimeout(app.searchTimer);
    app.searchTimer = setTimeout(() => { app.q = e.target.value.trim(); loadJobs(true); }, 300);
  };
  $("#btnMoreJobs").onclick = () => loadJobs(false, true);

  $("#mClose").onclick = $("#mClose2").onclick = () => $("#modalRoot").close();
  $("#modalRoot").onclick = (e) => { if (e.target === $("#modalRoot")) $("#modalRoot").close(); };
  $("#mConfirmApplied").onclick = () => reviewSubmission("confirmed_applied");
  $("#mConfirmMissing").onclick = () => reviewSubmission("confirmed_not_applied");
  $("#saveOutcome").onclick = async () => {
    const id = app.modalJobId;
    try {
      await api(`/api/jobs/${encodeURIComponent(id)}/outcome`, {method: "POST", body: {outcome: $("#mOutcome").value}});
      toast("Response saved");
      $("#modalRoot").close();
      pollState();
      loadJobs(true);
    } catch (e) { toast(e.message, "err"); }
  };
  $("#mQueue").onclick = () => { if (app.modalJobId) setJobStatus(app.modalJobId, "queued"); $("#modalRoot").close(); };
  $("#mSkip").onclick = () => { if (app.modalJobId) setJobStatus(app.modalJobId, "skipped"); $("#modalRoot").close(); };

  $("#btnAddAnswer").onclick = () => addAnswerRow();
  $("#btnSaveAnswers").onclick = saveAnswers;
  $("#btnRetryParked").onclick = async () => {
    try { const r = await api("/api/retry_parked", {method: "POST", body: {}});
      toast(`${r.count} jobs requeued — run “Score jobs” then apply`, "ok"); pollState(); }
    catch (e) { toast(e.message, "err"); }
  };
  $("#btnClearNeeded").onclick = async () => {
    try { await api("/api/answers_needed/clear", {method: "POST", body: {}}); pollState(); }
    catch (e) { toast(e.message, "err"); }
  };

  $("#btnSaveConfig").onclick = saveConfig;
  $("#resumeFile").onchange = (e) => { if (e.target.files[0]) uploadResume(e.target.files[0]); };
  $("#btnSaveSecrets").onclick = saveSecrets;
  $("#btnClearSecrets").onclick = clearSecrets;
  $("#btnSaveAutomation").onclick = saveAutomation;

  $("#btnClearLog").onclick = async () => {
    try { await api("/api/logs/clear", {method: "POST", body: {}}); $("#fullLog").innerHTML = ""; app.logSeq = 0; }
    catch (e) { toast(e.message, "err"); }
  };
}

/* ---------------- boot ---------------- */
bind();
// mode: remember the user's choice; default from live config
const storedMode = localStorage.getItem("jp_run_mode");
setMode(storedMode || "dry", false);
$("#modeDry").onclick = () => setMode("dry", true);
$("#modeLive").onclick = () => setMode("live", true);
let _modeSynced = false;
pollState().then(() => {
  if (!storedMode && app.state && !_modeSynced) {
    _modeSynced = true;
    setMode(app.state.first_run_dry_run ? "dry" : "live", false);
  }
}).catch(() => {});
setInterval(pollState, 2500);
setInterval(() => { if (app.view === "jobs" && app.offset === 0 && !$("#modalRoot").open && !document.activeElement.closest(".table-card")) loadJobs(false); }, 7000);
setInterval(() => { if (app.view === "logs" || app.running) pollLogs(false); }, 2000);
goto("dashboard");
