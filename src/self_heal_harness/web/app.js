(function () {
  "use strict";

  const state = {
    overview: null,
    runs: [],
    tickets: [],
    ledger: [],
    filter: "all",
    selectedRunId: null,
    selectedTicketId: null,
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
  function showToast(msg) {
    const node = el("toast");
    node.textContent = msg;
    node.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.add("hidden"), 4200);
  }

  async function api(path, options) {
    const resp = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function initTheme() {
    const saved = localStorage.getItem("self_heal_theme") || "dark";
    document.documentElement.setAttribute("data-theme", saved);
    el("btnTheme").addEventListener("click", () => {
      const curr = document.documentElement.getAttribute("data-theme") || "dark";
      const next = curr === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("self_heal_theme", next);
    });
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;
    el("projectMeta").textContent = `${ov.project_name} · adapter:${ov.adapter}${ov.demo_mode ? " · interactive sandbox" : ""}`;
    el("kpiTotalRuns").textContent = ov.kpi.total_runs;
    el("kpiRunsSplit").textContent = `${ov.kpi.passed_runs} pass / ${ov.kpi.failed_runs} fail`;
    el("kpiPassRate").textContent = `${ov.kpi.pass_rate}%`;
    el("kpiActive").textContent = ov.kpi.active_tickets;
    el("kpiPendingReview").textContent = ov.kpi.pending_review;
    el("kpiBreakerTrips").textContent = ov.kpi.breaker_trips;
    el("kpiNeedsDecision").textContent = `${ov.kpi.needs_decision} needs decision · ${ov.kpi.circuit_broken} broken`;

    const br = ov.breaker;
    const cfg = ov.breaker_config;
    const badge = el("breakerStatusBadge");
    badge.textContent = br.is_open ? `OPEN (${br.trip_layer})` : "CLOSED";
    badge.className = `badge ${br.is_open ? "badge-fail" : "badge-pass"}`;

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
  }

  function renderTimeline() {
    const container = el("timelineBars");
    const ordered = state.runs.slice(0, 30).reverse();
    const padCount = Math.max(0, 30 - ordered.length);
    const html = [];

    for (let i = 0; i < padCount; i += 1) {
      html.push(`<div class="run-bar" title="No run recorded"></div>`);
    }
    for (const run of ordered) {
      const pass = run.status === "passed";
      const cls = `run-bar ${pass ? "is-pass" : "is-fail"} ${state.selectedRunId === run.run_id ? "selected" : ""}`;
      const tip = `${run.run_id} | ${run.status.toUpperCase()} | ${run.passed_checks}/${run.total_checks} checks | ${run.duration_ms}ms`;
      html.push(`<button class="${cls}" data-run-id="${esc(run.run_id)}" title="${esc(tip)}"></button>`);
    }
    container.innerHTML = html.join("");
    container.querySelectorAll("[data-run-id]").forEach((btn) => {
      btn.addEventListener("click", () => selectRun(btn.getAttribute("data-run-id")));
    });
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
            <div class="muted" style="margin-top:4px">${esc(c.summary)}</div>
            ${logText ? `<pre class="log-box">${esc(logText)}</pre>` : ""}
          </div>
        `;
      }).join("");
      drawer.innerHTML = `
        <div class="evidence-meta">
          <span><strong>Run:</strong> <code class="mono">${esc(bundle.run_id)}</code></span>
          <span><strong>Status:</strong> <span class="badge badge-${bundle.status === "passed" ? "pass" : "fail"}">${esc(bundle.status)}</span></span>
          <span><strong>Git:</strong> <code class="mono">${esc(bundle.git_branch || "-")}@${esc(bundle.git_sha || "-")}</code></span>
          <span><strong>Digest:</strong> <code class="mono">${esc(bundle.content_digest)}</code></span>
          <button class="btn btn-subtle btn-sm" id="btnCloseEvidence" style="margin-left:auto">Close</button>
        </div>
        ${checksHtml}
      `;
      el("btnCloseEvidence").addEventListener("click", () => {
        state.selectedRunId = null;
        drawer.classList.add("hidden");
        renderTimeline();
      });
    } catch (err) {
      drawer.innerHTML = `<div class="muted">Failed to load run: ${esc(err.message)}</div>`;
    }
  }

  function renderDiff(diffText) {
    if (!diffText || !diffText.trim()) {
      return `<div class="muted">No code diff recorded for this ticket.</div>`;
    }
    const lines = diffText.split("\n").map((line) => {
      let cls = "diff-line";
      if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff --git") || line.startsWith("index ")) {
        cls += " diff-meta";
      } else if (line.startsWith("@@")) {
        cls += " diff-hunk";
      } else if (line.startsWith("+")) {
        cls += " diff-add";
      } else if (line.startsWith("-")) {
        cls += " diff-del";
      }
      return `<div class="${cls}">${esc(line)}</div>`;
    });
    return `<div class="diff-viewer">${lines.join("")}</div>`;
  }

  function renderTickets() {
    const list = el("ticketList");
    const filtered = state.filter === "all"
      ? state.tickets
      : state.tickets.filter((t) => t.status === state.filter);

    if (!filtered.length) {
      list.innerHTML = `<div class="empty-state">No tickets match filter <code>${esc(state.filter)}</code>.</div>`;
      return;
    }

    list.innerHTML = filtered.map((t) => `
      <div class="ticket-item ${state.selectedTicketId === t.ticket_id ? "selected" : ""}" data-ticket-id="${esc(t.ticket_id)}">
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
      </div>
    `).join("");

    list.querySelectorAll("[data-ticket-id]").forEach((row) => {
      row.addEventListener("click", () => selectTicket(row.getAttribute("data-ticket-id")));
    });
  }

  async function selectTicket(ticketId) {
    state.selectedTicketId = ticketId;
    renderTickets();
    const box = el("ticketInspector");
    try {
      const tk = await api(`/api/tickets/${encodeURIComponent(ticketId)}`);
      const steps = ["queued", "running", "verifying", "pending_review", "resolved"];
      const isHaltedState = tk.status === "circuit_broken" || tk.status === "needs_decision";
      const trackHtml = steps.map((st) => {
        let cls = "fsm-step";
        if (tk.status === st) cls += " is-current";
        else if (tk.status === "resolved") cls += " is-done";
        return `<span class="${cls}">${st}</span>`;
      }).join("") + (isHaltedState ? `<span class="fsm-step is-broken">${esc(tk.status)}</span>` : "");

      const ds = tk.diff_stats;
      const diffStatsLine = ds
        ? `${ds.file_count} file(s) · +${ds.lines_added} / -${ds.lines_removed} lines · guardrails ${ds.guardrail_passed ? "PASS" : "BLOCKED"}`
        : "No diff captured";

      const canApprove = tk.status === "pending_review";
      const canEscalate = tk.status !== "resolved" && tk.status !== "needs_decision";
      const canReset = tk.status === "circuit_broken" || (tk.breaker && tk.breaker.is_open);

      box.innerHTML = `
        <div class="ticket-top">
          <div>
            <strong>${esc(tk.title)}</strong>
            <div class="mono muted">${esc(tk.ticket_id)} · fp:${esc(tk.fingerprint)} · branch:${esc(tk.branch_name || "-")}${tk.fix_commit ? " @" + esc(tk.fix_commit) : ""}</div>
          </div>
          <span class="badge badge-${esc(tk.status)}">${esc(tk.status)}</span>
        </div>
        <div class="fsm-track">${trackHtml}</div>
        ${tk.fix_summary ? `<div class="muted"><strong>Fix Summary:</strong> ${esc(tk.fix_summary)}</div>` : ""}
        ${tk.reverify_summary ? `<div class="muted"><strong>Re-verify:</strong> ${esc(tk.reverify_summary)}</div>` : ""}
        ${tk.decision_summary ? `<div class="decision-box">${esc(tk.decision_summary)}</div>` : ""}
        <div class="muted" style="margin-top:8px"><strong>Isolated Worktree Diff:</strong> ${esc(diffStatsLine)}</div>
        ${renderDiff(ds ? ds.unified_diff : "")}
        <div class="action-bar">
          ${canApprove ? `<button class="btn btn-pass btn-sm" id="btnApproveTicket">Approve &amp; Resolve</button>` : ""}
          ${canEscalate ? `<button class="btn btn-danger-outline btn-sm" id="btnEscalateTicket">Escalate to Decision</button>` : ""}
          ${canReset ? `<button class="btn btn-subtle btn-sm" id="btnResetTicketBreaker">Reset Breaker for Fingerprint</button>` : ""}
        </div>
      `;

      if (canApprove) {
        el("btnApproveTicket").addEventListener("click", () => reviewTicket(tk.ticket_id, "approve"));
      }
      if (canEscalate) {
        el("btnEscalateTicket").addEventListener("click", () => reviewTicket(tk.ticket_id, "escalate"));
      }
      if (canReset) {
        el("btnResetTicketBreaker").addEventListener("click", () => resetBreaker(tk.fingerprint, false));
      }
    } catch (err) {
      box.innerHTML = `<div class="empty-state">Error loading ticket: ${esc(err.message)}</div>`;
    }
  }

  function renderLedger() {
    el("ledgerCount").textContent = `${state.ledger.length} events`;
    const feed = el("ledgerFeed");
    if (!state.ledger.length) {
      feed.innerHTML = `<div class="empty-state">No ledger events yet.</div>`;
      return;
    }
    feed.innerHTML = state.ledger.map((ev) => `
      <div class="ledger-row">
        <div class="ledger-row-head">
          <span class="ledger-type ${ev.event_type === "breaker_tripped" ? "is-trip" : ""}">${esc(ev.event_type)}</span>
          <span class="muted">${esc(ev.timestamp)}</span>
        </div>
        <div>${esc(ev.summary || `${ev.from_status} -> ${ev.to_status}`)}</div>
        <div class="mono muted">${esc(ev.ticket_id || "global")} ${ev.fingerprint ? "· fp:" + esc(ev.fingerprint) : ""}</div>
      </div>
    `).join("");
  }

  async function refreshAll() {
    const [ov, runsRes, ticketsRes, ledgerRes] = await Promise.all([
      api("/api/overview"),
      api("/api/runs?limit=30"),
      api("/api/tickets"),
      api("/api/ledger?limit=40"),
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

  async function runBusy(buttonId, fn) {
    const btn = el(buttonId);
    if (btn) btn.disabled = true;
    try {
      await fn();
    } catch (err) {
      showToast(`Error: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function reviewTicket(ticketId, action) {
    await api(`/api/tickets/${encodeURIComponent(ticketId)}/review`, {
      method: "POST",
      body: JSON.stringify({ action, note: `Operator ${action} via Studio Console` }),
    });
    showToast(`Ticket ${ticketId} updated (${action}).`);
    await refreshAll();
  }

  async function resetBreaker(fingerprint, resetGlobal) {
    await api("/api/breaker/reset", {
      method: "POST",
      body: JSON.stringify({ fingerprint, resetGlobal }),
    });
    showToast(resetGlobal ? "Global circuit breaker and budget reset." : `Circuit breaker reset for ${fingerprint}.`);
    await refreshAll();
  }

  function wireControls() {
    el("ticketFilters").querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        el("ticketFilters").querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.filter = tab.getAttribute("data-filter") || "all";
        renderTickets();
      });
    });

    el("btnVerify").addEventListener("click", () => runBusy("btnVerify", async () => {
      const res = await api("/api/verify", { method: "POST", body: "{}" });
      showToast(`Verify ${res.bundle.run_id}: ${res.bundle.status.toUpperCase()}`);
      await refreshAll();
      await selectRun(res.bundle.run_id);
    }));

    el("btnInjectFixable").addEventListener("click", () => runBusy("btnInjectFixable", async () => {
      const res = await api("/api/demo/inject-fixable", { method: "POST", body: "{}" });
      const oc = (res.report.outcomes || [])[0];
      showToast(oc ? `Auto-healed ${oc.ticket.ticket_id} on ${oc.ticket.branch_name} -> ${oc.ticket.status}` : res.report.summary);
      await refreshAll();
      if (oc) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnInjectStubborn").addEventListener("click", () => runBusy("btnInjectStubborn", async () => {
      const res = await api("/api/demo/inject-stubborn", { method: "POST", body: "{}" });
      const oc = ((res.latest_report || {}).outcomes || [])[0];
      showToast(oc ? `Circuit Breaker tripped on ${oc.ticket.ticket_id} (${oc.ticket.status}) after ${res.cycles_executed} cycles` : "Stubborn scenario completed.");
      await refreshAll();
      if (oc) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnResetDemo").addEventListener("click", () => runBusy("btnResetDemo", async () => {
      await api("/api/demo/reset", { method: "POST", body: "{}" });
      state.selectedRunId = null;
      state.selectedTicketId = null;
      el("evidenceDrawer").classList.add("hidden");
      el("ticketInspector").innerHTML = `<div class="empty-state">Demo sandbox reset to clean baseline.</div>`;
      showToast("Demo sandbox reset.");
      await refreshAll();
    }));

    el("btnResetGlobalBreaker").addEventListener("click", () => runBusy("btnResetGlobalBreaker", async () => {
      await resetBreaker("", true);
    }));
  }

  initTheme();
  wireControls();
  refreshAll().catch((err) => showToast(`Initial load failed: ${err.message}`));
})();
