(function () {
  "use strict";

  const state = {
    overview: null,
    runs: [],
    tickets: [],
    ledger: [],
    filter: "all",
    search: "",
    ledgerFilter: "all",
    selectedRunId: null,
    selectedTicketId: null,
    busy: false,
  };

  function el(id) {
    return document.getElementById(id);
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  let toastTimer = null;
  function showToast(msg, tone) {
    const node = el("toast");
    const cls = tone ? `toast toast-${tone}` : "toast";
    node.className = cls;
    node.textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.add("hidden"), 4800);
  }

  function getApiToken() {
    try {
      return sessionStorage.getItem("self_heal_api_token") || "";
    } catch (_) {
      return "";
    }
  }

  function setApiToken(tok) {
    try {
      if (tok) sessionStorage.setItem("self_heal_api_token", tok);
      else sessionStorage.removeItem("self_heal_api_token");
    } catch (_) {}
  }

  function confirmDialog(title, message, confirmLabel) {
    const dlg = el("confirmModal");
    if (!dlg || typeof dlg.showModal !== "function") {
      return Promise.resolve(true);
    }
    el("confirmTitle").textContent = title;
    el("confirmMessage").textContent = message;
    el("btnConfirmOk").textContent = confirmLabel || "Confirm";
    return new Promise((resolve) => {
      const cleanup = (result) => {
        el("btnConfirmOk").removeEventListener("click", onOk);
        el("btnConfirmCancel").removeEventListener("click", onCancel);
        dlg.removeEventListener("cancel", onCancel);
        if (dlg.open) dlg.close();
        resolve(result);
      };
      const onOk = () => cleanup(true);
      const onCancel = () => cleanup(false);
      el("btnConfirmOk").addEventListener("click", onOk);
      el("btnConfirmCancel").addEventListener("click", onCancel);
      dlg.addEventListener("cancel", onCancel);
      dlg.showModal();
    });
  }

  function openTokenModal() {
    const dlg = el("tokenModal");
    if (!dlg || typeof dlg.showModal !== "function") return;
    el("tokenInput").value = getApiToken();
    dlg.showModal();
  }

  async function api(path, options) {
    const opts = options || {};
    const headers = {
      "X-Harness-Client": "studio-web",
      ...(opts.headers || {}),
    };
    const tok = getApiToken();
    if (tok) {
      headers["X-Harness-Token"] = tok;
    }
    if (opts.method && opts.method.toUpperCase() === "POST") {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, { ...opts, headers });
    let data = {};
    try {
      data = await resp.json();
    } catch (_) {
      data = { error: `HTTP ${resp.status}` };
    }
    if (!resp.ok) {
      if (resp.status === 403 && data.error === "invalid_or_missing_token") {
        openTokenModal();
      }
      throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function copyText(text, label) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        showToast(`Copied ${label}`, "pass");
        return;
      }
    } catch (_) {}
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      showToast(`Copied ${label}`, "pass");
    } catch (_) {
      showToast(`Copy manually: ${text}`, "warn");
    } finally {
      document.body.removeChild(ta);
    }
  }

  function downloadJson(filename, obj) {
    const blob = new Blob([JSON.stringify(obj, null, 2) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function initTheme() {
    const saved = document.documentElement.getAttribute("data-theme") || "dark";
    const btn = el("btnTheme");
    btn.textContent = saved === "dark" ? "Light Theme" : "Dark Theme";
    btn.addEventListener("click", (ev) => {
      const curr = document.documentElement.getAttribute("data-theme") || "dark";
      const next = curr === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("self_heal_theme", next); } catch (_) {}
      btn.textContent = next === "dark" ? "Light Theme" : "Dark Theme";
      if (ev.detail > 0) btn.blur();
    });
  }

  function setBusyState(active, text) {
    state.busy = Boolean(active);
    const banner = el("busyBanner");
    if (banner) {
      banner.classList.toggle("hidden", !state.busy);
      if (text) el("busyBannerText").textContent = text;
    }
    ["btnVerify", "btnRunHeal", "btnInjectFixable", "btnInjectStubborn", "btnResetDemo"].forEach((id) => {
      const b = el(id);
      if (b) b.disabled = state.busy;
    });
  }

  function syncModeControls(demoMode, requiresToken) {
    el("btnRunHeal").classList.toggle("hidden", demoMode);
    el("btnInjectFixable").classList.toggle("hidden", !demoMode);
    el("btnInjectStubborn").classList.toggle("hidden", !demoMode);
    el("btnResetDemo").classList.toggle("hidden", !demoMode);
    el("btnAuthToken").classList.toggle("hidden", !requiresToken);

    const empty = el("inspectorEmptyState");
    if (empty) {
      empty.innerHTML = demoMode
        ? "Select a ticket above — or click <strong>Inject Bug &amp; Auto-Heal</strong> to watch a live isolated worktree patch and diff appear here."
        : "Select a ticket above — or click <strong>Run Heal Cycle</strong> to verify and patch failures in an isolated worktree.";
    }
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;
    syncModeControls(Boolean(ov.demo_mode), Boolean(ov.requires_token));
    if (ov.busy && !state.busy) {
      setBusyState(true, "An execution cycle is currently running on the server...");
    }

    el("projectMeta").textContent = `${ov.project_name} · adapter:${ov.adapter}${ov.demo_mode ? " · sandbox" : ""}`;
    el("kpiTotalRuns").textContent = ov.kpi.total_runs;
    el("kpiRunsSplit").textContent = `${ov.kpi.passed_runs} pass / ${ov.kpi.failed_runs} fail`;
    el("kpiPassRate").textContent = `${ov.kpi.pass_rate}%`;
    el("kpiActive").textContent = ov.kpi.active_tickets;
    el("kpiPendingReview").textContent = ov.kpi.pending_review;
    el("kpiBreakerTrips").textContent = ov.kpi.breaker_trips;
    el("kpiNeedsDecision").textContent = `${ov.kpi.needs_decision} decision · ${ov.kpi.circuit_broken} broken`;

    const br = ov.breaker;
    const cfg = ov.breaker_config;
    const badge = el("breakerStatusBadge");
    const brokenCnt = Number(ov.kpi.circuit_broken || 0);
    if (br.is_open) {
      badge.textContent = `GLOBAL OPEN (${br.trip_layer})`;
      badge.className = "badge badge-fail";
    } else if (brokenCnt > 0) {
      badge.textContent = `TRIPPED (${brokenCnt} FP)`;
      badge.className = "badge badge-warn";
    } else {
      badge.textContent = "CLOSED";
      badge.className = "badge badge-pass";
    }

    const used = br.total_dispatches_in_window;
    const max = br.max_total_dispatches || 1;
    const pct = Math.min(100, Math.round((used / max) * 100));
    el("budgetText").textContent = `${used} / ${max}`;
    const bar = el("budgetBar");
    bar.style.width = `${pct}%`;
    bar.className = `meter-fill ${pct >= 80 ? "danger" : ""}`;

    el("cfgMaxAttempts").textContent = cfg.max_attempts_per_fingerprint;
    el("cfgCooldown").textContent = `${cfg.cooldown_seconds}s`;
    el("cfgRecurrence").textContent = cfg.escalate_on_post_fix_recurrence ? "enabled" : "disabled";
    el("cfgGuardrail").textContent = `${ov.guardrails.max_files} files / ${ov.guardrails.max_changed_lines} lines`;

    const adaptersBox = el("adapterPills");
    const rawAdapters = ov.adapters;
    const adapters = Array.isArray(rawAdapters)
      ? rawAdapters
      : (rawAdapters && typeof rawAdapters === "object" ? Object.values(rawAdapters) : []);
    adaptersBox.innerHTML = adapters.map((ad) => {
      const name = ad && ad.name ? ad.name : String(ad || "");
      const isCur = name === ov.adapter || (ov.adapter === "rule_based_demo" && name === "demo");
      const avail = Boolean(ad && ad.available);
      return `<span class="adapter-pill ${isCur ? "is-active" : ""}" title="${esc((ad && ad.detail) || `${name} (${avail ? "available" : "unavailable"})`)}">
        <span class="dot ${avail ? "dot-pass" : "dot-empty"}"></span>${esc(name)}${isCur ? " ★" : ""}
      </span>`;
    }).join("") || `<span class="muted">No adapters registered</span>`;
  }

  function renderTimeline() {
    const container = el("timelineBars");
    const ordered = state.runs.slice(0, 30).reverse();
    const padCount = Math.max(0, 30 - ordered.length);
    const html = [];

    for (let i = 0; i < padCount; i += 1) {
      html.push(`<div class="run-bar" role="listitem" aria-hidden="true" title="No run recorded"></div>`);
    }
    for (const run of ordered) {
      const pass = run.status === "passed";
      const cls = `run-bar ${pass ? "is-pass" : "is-fail"} ${state.selectedRunId === run.run_id ? "selected" : ""}`;
      const h = pass ? Math.min(44, Math.max(26, 24 + Number(run.total_checks || 1) * 4)) : 48;
      const tip = `${run.run_id} | ${run.status.toUpperCase()} | ${run.passed_checks}/${run.total_checks} checks | ${run.duration_ms}ms`;
      html.push(
        `<button type="button" role="listitem" class="${cls}" style="height:${h}px" data-run-id="${esc(run.run_id)}" title="${esc(tip)}" aria-label="${esc(tip)}"></button>`
      );
    }
    container.innerHTML = html.join("");
    container.querySelectorAll("[data-run-id]").forEach((btn) => {
      btn.addEventListener("click", () => selectRun(btn.getAttribute("data-run-id")));
    });
    // Auto-scroll timeline to newest (rightmost) bars on narrow viewports
    const scroller = el("timelineScroll");
    if (scroller) scroller.scrollLeft = scroller.scrollWidth;
  }

  async function selectRun(runId) {
    state.selectedRunId = runId;
    renderTimeline();
    const drawer = el("evidenceDrawer");
    drawer.classList.remove("hidden");
    drawer.innerHTML = `<div class="muted">Loading Evidence Bundle ${esc(runId)}...</div>`;
    try {
      const bundle = await api(`/api/runs/${encodeURIComponent(runId)}`);
      const checksHtml = (bundle.checks || []).map((c) => {
        const logText = [c.stdout, c.stderr].filter(Boolean).join("\n---\n").trim();
        return `
          <div class="check-row">
            <div class="check-row-head">
              <div><strong>${esc(c.name)}</strong> <span class="mono muted">${esc(c.check_id)} · ${esc(c.kind)}</span></div>
              <span class="badge badge-${esc(c.status)}">${esc(c.status)} · ${esc(c.duration_ms)}ms</span>
            </div>
            <div class="muted mt-xs">${esc(c.summary)}</div>
            ${logText ? `<pre class="log-box">${esc(logText)}</pre>` : ""}
          </div>
        `;
      }).join("");
      drawer.innerHTML = `
        <div class="evidence-meta">
          <span><strong>Run:</strong> <code class="mono">${esc(bundle.run_id)}</code></span>
          <span><strong>Status:</strong> <span class="badge badge-${bundle.status === "passed" ? "pass" : "fail"}">${esc(bundle.status)}</span></span>
          <span><strong>Git:</strong> <code class="mono">${esc(bundle.git_branch || "-")}@${esc(bundle.git_sha || "-")}</code></span>
          <span><strong>Digest:</strong> <code class="mono">${esc((bundle.content_digest || "").slice(0, 12))}</code></span>
          <div class="evidence-actions">
            <button type="button" class="btn btn-subtle btn-sm" id="btnExportOtel">Export OTel GenAI Trace</button>
            <button type="button" class="btn btn-subtle btn-sm" id="btnCloseEvidence">Close</button>
          </div>
        </div>
        ${checksHtml}
      `;
      el("btnExportOtel").addEventListener("click", async () => {
        try {
          const otel = await api(`/api/runs/${encodeURIComponent(runId)}/otel`);
          downloadJson(`${runId}.otel-genai.json`, otel);
          showToast(`Exported OTel GenAI trace (${(otel.spans || []).length} spans)`, "pass");
        } catch (err) {
          showToast(`OTel export failed: ${err.message}`, "fail");
        }
      });
      el("btnCloseEvidence").addEventListener("click", () => {
        state.selectedRunId = null;
        drawer.classList.add("hidden");
        renderTimeline();
      });
    } catch (err) {
      drawer.innerHTML = `<div class="muted">Failed to load run: ${esc(err.message)}</div>`;
    }
  }

  function parseUnifiedDiffByFile(diffText) {
    const files = [];
    let current = null;
    const rawLines = diffText.split("\n");

    for (const line of rawLines) {
      if (line.startsWith("diff --git ")) {
        const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
        current = {
          path: m ? m[2] : line.replace("diff --git ", ""),
          added: 0,
          removed: 0,
          rows: [],
          oldLn: 0,
          newLn: 0,
        };
        files.push(current);
        continue;
      }
      if (!current) {
        current = { path: "patch.diff", added: 0, removed: 0, rows: [], oldLn: 0, newLn: 0 };
        files.push(current);
      }
      if (line.startsWith("index ") || line.startsWith("new file mode") || line.startsWith("deleted file mode") || line.startsWith("--- ") || line.startsWith("+++ ")) {
        current.rows.push({ kind: "meta", oldLn: "", newLn: "", text: line });
        continue;
      }
      if (line.startsWith("@@")) {
        const hm = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
        if (hm) {
          current.oldLn = parseInt(hm[1], 10);
          current.newLn = parseInt(hm[2], 10);
        }
        current.rows.push({ kind: "hunk", oldLn: "...", newLn: "...", text: line });
        continue;
      }
      if (line.startsWith("+")) {
        current.added += 1;
        current.rows.push({ kind: "add", oldLn: "", newLn: String(current.newLn || ""), text: line });
        if (current.newLn) current.newLn += 1;
        continue;
      }
      if (line.startsWith("-")) {
        current.removed += 1;
        current.rows.push({ kind: "del", oldLn: String(current.oldLn || ""), newLn: "", text: line });
        if (current.oldLn) current.oldLn += 1;
        continue;
      }
      if (line === "" && current.rows.length === 0) continue;
      current.rows.push({
        kind: "ctx",
        oldLn: current.oldLn ? String(current.oldLn) : "",
        newLn: current.newLn ? String(current.newLn) : "",
        text: line,
      });
      if (current.oldLn) current.oldLn += 1;
      if (current.newLn) current.newLn += 1;
    }
    return files;
  }

  function renderDiff(diffStats, branchName) {
    const diffText = diffStats ? diffStats.unified_diff : "";
    if (!diffText || !diffText.trim()) {
      return `<div class="muted mt-sm">No code diff recorded for this ticket.</div>`;
    }
    const truncated = Boolean((diffStats && diffStats.diff_truncated) || diffText.length >= 16000);
    const truncBanner = truncated
      ? `<div class="diff-truncation-banner" role="alert">Diff preview truncated at 16 KB. Inspect full patch locally via <code>git diff ${esc(branchName || "autofix/*")}</code>.</div>`
      : "";

    const fileBlocks = parseUnifiedDiffByFile(diffText).map((f) => {
      const rowsHtml = f.rows.map((r) => {
        const rowCls = r.kind === "ctx" ? "diff-row" : `diff-row diff-${r.kind}`;
        return (
          `<div class="${rowCls}">` +
          `<span class="diff-ln">${esc(r.oldLn)}</span>` +
          `<span class="diff-ln">${esc(r.newLn)}</span>` +
          `<span class="diff-code">${esc(r.text)}</span>` +
          `</div>`
        );
      }).join("");
      return `
        <details class="diff-file-card" open>
          <summary class="diff-file-header">
            <span>${esc(f.path)}</span>
            <span class="diff-file-stats">
              <span class="diff-stat-add">+${f.added}</span>
              <span class="diff-stat-del">-${f.removed}</span>
            </span>
          </summary>
          <div class="diff-viewer">
            <div class="diff-table">${rowsHtml}</div>
          </div>
        </details>
      `;
    }).join("");

    return truncBanner + fileBlocks;
  }

  function renderFsmTrack(tk) {
    const steps = ["queued", "running", "verifying", "pending_review", "resolved"];
    const currentIdx = steps.indexOf(tk.status);
    const isHalted = tk.status === "circuit_broken" || tk.status === "needs_decision";

    const completedSet = new Set();
    if (currentIdx >= 0) {
      for (let i = 0; i < currentIdx; i += 1) completedSet.add(steps[i]);
      if (tk.status === "resolved") completedSet.add("resolved");
    } else if (isHalted) {
      completedSet.add("queued");
      if (tk.attempts > 0) completedSet.add("running");
      if (tk.reverify_passed !== null && tk.reverify_passed !== undefined) completedSet.add("verifying");
      for (const ev of (tk.events || [])) {
        if (steps.includes(ev.from_status)) completedSet.add(ev.from_status);
        if (steps.includes(ev.to_status)) completedSet.add(ev.to_status);
      }
    }

    const parts = steps.map((st) => {
      let cls = "fsm-step";
      if (completedSet.has(st)) cls += " is-done";
      if (tk.status === st) cls += " is-current";
      return `<span class="${cls}">${st}</span>`;
    });
    if (isHalted) parts.push(`<span class="fsm-step is-broken">${esc(tk.status)}</span>`);
    return `<div class="fsm-track" aria-label="Ticket state machine">${parts.join('<span class="fsm-arrow" aria-hidden="true">→</span>')}</div>`;
  }

  function updateFilterCounts() {
    const counts = { all: state.tickets.length, pending_review: 0, circuit_broken: 0, needs_decision: 0, resolved: 0 };
    for (const t of state.tickets) {
      if (counts[t.status] !== undefined) counts[t.status] += 1;
    }
    const labels = { all: "All", pending_review: "Pending", circuit_broken: "Broken", needs_decision: "Decision", resolved: "Resolved" };
    el("ticketFilters").querySelectorAll(".tab").forEach((tab) => {
      const f = tab.getAttribute("data-filter") || "all";
      tab.innerHTML = `${labels[f] || f} <span class="tab-count">${counts[f] ?? 0}</span>`;
    });
  }

  function renderTickets() {
    updateFilterCounts();
    const list = el("ticketList");
    const q = state.search.trim().toLowerCase();
    const filtered = state.tickets.filter((t) => {
      if (state.filter !== "all" && t.status !== state.filter) return false;
      if (!q) return true;
      const hay = `${t.ticket_id} ${t.title} ${t.fingerprint} ${t.category} ${t.branch_name || ""}`.toLowerCase();
      return hay.includes(q);
    });

    if (!filtered.length) {
      list.innerHTML = `<div class="empty-state">No tickets match current filter${q ? ` &ldquo;${esc(q)}&rdquo;` : ""}.</div>`;
      return;
    }

    list.innerHTML = filtered.map((t) => `
      <button type="button" class="ticket-item ${state.selectedTicketId === t.ticket_id ? "selected" : ""}" data-ticket-id="${esc(t.ticket_id)}">
        <div class="ticket-top">
          <div class="ticket-title">${esc(t.title)}</div>
          <span class="badge badge-${esc(t.status)}">${esc(t.status)}</span>
        </div>
        <div class="ticket-meta">
          <span>${esc(t.ticket_id)}</span>
          <span>fp:${esc(t.fingerprint)}</span>
          <span>cat:${esc(t.category)}</span>
          <span>branch:${esc(t.branch_name || "-")}</span>
          <span>attempts:${esc(t.attempts)}</span>
        </div>
      </button>
    `).join("");

    list.querySelectorAll("[data-ticket-id]").forEach((row) => {
      row.addEventListener("click", () => selectTicket(row.getAttribute("data-ticket-id")));
    });
  }

  async function selectTicket(ticketId) {
    state.selectedTicketId = ticketId;
    renderTickets();
    const box = el("ticketInspector");
    box.innerHTML = `<div class="empty-state">Loading ticket ${esc(ticketId)}...</div>`;
    try {
      const tk = await api(`/api/tickets/${encodeURIComponent(ticketId)}`);
      const ds = tk.diff_stats;
      const violations = (ds && Array.isArray(ds.violations)) ? ds.violations : [];
      const diffStatsLine = ds
        ? `${ds.file_count} file(s) · +${ds.lines_added}/-${ds.lines_removed} · asserts +${ds.asserts_added || 0}/-${ds.asserts_removed || 0} · guardrails ${ds.guardrail_passed ? "PASS" : "BLOCKED"}`
        : "No diff captured";

      const canApprove = tk.status === "pending_review";
      const canReject = tk.status === "pending_review";
      const canEscalate = tk.status !== "resolved" && tk.status !== "needs_decision";
      const canReset = tk.status === "circuit_broken" || tk.status === "needs_decision" || (tk.breaker && tk.breaker.is_open);
      const checkoutCmd = tk.branch_name ? `git checkout ${tk.branch_name}` : "";
      const rawDiff = (ds && ds.unified_diff) ? ds.unified_diff : "";

      const evRows = (tk.events || []).slice().reverse().map((ev) =>
        `<li>[${esc(ev.timestamp)}] <strong>${esc(ev.event_type)}</strong>: ${esc(ev.summary || `${ev.from_status} -> ${ev.to_status}`)}</li>`
      ).join("");

      const runLinks = (tk.evidence_run_ids || []).slice(-4).map((rid) =>
        `<button type="button" class="btn btn-subtle btn-sm" data-inspect-run="${esc(rid)}">${esc(rid)}</button>`
      ).join("");

      box.innerHTML = `
        <div class="ticket-top">
          <div>
            <strong>${esc(tk.title)}</strong>
            <div class="mono muted">${esc(tk.ticket_id)} · fp:${esc(tk.fingerprint)} · branch:${esc(tk.branch_name || "-")}${tk.fix_commit ? " @" + esc(tk.fix_commit) : ""}</div>
          </div>
          <span class="badge badge-${esc(tk.status)}">${esc(tk.status)}</span>
        </div>
        ${renderFsmTrack(tk)}
        <div class="inspector-meta-grid">
          ${tk.triage_reason ? `<div><strong>Triage:</strong> <span class="muted">${esc(tk.triage_reason)}</span></div>` : ""}
          ${tk.fix_summary ? `<div><strong>Fix Summary:</strong> <span class="muted">${esc(tk.fix_summary)}</span></div>` : ""}
          ${tk.reverify_summary ? `<div><strong>Re-verify:</strong> <span class="muted">${esc(tk.reverify_summary)}</span></div>` : ""}
          ${tk.last_error ? `<div><strong>Last Error:</strong> <span class="muted" style="color:var(--fail)">${esc(tk.last_error)}</span></div>` : ""}
          ${tk.reviewer_note ? `<div><strong>Reviewer Note:</strong> <span class="muted">${esc(tk.reviewer_note)}</span></div>` : ""}
          ${tk.breaker ? `<div><strong>Fingerprint Breaker:</strong> <span class="mono muted">${esc(tk.breaker.is_open ? `OPEN (${tk.breaker.trip_layer})` : "CLOSED")} · attempts ${esc(tk.breaker.attempts_for_fingerprint)}/${esc(tk.breaker.max_attempts_per_fingerprint)}</span></div>` : ""}
          ${runLinks ? `<div class="action-bar"><span class="muted"><strong>Evidence Runs:</strong></span>${runLinks}</div>` : ""}
          ${violations.length ? `<ul class="violation-list">${violations.map((v) => `<li>Guardrail violation: ${esc(v)}</li>`).join("")}</ul>` : ""}
        </div>
        ${tk.decision_summary ? `<div class="decision-box">${esc(tk.decision_summary)}</div>` : ""}
        ${evRows ? `<details class="ticket-events-details"><summary>FSM Transition History (${(tk.events || []).length} events)</summary><ul class="ticket-events-list">${evRows}</ul></details>` : ""}
        <div class="diff-toolbar">
          <div class="muted"><strong>Isolated Worktree Diff:</strong> ${esc(diffStatsLine)}</div>
          <div class="diff-toolbar-btns">
            ${rawDiff ? `<button type="button" class="btn btn-subtle btn-sm" id="btnCopyPatch">Copy Patch</button>` : ""}
            ${checkoutCmd ? `<button type="button" class="btn btn-subtle btn-sm" id="btnCopyCheckout">Copy <code>git checkout</code></button>` : ""}
          </div>
        </div>
        ${renderDiff(ds, tk.branch_name)}
        <div class="review-controls">
          ${(canApprove || canReject || canEscalate || canReset)
            ? `<input type="text" class="review-note-input" id="reviewNoteInput" placeholder="Optional review note, rejection reason, or reset rationale..." aria-label="Review note" />`
            : ""}
          <div class="action-bar">
            ${canApprove ? `<button type="button" class="btn btn-pass btn-sm" id="btnApproveTicket">Approve &amp; Resolve</button>` : ""}
            ${canReject ? `<button type="button" class="btn btn-danger btn-sm" id="btnRejectTicket">Reject Patch</button>` : ""}
            ${canEscalate ? `<button type="button" class="btn btn-danger-outline btn-sm" id="btnEscalateTicket">Escalate to Decision</button>` : ""}
            ${canReset ? `<button type="button" class="btn btn-subtle btn-sm" id="btnResetTicketBreaker">Reset Breaker for Fingerprint</button>` : ""}
          </div>
        </div>
      `;

      box.querySelectorAll("[data-inspect-run]").forEach((btn) => {
        btn.addEventListener("click", () => selectRun(btn.getAttribute("data-inspect-run")));
      });

      const getNote = () => {
        const input = el("reviewNoteInput");
        return input ? input.value.trim() : "";
      };

      if (rawDiff && el("btnCopyPatch")) {
        el("btnCopyPatch").addEventListener("click", () => copyText(rawDiff, "unified patch"));
      }
      if (checkoutCmd && el("btnCopyCheckout")) {
        el("btnCopyCheckout").addEventListener("click", () => copyText(checkoutCmd, "checkout command"));
      }
      if (canApprove) {
        el("btnApproveTicket").addEventListener("click", () =>
          runBusy("btnApproveTicket", "Approving and resolving ticket...", () => reviewTicket(tk.ticket_id, "approve", getNote()))
        );
      }
      if (canReject) {
        el("btnRejectTicket").addEventListener("click", async () => {
          const note = getNote();
          const ok = await confirmDialog("Reject Automated Patch", `Reject automated patch for ${tk.ticket_id} and route to needs_decision?`, "Reject Patch");
          if (!ok) return;
          runBusy("btnRejectTicket", "Rejecting patch...", () => reviewTicket(tk.ticket_id, "reject", note));
        });
      }
      if (canEscalate) {
        el("btnEscalateTicket").addEventListener("click", () =>
          runBusy("btnEscalateTicket", "Escalating ticket...", () => reviewTicket(tk.ticket_id, "escalate", getNote()))
        );
      }
      if (canReset) {
        el("btnResetTicketBreaker").addEventListener("click", async () => {
          const note = getNote();
          const ok = await confirmDialog("Reset Fingerprint Breaker", `Reset circuit breaker for fingerprint ${tk.fingerprint} and re-queue halted tickets?`, "Reset Breaker");
          if (!ok) return;
          runBusy("btnResetTicketBreaker", "Resetting fingerprint breaker...", () => resetBreaker(tk.fingerprint, false, note));
        });
      }
    } catch (err) {
      box.innerHTML = `<div class="empty-state">Error loading ticket: ${esc(err.message)}</div>`;
    }
  }

  function renderLedger() {
    const filtered = state.ledger.filter((ev) => {
      if (state.ledgerFilter === "breaker") return ev.event_type === "breaker_tripped" || ev.event_type === "breaker_reset";
      if (state.ledgerFilter === "review") return /review|approve|reject|escalate|heal|patch|resolved/i.test(ev.event_type || "");
      return true;
    });
    el("ledgerCount").textContent = `${filtered.length}/${state.ledger.length}`;
    const feed = el("ledgerFeed");
    if (!filtered.length) {
      feed.innerHTML = `<div class="empty-state">No matching ledger events.</div>`;
      return;
    }
    feed.innerHTML = filtered.map((ev) => {
      const clickable = Boolean(ev.ticket_id && ev.ticket_id !== "global");
      return `
        <button type="button" class="ledger-row ${clickable ? "is-clickable" : ""}" ${clickable ? `data-jump-ticket="${esc(ev.ticket_id)}"` : "disabled"}>
          <div class="ledger-row-head">
            <span class="ledger-type ${ev.event_type === "breaker_tripped" ? "is-trip" : ""}">${esc(ev.event_type)}</span>
            <span class="muted">${esc(ev.timestamp)}</span>
          </div>
          <div>${esc(ev.summary || `${ev.from_status} -> ${ev.to_status}`)}</div>
          <div class="mono muted">${esc(ev.ticket_id || "global")} ${ev.fingerprint ? "· fp:" + esc(ev.fingerprint) : ""}</div>
        </button>
      `;
    }).join("");
    feed.querySelectorAll("[data-jump-ticket]").forEach((row) => {
      row.addEventListener("click", () => {
        const tid = row.getAttribute("data-jump-ticket");
        if (tid) selectTicket(tid);
      });
    });
  }

  async function refreshAll() {
    const [ov, runsRes, ticketsRes, ledgerRes] = await Promise.all([
      api("/api/overview"),
      api("/api/runs?limit=30"),
      api("/api/tickets"),
      api("/api/ledger?limit=50"),
    ]);
    state.overview = ov;
    state.runs = runsRes.runs || [];
    state.tickets = ticketsRes.tickets || [];
    state.ledger = ledgerRes.events || [];
    renderOverview();
    renderTimeline();
    renderTickets();
    renderLedger();
    if (state.selectedTicketId && state.tickets.some((t) => t.ticket_id === state.selectedTicketId)) {
      await selectTicket(state.selectedTicketId);
    } else if (state.tickets.length && !state.selectedTicketId) {
      await selectTicket(state.tickets[0].ticket_id);
    }
  }

  async function runBusy(buttonId, bannerText, fn) {
    const btn = el(buttonId);
    if (btn) btn.disabled = true;
    setBusyState(true, bannerText);
    try {
      await fn();
    } catch (err) {
      showToast(`Error: ${err.message}`, "fail");
    } finally {
      setBusyState(false);
      if (btn) btn.disabled = false;
    }
  }

  async function reviewTicket(ticketId, action, note) {
    await api(`/api/tickets/${encodeURIComponent(ticketId)}/review`, {
      method: "POST",
      body: JSON.stringify({ action, note: note || `Operator ${action} via Studio Console` }),
    });
    showToast(`Ticket ${ticketId} updated (${action}).`, action === "approve" ? "pass" : "warn");
    await refreshAll();
  }

  async function resetBreaker(fingerprint, resetGlobal, note) {
    await api("/api/breaker/reset", {
      method: "POST",
      body: JSON.stringify({
        fingerprint,
        resetGlobal,
        note: note || "Operator reset from Studio Web Console",
      }),
    });
    showToast(resetGlobal ? "Global circuit breaker and budget reset." : `Circuit breaker reset for ${fingerprint}.`, "pass");
    await refreshAll();
  }

  function wireControls() {
    el("ticketFilters").querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        el("ticketFilters").querySelectorAll(".tab").forEach((t) => {
          t.classList.remove("active");
          t.setAttribute("aria-selected", "false");
        });
        tab.classList.add("active");
        tab.setAttribute("aria-selected", "true");
        state.filter = tab.getAttribute("data-filter") || "all";
        renderTickets();
      });
    });

    el("ticketSearch").addEventListener("input", (e) => {
      state.search = e.target.value || "";
      renderTickets();
    });

    el("ledgerFilter").addEventListener("change", (e) => {
      state.ledgerFilter = e.target.value || "all";
      renderLedger();
    });

    el("btnRefresh").addEventListener("click", () => {
      refreshAll().then(() => showToast("Workspace refreshed.", "pass")).catch((err) => showToast(err.message, "fail"));
    });

    el("btnAuthToken").addEventListener("click", openTokenModal);
    el("btnTokenCancel").addEventListener("click", () => el("tokenModal").close());
    el("btnTokenSave").addEventListener("click", () => {
      setApiToken(el("tokenInput").value.trim());
      el("tokenModal").close();
      showToast("API token saved for this session.", "pass");
    });

    el("btnVerify").addEventListener("click", () => runBusy("btnVerify", "Running verification checks & archiving redacted evidence...", async () => {
      const res = await api("/api/verify", { method: "POST", body: "{}" });
      const passed = res.bundle.status === "passed";
      showToast(`Verify ${res.bundle.run_id}: ${res.bundle.status.toUpperCase()} — click bar in timeline to inspect.`, passed ? "pass" : "fail");
      await refreshAll();
    }));

    el("btnRunHeal").addEventListener("click", () => runBusy("btnRunHeal", "Executing 6-stage Verify -> Triage -> Isolated Worktree Self-Heal...", async () => {
      const res = await api("/api/heal", { method: "POST", body: "{}" });
      const oc = ((res.report || {}).outcomes || [])[0];
      showToast(oc ? `Heal ${oc.ticket.ticket_id} -> ${oc.ticket.status} (${oc.action_taken})` : res.report.summary, "pass");
      await refreshAll();
      if (oc && oc.ticket) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnInjectFixable").addEventListener("click", () => runBusy("btnInjectFixable", "Injecting bug & executing 6-stage isolated worktree self-heal...", async () => {
      const res = await api("/api/demo/inject-fixable", { method: "POST", body: "{}" });
      const oc = (res.report.outcomes || [])[0];
      showToast(oc ? `Auto-healed ${oc.ticket.ticket_id} on ${oc.ticket.branch_name} -> ${oc.ticket.status}` : res.report.summary, "pass");
      await refreshAll();
      if (oc && oc.ticket && oc.ticket.ticket_id) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnInjectStubborn").addEventListener("click", () => runBusy("btnInjectStubborn", "Injecting stubborn conflict until 4-layer Circuit Breaker trips...", async () => {
      const res = await api("/api/demo/inject-stubborn", { method: "POST", body: "{}" });
      const oc = ((res.latest_report || {}).outcomes || [])[0];
      showToast(oc ? `Circuit Breaker tripped on ${oc.ticket.ticket_id} (${oc.ticket.status}) after ${res.cycles_executed} cycles` : "Stubborn scenario completed.", "warn");
      await refreshAll();
      if (oc && oc.ticket && oc.ticket.ticket_id) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnResetDemo").addEventListener("click", async () => {
      const ok = await confirmDialog("Reset Demo Sandbox", "Reset the interactive demo sandbox, ledger, and evidence archive to a clean baseline?", "Reset Sandbox");
      if (!ok) return;
      runBusy("btnResetDemo", "Resetting demo sandbox...", async () => {
        await api("/api/demo/reset", { method: "POST", body: "{}" });
        state.selectedRunId = null;
        state.selectedTicketId = null;
        el("evidenceDrawer").classList.add("hidden");
        el("ticketInspector").innerHTML = `<div class="empty-state" id="inspectorEmptyState">Demo sandbox reset to clean baseline.</div>`;
        showToast("Demo sandbox reset.", "pass");
        await refreshAll();
      });
    });

    el("btnResetGlobalBreaker").addEventListener("click", async () => {
      const ok = await confirmDialog("Reset Global Circuit Breaker", "Reset the global circuit breaker budget window and re-queue all halted tickets?", "Reset Global Breaker");
      if (!ok) return;
      runBusy("btnResetGlobalBreaker", "Resetting global breaker...", async () => {
        await resetBreaker("", true, "Global operator reset from Studio Console");
      });
    });

    // Keyboard shortcuts: '/' focus ticket search, 'r' refresh, 'Escape' close evidence drawer
    document.addEventListener("keydown", (ev) => {
      const tag = ev.target && ev.target.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        if (ev.key === "Escape") ev.target.blur();
        return;
      }
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      if (ev.key === "/") {
        ev.preventDefault();
        ev.stopPropagation();
        const inp = el("ticketSearch");
        if (inp) {
          requestAnimationFrame(() => {
            inp.focus();
            inp.select();
          });
        }
      } else if (ev.key === "r" || ev.key === "R") {
        ev.preventDefault();
        refreshAll().then(() => showToast("Refreshed.", "pass")).catch(() => {});
      } else if (ev.key === "Escape" && state.selectedRunId) {
        state.selectedRunId = null;
        el("evidenceDrawer").classList.add("hidden");
        renderTimeline();
      }
    });
  }

  initTheme();
  wireControls();
  refreshAll().catch((err) => showToast(`Initial load failed: ${err.message}`, "fail"));
})();
