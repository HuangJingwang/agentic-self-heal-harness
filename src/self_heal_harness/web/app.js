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
    toastTimer = setTimeout(() => node.classList.add("hidden"), 4500);
  }

  async function api(path, options) {
    const opts = options || {};
    const headers = {
      "X-Harness-Client": "studio-web",
      ...(opts.headers || {}),
    };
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
      throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function copyText(text, label) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        showToast(`Copied ${label}: ${text}`);
        return;
      }
    } catch (_) {
      // Fall through to execCommand fallback
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      showToast(`Copied ${label}: ${text}`);
    } catch (_) {
      showToast(`Copy manually: ${text}`);
    } finally {
      document.body.removeChild(ta);
    }
  }

  function initTheme() {
    const saved = localStorage.getItem("self_heal_theme") || "dark";
    document.documentElement.setAttribute("data-theme", saved);
    el("btnTheme").textContent = saved === "dark" ? "Light Theme" : "Dark Theme";
    el("btnTheme").addEventListener("click", () => {
      const curr = document.documentElement.getAttribute("data-theme") || "dark";
      const next = curr === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("self_heal_theme", next);
      el("btnTheme").textContent = next === "dark" ? "Light Theme" : "Dark Theme";
    });
  }

  function syncModeControls(demoMode) {
    el("btnRunHeal").classList.toggle("hidden", demoMode);
    el("btnInjectFixable").classList.toggle("hidden", !demoMode);
    el("btnInjectStubborn").classList.toggle("hidden", !demoMode);
    el("btnResetDemo").classList.toggle("hidden", !demoMode);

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
    syncModeControls(Boolean(ov.demo_mode));

    el("projectMeta").textContent = `${ov.project_name} · adapter:${ov.adapter}${ov.demo_mode ? " · interactive sandbox" : " · workspace"}`;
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
      html.push(`<div class="run-bar" aria-hidden="true" title="No run recorded"></div>`);
    }
    for (const run of ordered) {
      const pass = run.status === "passed";
      const cls = `run-bar ${pass ? "is-pass" : "is-fail"} ${state.selectedRunId === run.run_id ? "selected" : ""}`;
      const tip = `${run.run_id} | ${run.status.toUpperCase()} | ${run.passed_checks}/${run.total_checks} checks | ${run.duration_ms}ms`;
      html.push(
        `<button type="button" class="${cls}" data-run-id="${esc(run.run_id)}" title="${esc(tip)}" aria-label="${esc(tip)}"></button>`
      );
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
          <span><strong>Digest:</strong> <code class="mono">${esc(bundle.content_digest)}</code></span>
          <button type="button" class="btn btn-subtle btn-sm ml-auto" id="btnCloseEvidence">Close</button>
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

      if (line === "" && current.rows.length === 0) {
        continue;
      }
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
        <div class="diff-file-card">
          <div class="diff-file-header">
            <span>${esc(f.path)}</span>
            <span class="diff-file-stats">
              <span class="diff-stat-add">+${f.added}</span>
              <span class="diff-stat-del">-${f.removed}</span>
            </span>
          </div>
          <div class="diff-viewer">
            <div class="diff-table">${rowsHtml}</div>
          </div>
        </div>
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
      for (let i = 0; i < currentIdx; i += 1) {
        completedSet.add(steps[i]);
      }
      if (tk.status === "resolved") {
        completedSet.add("resolved");
      }
    } else if (isHalted) {
      completedSet.add("queued");
      if (tk.attempts > 0) completedSet.add("running");
      if (tk.reverify_passed !== null && tk.reverify_passed !== undefined) completedSet.add("verifying");
      for (const ev of (tk.events || [])) {
        if (steps.includes(ev.from_status)) completedSet.add(ev.from_status);
        if (steps.includes(ev.to_status)) completedSet.add(ev.to_status);
      }
    }

    const baseHtml = steps.map((st) => {
      let cls = "fsm-step";
      if (completedSet.has(st)) cls += " is-done";
      if (tk.status === st) cls += " is-current";
      return `<span class="${cls}">${st}</span>`;
    }).join("");

    const haltedHtml = isHalted ? `<span class="fsm-step is-broken">${esc(tk.status)}</span>` : "";
    return `<div class="fsm-track" aria-label="Ticket state machine">${baseHtml}${haltedHtml}</div>`;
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
    try {
      const tk = await api(`/api/tickets/${encodeURIComponent(ticketId)}`);
      const ds = tk.diff_stats;
      const diffStatsLine = ds
        ? `${ds.file_count} file(s) · +${ds.lines_added} / -${ds.lines_removed} lines · guardrails ${ds.guardrail_passed ? "PASS" : "BLOCKED"}`
        : "No diff captured";

      const canApprove = tk.status === "pending_review";
      const canReject = tk.status === "pending_review";
      const canEscalate = tk.status !== "resolved" && tk.status !== "needs_decision";
      const canReset = tk.status === "circuit_broken" || tk.status === "needs_decision" || (tk.breaker && tk.breaker.is_open);
      const checkoutCmd = tk.branch_name ? `git checkout ${tk.branch_name}` : "";

      box.innerHTML = `
        <div class="ticket-top">
          <div>
            <strong>${esc(tk.title)}</strong>
            <div class="mono muted">${esc(tk.ticket_id)} · fp:${esc(tk.fingerprint)} · branch:${esc(tk.branch_name || "-")}${tk.fix_commit ? " @" + esc(tk.fix_commit) : ""}</div>
          </div>
          <span class="badge badge-${esc(tk.status)}">${esc(tk.status)}</span>
        </div>
        ${renderFsmTrack(tk)}
        ${tk.fix_summary ? `<div class="muted"><strong>Fix Summary:</strong> ${esc(tk.fix_summary)}</div>` : ""}
        ${tk.reverify_summary ? `<div class="muted"><strong>Re-verify:</strong> ${esc(tk.reverify_summary)}</div>` : ""}
        ${tk.reviewer_note ? `<div class="muted"><strong>Reviewer Note:</strong> ${esc(tk.reviewer_note)}</div>` : ""}
        ${tk.decision_summary ? `<div class="decision-box">${esc(tk.decision_summary)}</div>` : ""}
        <div class="diff-toolbar">
          <div class="muted"><strong>Isolated Worktree Diff:</strong> ${esc(diffStatsLine)}</div>
          ${checkoutCmd ? `<button type="button" class="btn btn-subtle btn-sm" id="btnCopyCheckout">Copy <code>git checkout</code></button>` : ""}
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

      const getNote = () => {
        const input = el("reviewNoteInput");
        return input ? input.value.trim() : "";
      };

      if (checkoutCmd) {
        el("btnCopyCheckout").addEventListener("click", () => copyText(checkoutCmd, "checkout command"));
      }
      if (canApprove) {
        el("btnApproveTicket").addEventListener("click", () =>
          runBusy("btnApproveTicket", () => reviewTicket(tk.ticket_id, "approve", getNote()))
        );
      }
      if (canReject) {
        el("btnRejectTicket").addEventListener("click", () => {
          const note = getNote();
          if (!window.confirm(`Reject automated patch for ${tk.ticket_id} and route to needs_decision?`)) {
            return;
          }
          runBusy("btnRejectTicket", () => reviewTicket(tk.ticket_id, "reject", note));
        });
      }
      if (canEscalate) {
        el("btnEscalateTicket").addEventListener("click", () =>
          runBusy("btnEscalateTicket", () => reviewTicket(tk.ticket_id, "escalate", getNote()))
        );
      }
      if (canReset) {
        el("btnResetTicketBreaker").addEventListener("click", () => {
          const note = getNote();
          if (!window.confirm(`Reset circuit breaker for fingerprint ${tk.fingerprint} and re-queue halted tickets?`)) {
            return;
          }
          runBusy("btnResetTicketBreaker", () => resetBreaker(tk.fingerprint, false, note));
        });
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

  async function reviewTicket(ticketId, action, note) {
    await api(`/api/tickets/${encodeURIComponent(ticketId)}/review`, {
      method: "POST",
      body: JSON.stringify({ action, note: note || `Operator ${action} via Studio Console` }),
    });
    showToast(`Ticket ${ticketId} updated (${action}).`);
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
    showToast(resetGlobal ? "Global circuit breaker and budget reset." : `Circuit breaker reset for ${fingerprint}.`);
    await refreshAll();
  }

  function wireControls() {
    el("ticketFilters").querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        el("ticketFilters").querySelectorAll(".tab").forEach((t) => {
          t.classList.remove("active");
          t.setAttribute("aria-pressed", "false");
        });
        tab.classList.add("active");
        tab.setAttribute("aria-pressed", "true");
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

    el("btnRunHeal").addEventListener("click", () => runBusy("btnRunHeal", async () => {
      const res = await api("/api/heal", { method: "POST", body: "{}" });
      const oc = ((res.report || {}).outcomes || [])[0];
      showToast(oc ? `Heal ${oc.ticket.ticket_id} -> ${oc.ticket.status} (${oc.action_taken})` : res.report.summary);
      await refreshAll();
      if (oc) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnInjectFixable").addEventListener("click", () => runBusy("btnInjectFixable", async () => {
      const res = await api("/api/demo/inject-fixable", { method: "POST", body: "{}" });
      const oc = (res.report.outcomes || [])[0];
      showToast(oc ? `Auto-healed ${oc.ticket.ticket_id} on ${oc.ticket.branch_name} -> ${oc.ticket.status}` : res.report.summary);
      await refreshAll();
      if (oc && oc.ticket && oc.ticket.ticket_id) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnInjectStubborn").addEventListener("click", () => runBusy("btnInjectStubborn", async () => {
      const res = await api("/api/demo/inject-stubborn", { method: "POST", body: "{}" });
      const oc = ((res.latest_report || {}).outcomes || [])[0];
      showToast(oc ? `Circuit Breaker tripped on ${oc.ticket.ticket_id} (${oc.ticket.status}) after ${res.cycles_executed} cycles` : "Stubborn scenario completed.");
      await refreshAll();
      if (oc && oc.ticket && oc.ticket.ticket_id) await selectTicket(oc.ticket.ticket_id);
    }));

    el("btnResetDemo").addEventListener("click", () => {
      if (!window.confirm("Reset the interactive demo sandbox, ledger, and evidence archive to a clean baseline?")) {
        return;
      }
      runBusy("btnResetDemo", async () => {
        await api("/api/demo/reset", { method: "POST", body: "{}" });
        state.selectedRunId = null;
        state.selectedTicketId = null;
        el("evidenceDrawer").classList.add("hidden");
        el("ticketInspector").innerHTML = `<div class="empty-state" id="inspectorEmptyState">Demo sandbox reset to clean baseline.</div>`;
        showToast("Demo sandbox reset.");
        await refreshAll();
      });
    });

    el("btnResetGlobalBreaker").addEventListener("click", () => {
      if (!window.confirm("Reset the global circuit breaker budget window and re-queue all halted tickets?")) {
        return;
      }
      runBusy("btnResetGlobalBreaker", async () => {
        await resetBreaker("", true, "Global operator reset from Studio Console");
      });
    });
  }

  initTheme();
  wireControls();
  refreshAll().catch((err) => showToast(`Initial load failed: ${err.message}`));
})();
