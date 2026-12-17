(() => {
  "use strict";

  const WATCHER_LABELS = {
    macro: "MacroWatcher",
    geopol: "GeoPolWatcher",
    country: "CountryWatcher",
  };
  const COUNTRY_ONLY_MODES = new Set([
    "cache-only",
    "channels-only",
    "backfill-dates",
    "regroup-issues",
  ]);

  let catalogOverview = null;
  let activeCatalogWatcher = "macro";
  let editingChannelOriginal = null;
  let editingAnalystOriginal = null;
  let runPollTimer = null;
  let checkPollTimer = null;
  let ingestPollTimer = null;
  let evalPollTimer = null;
  let evalRecordsCache = [];
  let briefingPollTimer = null;
  let briefingTargetsCache = null;
  let currentBriefingResult = null;

  // ---- Helpers ----

  function esc(val) {
    return String(val ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString("de-DE");
  }

  function fmtBytes(bytes) {
    if (!bytes) return "0 B";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function slugify(text) {
    return (text || "")
      .toLowerCase()
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "");
  }

  function fileBasename(pathStr) {
    return String(pathStr || "").split(/[/\\]/).pop() || "";
  }

  function reportUrl(name, ts = null) {
    const bust = ts != null ? ts : Date.now();
    return `/api/reports/${encodeURIComponent(name)}?t=${encodeURIComponent(bust)}`;
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      const msg = (data && (data.detail || data.error)) || `HTTP ${resp.status}`;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return data;
  }

  function showEl(el, show = true) {
    if (!el) return;
    el.classList.toggle("hidden", !show);
  }

  function renderProgressBox(boxEl, progress, startedAt, finishedAt, isRunning) {
    if (!boxEl) return;
    if (!progress && !isRunning) {
      showEl(boxEl, false);
      return;
    }
    const p = progress || {};
    const hasPct = typeof p.percent === "number" && !Number.isNaN(p.percent);
    const pct = hasPct ? Math.max(0, Math.min(100, p.percent)) : 0;

    let elapsed = "";
    if (startedAt) {
      const endMs = finishedAt ? new Date(finishedAt).getTime() : Date.now();
      const sec = Math.max(0, Math.round((endMs - new Date(startedAt).getTime()) / 1000));
      elapsed = `${sec}s`;
    }

    const phaseBadge = p.phase ? `<span class="badge info">${esc(p.phase)}</span>` : "";
    const rightInfo = [
      hasPct ? `${pct}%` : (isRunning ? "läuft…" : ""),
      elapsed ? `Laufzeit: ${elapsed}` : "",
    ]
      .filter(Boolean)
      .join(" • ");

    boxEl.innerHTML = `
      <div class="progress-meta">
        <div>${phaseBadge} <span style="margin-left:0.35rem;">${esc(p.detail || "Verarbeite…")}</span></div>
        <div class="muted small mono">${esc(rightInfo)}</div>
      </div>
      <div class="progress-track">
        <div class="progress-fill ${!hasPct && isRunning ? "indeterminate" : ""}" style="width: ${hasPct ? pct : 100}%;"></div>
      </div>`;
    showEl(boxEl, true);
  }

  // ---- Tabs ----

  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
    if (tabName === "runs") {
      loadDiagLogs();
    }
    if (tabName === "catalog" && !catalogOverview) {
      loadCatalog();
    }
    if (tabName === "eval") {
      loadEvaluations();
    }
    if (tabName === "briefing") {
      if (!briefingTargetsCache) {
        loadBriefingTargets();
      }
      loadBriefingsList();
    }
    if (tabName === "reports") {
      loadReports();
    }
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // ---- Top Status & Watcher Cards ----

  async function refreshStatus() {
    const errBanner = document.getElementById("status-error-banner");
    try {
      const st = await apiFetch("/api/status");
      showEl(errBanner, false);

      const pillProxy = document.getElementById("pill-proxy");
      if (st.proxy_configured) {
        pillProxy.textContent = "Proxy: Konfiguriert";
        pillProxy.className = "pill ok";
      } else if (st.proxy_mandatory) {
        pillProxy.textContent = "Proxy: FEHLT (Pflicht!)";
        pillProxy.className = "pill err";
      } else {
        pillProxy.textContent = "Proxy: Inaktiv";
        pillProxy.className = "pill warn";
      }

      const pillLlm = document.getElementById("pill-llm");
      pillLlm.textContent = `LLM: ${st.llm_provider} / ${st.llm_model}`;
      pillLlm.className = "pill";

      const pillTr = document.getElementById("pill-transcripts");
      pillTr.textContent = `Transkript-Pool: ${st.unified_transcripts_count}`;
      pillTr.className = "pill";

      updateRunBusyPill(Boolean(st.run_busy));
      renderWatcherCards(st.watchers || {});
    } catch (err) {
      errBanner.textContent = `Status konnte nicht geladen werden: ${err.message}`;
      showEl(errBanner, true);
    }
  }

  function updateRunBusyPill(busy) {
    const pillRun = document.getElementById("pill-run");
    const btnStart = document.getElementById("btn-start-run");
    if (busy) {
      pillRun.textContent = "Lauf: Aktiv…";
      pillRun.className = "pill running";
      if (btnStart) btnStart.disabled = true;
    } else {
      pillRun.textContent = "Lauf: Bereit";
      pillRun.className = "pill ok";
      if (btnStart) btnStart.disabled = false;
    }
  }

  function renderWatcherCards(watchers) {
    const container = document.getElementById("watcher-cards");
    const order = ["macro", "geopol", "country"];
    const labels = {
      macro: { primary: "Market Calls", secondary: "Stances" },
      geopol: { primary: "Hypothesen", secondary: null },
      country: { primary: "Länder-Events", secondary: "Länderprofile" },
    };

    container.innerHTML = order
      .map((w) => {
        const s = watchers[w];
        if (!s) return "";
        const lbl = labels[w];
        const secHtml = lbl.secondary
          ? `<div class="kpi"><div class="label">${lbl.secondary}</div><div class="value">${s.secondary_records_count}</div></div>`
          : "";
        const analystsHtml =
          w === "country"
            ? `<div class="kpi"><div class="label">Analysten</div><div class="value muted" style="font-size:0.9rem;">— (kein Filter)</div></div>`
            : `<div class="kpi"><div class="label">Analysten</div><div class="value">${s.analysts_count}</div></div>`;

        const openNow = (s.open_for_transcript || 0) + (s.open_for_extraction || 0);
        const trackedHint = w !== "country" ? ` • Tracked: ${s.open_videos_total}` : "";

        return `
          <div class="card" style="margin-bottom:0;">
            <div class="card-header">
              <h3>${WATCHER_LABELS[w]}</h3>
              <span class="badge info">${s.channels_count} Kanäle</span>
            </div>
            <div class="kpi-grid">
              ${analystsHtml}
              <div class="kpi">
                <div class="label">Offene Queue</div>
                <div class="value">${openNow}</div>
                <div class="muted" style="font-size:0.72rem;">Tr: ${s.open_for_transcript} • Ext: ${s.open_for_extraction}${trackedHint}</div>
              </div>
              <div class="kpi">
                <div class="label">${lbl.primary}</div>
                <div class="value">${s.primary_records_count}</div>
              </div>
              ${secHtml}
              <div class="kpi">
                <div class="label">Notes</div>
                <div class="value">${s.notes_count}</div>
              </div>
            </div>
            <div class="muted small">Letzter Lauf: ${esc(fmtDate(s.last_run_at))}</div>
          </div>`;
      })
      .join("");
  }

  document.getElementById("btn-refresh-status").addEventListener("click", refreshStatus);

  // ---- Read-Only New Video Check ----

  document.getElementById("btn-check-new").addEventListener("click", async () => {
    const watchers = Array.from(document.querySelectorAll(".check-watcher:checked")).map((c) => c.value);
    const statusEl = document.getElementById("check-new-status");
    const resEl = document.getElementById("check-new-result");
    const btn = document.getElementById("btn-check-new");

    if (!watchers.length) {
      statusEl.textContent = "Bitte mindestens einen Watcher auswählen.";
      return;
    }

    btn.disabled = true;
    showEl(resEl, false);
    statusEl.textContent = "Starte Read-Only-Prüfung über Proxy…";

    try {
      const snap = await apiFetch("/api/check-new-videos", {
        method: "POST",
        body: JSON.stringify({ watchers }),
      });
      renderCheckSnapshot(snap, true);
      startCheckPolling();
    } catch (err) {
      statusEl.textContent = `Fehler bei der Prüfung: ${err.message}`;
      btn.disabled = false;
    }
  });

  async function fetchCurrentCheck() {
    try {
      const payload = await apiFetch("/api/check-new-videos/current");
      if (payload.job) {
        renderCheckSnapshot(payload.job, Boolean(payload.busy));
        if (payload.job.status === "running") {
          startCheckPolling();
        } else {
          stopCheckPolling();
        }
      }
    } catch {
      // Ignore transient errors
    }
  }

  function startCheckPolling() {
    if (checkPollTimer) return;
    checkPollTimer = setInterval(async () => {
      try {
        const payload = await apiFetch("/api/check-new-videos/current");
        if (payload.job) {
          renderCheckSnapshot(payload.job, payload.job.status === "running");
          if (payload.job.status !== "running") {
            stopCheckPolling();
          }
        }
      } catch {
        // Keep polling on transient errors
      }
    }, 700);
  }

  function stopCheckPolling() {
    if (checkPollTimer) {
      clearInterval(checkPollTimer);
      checkPollTimer = null;
    }
  }

  function renderCheckSnapshot(snap, isRunning) {
    const btn = document.getElementById("btn-check-new");
    const statusEl = document.getElementById("check-new-status");
    const progEl = document.getElementById("check-progress-box");
    const resEl = document.getElementById("check-new-result");

    btn.disabled = isRunning || snap.status === "running";
    renderProgressBox(
      progEl,
      snap.progress,
      snap.started_at,
      snap.finished_at,
      snap.status === "running"
    );

    if (snap.status === "running") {
      statusEl.textContent = "Frage YouTube-Feeds über Proxy ab (Read-Only)…";
      return;
    }

    if (snap.status === "failed") {
      statusEl.textContent = `Fehler bei der Prüfung: ${snap.error || "Unbekannter Fehler"}`;
      showEl(resEl, false);
      return;
    }

    if (snap.result) {
      const data = snap.result;
      statusEl.textContent = `Geprüft am ${fmtDate(data.checked_at)} • Eindeutige neue Video-IDs: ${(data.unique_new_video_ids || []).length}`;
      renderCheckNewResult(data);
      showEl(resEl, true);
    }
  }

  function renderCheckNewResult(data) {
    const resEl = document.getElementById("check-new-result");
    const checkedList = data.watchers_checked || [];
    const totalOpenNow = checkedList.reduce((acc, w) => {
      const r = (data.watchers || {})[w];
      return acc + (r ? (r.open_for_transcript || 0) + (r.open_for_extraction || 0) : 0);
    }, 0);
    const totalPendingNow = totalOpenNow + (data.total_new_relevant_online || 0);

    const kpis = `
      <div class="kpi-grid" style="margin-top:0.85rem;">
        <div class="kpi"><div class="label">Bereits in Queue</div><div class="value">${totalOpenNow}</div></div>
        <div class="kpi"><div class="label">Neu relevant online</div><div class="value" style="color:var(--accent);">${data.total_new_relevant_online}</div></div>
        <div class="kpi"><div class="label">Gesamt ausstehend</div><div class="value" style="color:var(--ok);">${totalPendingNow}</div></div>
        <div class="kpi"><div class="label">Unique neue IDs</div><div class="value">${(data.unique_new_video_ids || []).length}</div></div>
      </div>`;

    const cards = checkedList
      .map((w) => {
        const r = (data.watchers || {})[w];
        if (!r) return "";
        const openNow = (r.open_for_transcript || 0) + (r.open_for_extraction || 0);
        const pendingNow = openNow + (r.new_relevant_videos_count || 0);
        const trackedHint = w !== "country" ? ` • Tracked: ${r.open_in_queue_total}` : "";
        const errHtml = (r.errors || []).length
          ? `<div class="banner err small" style="margin-top:0.5rem;">${r.errors.map(esc).join("<br>")}</div>`
          : "";
        const warnHtml = (r.warnings || []).length
          ? `<div class="banner warn small" style="margin-top:0.5rem;">${r.warnings.map(esc).join("<br>")}</div>`
          : "";
        const sharedLine =
          w === "country"
            ? `<div class="kpi"><div class="label">Shared Pool neu</div><div class="value">${r.new_shared_pool_count}</div></div>`
            : "";

        const rows = (r.new_relevant_videos || [])
          .map(
            (v) => `
            <tr>
              <td><a href="${esc(v.url)}" target="_blank" rel="noopener">${esc(v.title)}</a><div class="muted small mono">${esc(v.video_id)}</div></td>
              <td>${esc(v.channel_name)}</td>
              <td class="small">${esc(fmtDate(v.published_at))}</td>
              <td class="small">${(v.matched_analysts || []).map((a) => `<span class="badge info">${esc(a)}</span>`).join(" ") || "—"}</td>
              <td><span class="badge">${esc(v.source)}</span></td>
            </tr>`
          )
          .join("");

        const listDetails = (r.new_relevant_videos || []).length
          ? `<details>
              <summary>Gefundene neue Videos anzeigen (${r.new_relevant_videos.length})</summary>
              <div class="table-wrap" style="margin-top:0.5rem;">
                <table>
                  <thead><tr><th>Titel</th><th>Kanal</th><th>Datum</th><th>Analysten</th><th>Quelle</th></tr></thead>
                  <tbody>${rows}</tbody>
                </table>
              </div>
            </details>`
          : `<div class="muted small" style="margin-top:0.4rem;">Keine neuen relevanten Videos online entdeckt.</div>`;

        return `
          <div class="card" style="margin-bottom:0.85rem; background:var(--surface-2);">
            <div class="card-header">
              <h3>${WATCHER_LABELS[w] || esc(w)}</h3>
              <span class="badge ${r.channels_failed ? "warn" : "ok"}">Kanäle OK: ${r.channels_ok}/${r.channels_checked}</span>
            </div>
            <div class="kpi-grid">
              <div class="kpi"><div class="label">Im Feed (roh)</div><div class="value">${r.new_videos_raw_count}</div></div>
              <div class="kpi"><div class="label">Neu relevant</div><div class="value">${r.new_relevant_videos_count}</div></div>
              ${sharedLine}
              <div class="kpi"><div class="label">Offene Queue (Tr/Ext)</div><div class="value">${openNow}</div><div class="muted small">Tr: ${r.open_for_transcript} • Ext: ${r.open_for_extraction}${trackedHint}</div></div>
              <div class="kpi"><div class="label">Gesamt offen</div><div class="value">${pendingNow}</div></div>
            </div>
            ${errHtml}
            ${warnHtml}
            ${listDetails}
          </div>`;
      })
      .join("");

    resEl.innerHTML = kpis + cards;
  }

  // ---- Pipeline Runs ----

  const runModeSelect = document.getElementById("run-mode");
  const rescanDateWrap = document.getElementById("rescan-date-wrap");

  function syncRunModeOptions() {
    const selectedWatchers = Array.from(document.querySelectorAll(".run-watcher:checked")).map((c) => c.value);
    const onlyCountry = selectedWatchers.length === 1 && selectedWatchers[0] === "country";

    Array.from(runModeSelect.options).forEach((opt) => {
      if (COUNTRY_ONLY_MODES.has(opt.value)) {
        opt.disabled = !onlyCountry;
      }
    });

    if (!onlyCountry && COUNTRY_ONLY_MODES.has(runModeSelect.value)) {
      runModeSelect.value = "full";
    }
    showEl(rescanDateWrap, runModeSelect.value === "rescan");
  }

  document.querySelectorAll(".run-watcher").forEach((cb) => cb.addEventListener("change", syncRunModeOptions));
  runModeSelect.addEventListener("change", syncRunModeOptions);
  syncRunModeOptions();

  document.getElementById("run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("run-form-error");
    showEl(errBox, false);

    const watchers = Array.from(document.querySelectorAll(".run-watcher:checked")).map((c) => c.value);
    if (!watchers.length) {
      errBox.textContent = "Bitte mindestens einen Ziel-Watcher auswählen.";
      showEl(errBox, true);
      return;
    }

    const mode = runModeSelect.value;
    const rescanDate = document.getElementById("run-rescan-date").value || null;
    const llmProvider = document.getElementById("run-provider").value || null;
    const dryRun = document.getElementById("run-dry-run").checked;

    try {
      const snap = await apiFetch("/api/runs", {
        method: "POST",
        body: JSON.stringify({
          watchers,
          mode,
          dry_run: dryRun,
          rescan_from_date: mode === "rescan" ? rescanDate : null,
          llm_provider: llmProvider,
        }),
      });
      renderRunSnapshot(snap, true);
      startRunPolling();
    } catch (err) {
      errBox.textContent = err.message;
      showEl(errBox, true);
    }
  });

  async function fetchCurrentRun() {
    try {
      const payload = await apiFetch("/api/runs/current");
      updateRunBusyPill(Boolean(payload.busy));
      if (payload.run) {
        renderRunSnapshot(payload.run, Boolean(payload.busy));
        if (payload.run.status === "running") {
          startRunPolling();
        } else {
          stopRunPolling();
        }
      }
    } catch {
      // Ignore transient poll errors
    }
  }

  function startRunPolling() {
    if (runPollTimer) return;
    runPollTimer = setInterval(async () => {
      try {
        const payload = await apiFetch("/api/runs/current");
        updateRunBusyPill(Boolean(payload.busy));
        if (payload.run) {
          renderRunSnapshot(payload.run, payload.run.status === "running");
          if (payload.run.status !== "running") {
            stopRunPolling();
            refreshStatus();
            loadReports();
          }
        }
      } catch {
        // Keep polling on transient network glitch
      }
    }, 800);
  }

  function stopRunPolling() {
    if (runPollTimer) {
      clearInterval(runPollTimer);
      runPollTimer = null;
    }
  }

  function renderRunSnapshot(snap, isRunning) {
    const panel = document.getElementById("run-live-panel");
    const banner = document.getElementById("run-summary-banner");
    const progEl = document.getElementById("run-progress-box");
    const grid = document.getElementById("run-metrics-grid");
    const logsEl = document.getElementById("run-logs");
    showEl(panel, true);
    updateRunBusyPill(isRunning || snap.status === "running");
    renderProgressBox(
      progEl,
      snap.progress,
      snap.started_at,
      snap.finished_at,
      snap.status === "running"
    );

    const statusBadge =
      snap.status === "running"
        ? "info"
        : snap.status === "completed"
        ? "ok"
        : "err";
    banner.className = `banner ${statusBadge}`;

    let durationText = "";
    if (snap.started_at && snap.finished_at) {
      const sec = Math.max(0, Math.round((new Date(snap.finished_at) - new Date(snap.started_at)) / 1000));
      durationText = ` • Dauer: ${sec}s`;
    }
    banner.innerHTML = `
      <strong>Lauf ${esc(snap.run_id)}</strong> — Status: <strong>${esc(snap.status.toUpperCase())}</strong>
      | Watcher: <code>${esc((snap.watchers || []).join(" → "))}</code>
      | Modus: <code>${esc(snap.mode)}</code>${snap.dry_run ? " (Dry-Run)" : ""}${snap.llm_provider ? ` | Provider: <code>${esc(snap.llm_provider)}</code>` : ""}
      ${durationText}
      ${snap.error ? `<div style="margin-top:0.35rem;">Fehler: ${esc(snap.error)}</div>` : ""}`;

    logsEl.textContent = (snap.logs || []).join("\n");
    if (snap.status === "running") {
      logsEl.scrollTop = logsEl.scrollHeight;
    }

    if (snap.result && snap.result.results) {
      const order = snap.result.execution_order || Object.keys(snap.result.results);
      grid.innerHTML = order
        .map((w) => {
          const step = snap.result.results[w];
          if (!step) return "";
          const m = step.metrics || {};
          const extractedCount =
            m.new_calls_extracted ??
            m.new_hypotheses_extracted ??
            m.new_events_extracted ??
            0;
          const updatedEvents = m.updated_events_extracted ?? null;
          const foundLine =
            w === "country"
              ? `${m.own_channel_videos_found ?? 0} (Eigene) + ${m.shared_cache_videos_found ?? 0} (Shared)`
              : `${m.new_videos_found ?? 0}`;

          const reportBtns = (step.report_files || [])
            .map((rf) => {
              const name = fileBasename(rf);
              return `<a class="btn btn-sm" href="${reportUrl(name)}" target="_blank" rel="noopener">${esc(name)} öffnen</a>`;
            })
            .join(" ");

          const warnHtml = (step.warnings || []).length
            ? `<div class="banner warn small" style="margin-top:0.5rem;">${step.warnings.map(esc).join("<br>")}</div>`
            : "";
          const errHtml = (step.errors || []).length
            ? `<div class="banner err small" style="margin-top:0.5rem;">${step.errors.map(esc).join("<br>")}</div>`
            : "";

          return `
            <div class="card" style="margin-bottom:0; background:var(--surface-2);">
              <div class="card-header">
                <h3>${WATCHER_LABELS[w] || esc(w)}</h3>
                <span class="badge ${step.success ? "ok" : "err"}">${step.success ? "Erfolgreich" : "Fehler"}</span>
              </div>
              <div class="kpi-grid">
                <div class="kpi"><div class="label">Kanäle OK</div><div class="value">${m.channels_ok ?? 0}/${m.channels_checked ?? 0}</div><div class="muted small">Fehler: ${m.channels_failed ?? 0}</div></div>
                <div class="kpi"><div class="label">Neue Videos</div><div class="value" style="font-size:1rem;">${foundLine}</div></div>
                <div class="kpi"><div class="label">Transkripte</div><div class="value">${m.transcripts_fetched ?? 0}</div><div class="muted small">${m.transcripts_reused != null ? `Reused: ${m.transcripts_reused} • ` : ""}Fehler: ${m.transcripts_failed ?? 0}</div></div>
                <div class="kpi"><div class="label">Extraktionen</div><div class="value">${m.extractions_attempted ?? 0}</div><div class="muted small">Neu: ${extractedCount}${updatedEvents !== null ? ` • Upd: ${updatedEvents}` : ""}</div></div>
                <div class="kpi"><div class="label">Tokens</div><div class="value">${(m.total_tokens_used ?? 0).toLocaleString("de-DE")}</div></div>
                <div class="kpi"><div class="label">Archiviert</div><div class="value">${m.archived_entries_count ?? 0}</div></div>
              </div>
              ${warnHtml}
              ${errHtml}
              ${reportBtns ? `<div class="checks" style="margin-top:0.65rem;">${reportBtns}</div>` : ""}
            </div>`;
        })
        .join("");
    } else {
      grid.innerHTML = "";
    }
  }

  // ---- Single / Multi-Video Ingestion ----

  document.getElementById("ingest-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("ingest-error");
    const resBox = document.getElementById("ingest-result");
    const btn = document.getElementById("btn-ingest-submit");
    showEl(errBox, false);
    showEl(resBox, false);

    const rawInput = document.getElementById("ingest-input").value.trim();
    const targets = Array.from(document.querySelectorAll(".ingest-target:checked")).map((c) => c.value);
    const extractNow = document.getElementById("ingest-extract").checked;
    const force = document.getElementById("ingest-force").checked;
    const dryRun = document.getElementById("ingest-dry-run").checked;
    const llmProvider = document.getElementById("ingest-provider").value || null;

    if (!rawInput) {
      errBox.textContent = "Bitte mindestens eine YouTube-URL oder Video-ID eingeben.";
      showEl(errBox, true);
      return;
    }
    if (!targets.length) {
      errBox.textContent = "Bitte mindestens einen Ziel-Watcher auswählen.";
      showEl(errBox, true);
      return;
    }

    btn.disabled = true;
    btn.textContent = extractNow && !dryRun ? "Lade & extrahiere…" : "Speise ein…";

    try {
      const snap = await apiFetch("/api/ingest", {
        method: "POST",
        body: JSON.stringify({
          raw_input: rawInput,
          targets,
          extract_now: extractNow,
          force,
          dry_run: dryRun,
          llm_provider: llmProvider,
        }),
      });
      renderIngestSnapshot(snap, true);
      startIngestPolling();
    } catch (err) {
      errBox.textContent = err.message;
      showEl(errBox, true);
      btn.disabled = false;
      btn.textContent = "Videos einspeisen";
    }
  });

  async function fetchCurrentIngest() {
    try {
      const payload = await apiFetch("/api/ingest/current");
      if (payload.job) {
        renderIngestSnapshot(payload.job, Boolean(payload.busy));
        if (payload.job.status === "running") {
          startIngestPolling();
        } else {
          stopIngestPolling();
        }
      }
    } catch {
      // Ignore transient errors
    }
  }

  function startIngestPolling() {
    if (ingestPollTimer) return;
    ingestPollTimer = setInterval(async () => {
      try {
        const payload = await apiFetch("/api/ingest/current");
        if (payload.job) {
          renderIngestSnapshot(payload.job, payload.job.status === "running");
          if (payload.job.status !== "running") {
            stopIngestPolling();
            refreshStatus();
            loadReports();
          }
        }
      } catch {
        // Keep polling on transient errors
      }
    }, 700);
  }

  function stopIngestPolling() {
    if (ingestPollTimer) {
      clearInterval(ingestPollTimer);
      ingestPollTimer = null;
    }
  }

  function renderIngestSnapshot(snap, isRunning) {
    const btn = document.getElementById("btn-ingest-submit");
    const errBox = document.getElementById("ingest-error");
    const progEl = document.getElementById("ingest-progress-box");
    const resBox = document.getElementById("ingest-result");
    const logsWrap = document.getElementById("ingest-logs-wrap");
    const logsEl = document.getElementById("ingest-logs");

    const running = isRunning || snap.status === "running";
    btn.disabled = running;
    btn.textContent = running
      ? (snap.extract_now && !snap.dry_run ? "Lade & extrahiere…" : "Speise ein…")
      : "Videos einspeisen";

    renderProgressBox(progEl, snap.progress, snap.started_at, snap.finished_at, running);

    if ((snap.logs || []).length) {
      showEl(logsWrap, true);
      logsEl.textContent = snap.logs.join("\n");
      if (running) {
        logsEl.scrollTop = logsEl.scrollHeight;
      }
    }

    if (snap.status === "failed") {
      errBox.textContent = snap.error || "Einspeisung fehlgeschlagen.";
      showEl(errBox, true);
      showEl(resBox, false);
      return;
    }

    if (snap.status === "completed" && snap.result) {
      showEl(errBox, false);
      renderIngestResult(snap.result);
      showEl(resBox, true);
    }
  }

  function renderIngestResult(data) {
    const resBox = document.getElementById("ingest-result");
    const errorsHtml = (data.errors || []).length
      ? `<div class="banner err small">${data.errors.map(esc).join("<br>")}</div>`
      : `<div class="banner ok small">Verarbeitung abgeschlossen für ${(data.submitted_ids || []).length} Video(s) in Ziel-Watcher: <code>${esc((data.targets || []).join(", "))}</code>.</div>`;

    const rows = (data.items || [])
      .map((item) => {
        const cacheBadge = item.transcript_cached
          ? '<span class="badge ok">Cache-Hit</span>'
          : item.transcript_loaded
          ? '<span class="badge info">Neu geladen</span>'
          : '<span class="badge err">Fehlt</span>';
        const enq = (item.enqueued_in || []).map((w) => `<span class="badge ok">${esc(w)}</span>`).join(" ") || "—";
        const pres = (item.already_present_in || []).map((w) => `<span class="badge warn">${esc(w)}</span>`).join(" ") || "—";
        return `
          <tr>
            <td class="mono small">${esc(item.video_id)}</td>
            <td>${esc(item.title || item.video_id)}</td>
            <td>${esc(item.channel_name || "—")}</td>
            <td>${cacheBadge}</td>
            <td>${enq}</td>
            <td>${pres}</td>
            <td class="small" style="color:#fca5a5;">${esc(item.error || "")}</td>
          </tr>`;
      })
      .join("");

    let extHtml = "";
    if (data.extraction_results && data.extraction_results.results) {
      const summaryItems = Object.entries(data.extraction_results.results)
        .map(([w, step]) => {
          const m = step.metrics || {};
          const cnt = m.new_calls_extracted ?? m.new_hypotheses_extracted ?? m.new_events_extracted ?? 0;
          const reports = (step.report_files || [])
            .map((rf) => {
              const name = fileBasename(rf);
              return `<a class="btn btn-sm" href="${reportUrl(name)}" target="_blank" rel="noopener">${esc(name)}</a>`;
            })
            .join(" ");
          return `<div><strong>${WATCHER_LABELS[w] || esc(w)}:</strong> Versucht: ${m.extractions_attempted ?? 0}, Neu extrahiert: ${cnt}, Tokens: ${m.total_tokens_used ?? 0} ${reports}</div>`;
        })
        .join("");
      extHtml = `<div class="banner info small" style="margin-top:0.85rem;"><strong>Sofort-Extraktion:</strong>${summaryItems}</div>`;
    }

    resBox.innerHTML = `
      ${errorsHtml}
      <div class="table-wrap">
        <table>
          <thead><tr><th>Video-ID</th><th>Titel</th><th>Kanal</th><th>Transkript</th><th>Eingereiht in</th><th>Bereits bekannt</th><th>Fehler</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      ${extHtml}`;
  }

  // ---- Catalog Management ----

  async function loadCatalog() {
    try {
      catalogOverview = await apiFetch("/api/catalog/overview");
      renderCatalog();
    } catch (err) {
      document.getElementById("channels-table-wrap").innerHTML = `<div class="banner err">${esc(err.message)}</div>`;
    }
  }

  document.querySelectorAll(".sub-tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeCatalogWatcher = btn.dataset.watcher;
      document.querySelectorAll(".sub-tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderCatalog();
    });
  });

  document.getElementById("catalog-search").addEventListener("input", renderCatalog);
  document.getElementById("btn-refresh-catalog").addEventListener("click", loadCatalog);

  function renderCatalog() {
    if (!catalogOverview) return;
    const w = activeCatalogWatcher;
    const query = (document.getElementById("catalog-search").value || "").trim().toLowerCase();

    // Shared differences
    const diffs = catalogOverview.shared_channel_differences || [];
    const diffsBox = document.getElementById("shared-diffs-box");
    if (diffs.length) {
      const diffRows = diffs
        .map((d) => {
          const rules = Object.entries(d.rules_by_watcher || {})
            .map(([wn, r]) => `<span class="badge">${esc(wn)}: ${esc(r.mode)}${r.host_analyst_id ? ` (${esc(r.host_analyst_id)})` : ""}</span>`)
            .join(" ");
          return `<li><strong>${esc(d.name)}</strong> <span class="mono small muted">${esc(d.handle || d.channel_id)}</span> — ${rules}</li>`;
        })
        .join("");
      diffsBox.innerHTML = `
        <details style="margin-bottom:1rem;">
          <summary>Kanäle in mehreren Watchern (${diffs.length}) — Abweichende Regeln beachten</summary>
          <ul style="margin:0.5rem 0 0; padding-left:1.2rem;">${diffRows}</ul>
        </details>`;
    } else {
      diffsBox.innerHTML = "";
    }

    // Channels
    const channels = ((catalogOverview.channels_by_watcher || {})[w] || []).filter((ch) => {
      if (!query) return true;
      return [ch.id, ch.name, ch.handle, ch.channel_id, ch.host_analyst_id]
        .some((v) => String(v || "").toLowerCase().includes(query));
    });

    document.getElementById("channels-heading").textContent = `Kanäle — ${WATCHER_LABELS[w]} (${channels.length})`;
    document.getElementById("channels-hint").textContent =
      w === "country"
        ? "CountryWatcher nutzt direkt die YouTube UC-Channel-ID im Feld 'id' und benötigt keine Analystenliste."
        : "Kanäle und Host-Regeln sind strikt pro Watcher getrennt.";

    if (w === "country") {
      document.getElementById("channels-table-wrap").innerHTML = channels.length
        ? `<table>
            <thead><tr><th>UC-ID (id)</th><th>Name</th><th>Handle</th><th>Aktiv</th><th>Notizen</th><th>Aktionen</th></tr></thead>
            <tbody>${channels
              .map(
                (ch) => `<tr>
                  <td class="mono small">${esc(ch.id)}</td>
                  <td><strong>${esc(ch.name)}</strong></td>
                  <td class="mono small">${esc(ch.handle || "—")}</td>
                  <td>${ch.active !== false ? '<span class="badge ok">Aktiv</span>' : '<span class="badge warn">Inaktiv</span>'}</td>
                  <td class="small muted">${esc(ch.notes || "")}</td>
                  <td>
                    <button class="btn btn-sm btn-edit-ch" data-id="${esc(ch.id)}" type="button">Bearbeiten</button>
                    <button class="btn btn-sm btn-danger btn-del-ch" data-id="${esc(ch.id)}" type="button">Löschen</button>
                  </td>
                </tr>`
              )
              .join("")}</tbody>
          </table>`
        : '<div class="muted">Keine Kanäle gefunden.</div>';
    } else {
      document.getElementById("channels-table-wrap").innerHTML = channels.length
        ? `<table>
            <thead><tr><th>ID (Slug)</th><th>Name</th><th>Handle</th><th>UC Channel-ID</th><th>Host / Regeln</th><th>Aktionen</th></tr></thead>
            <tbody>${channels
              .map(
                (ch) => `<tr>
                  <td class="mono small">${esc(ch.id)}</td>
                  <td><strong>${esc(ch.name)}</strong></td>
                  <td class="mono small">${esc(ch.handle || "—")}</td>
                  <td class="mono small">${esc(ch.channel_id || "—")}</td>
                  <td class="small">
                    ${ch.host_analyst_id ? `<span class="badge info">Host: ${esc(ch.host_analyst_id)}</span>` : '<span class="badge">Gast/Interview</span>'}
                    ${w === "geopol" && ch.is_host_channel ? ' <span class="badge ok">is_host</span>' : ""}
                    ${w === "geopol" && ch.is_mixed_macro ? ' <span class="badge warn">mixed_macro</span>' : ""}
                  </td>
                  <td>
                    <button class="btn btn-sm btn-edit-ch" data-id="${esc(ch.id)}" type="button">Bearbeiten</button>
                    <button class="btn btn-sm btn-danger btn-del-ch" data-id="${esc(ch.id)}" type="button">Löschen</button>
                  </td>
                </tr>`
              )
              .join("")}</tbody>
          </table>`
        : '<div class="muted">Keine Kanäle gefunden.</div>';
    }

    document.querySelectorAll(".btn-edit-ch").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ch = ((catalogOverview.channels_by_watcher || {})[w] || []).find((x) => x.id === btn.dataset.id);
        if (ch) openChannelModal(ch);
      });
    });
    document.querySelectorAll(".btn-del-ch").forEach((btn) => {
      btn.addEventListener("click", () => deleteChannel(w, btn.dataset.id));
    });

    // Analysts
    const analystsCard = document.getElementById("analysts-card");
    if (w === "country") {
      showEl(analystsCard, false);
      return;
    }
    showEl(analystsCard, true);

    const analysts = ((catalogOverview.analysts_by_watcher || {})[w] || []).filter((an) => {
      if (!query) return true;
      return [an.id, an.name, an.company, ...(an.aliases || []), ...(an.host_channels || [])]
        .some((v) => String(v || "").toLowerCase().includes(query));
    });

    document.getElementById("analysts-heading").textContent = `Analysten — ${WATCHER_LABELS[w]} (${analysts.length})`;
    document.getElementById("analysts-table-wrap").innerHTML = analysts.length
      ? `<table>
          <thead><tr><th>ID</th><th>Name</th><th>Firma / Organisation</th><th>Aliases</th><th>Host-Kanäle</th><th>Aktionen</th></tr></thead>
          <tbody>${analysts
            .map(
              (an) => `<tr>
                <td class="mono small">${esc(an.id)}</td>
                <td><strong>${esc(an.name)}</strong> ${an.is_host_channel ? '<span class="badge ok">Host</span>' : ""}</td>
                <td>${esc(an.company || "—")}</td>
                <td class="small">${(an.aliases || []).map((a) => `<span class="badge">${esc(a)}</span>`).join(" ") || "—"}</td>
                <td class="small">${(an.host_channels || []).map((h) => `<span class="badge info">${esc(h)}</span>`).join(" ") || "—"}</td>
                <td>
                  <button class="btn btn-sm btn-edit-an" data-id="${esc(an.id)}" type="button">Bearbeiten</button>
                  <button class="btn btn-sm btn-danger btn-del-an" data-id="${esc(an.id)}" type="button">Löschen</button>
                </td>
              </tr>`
            )
            .join("")}</tbody>
        </table>`
      : '<div class="muted">Keine Analysten gefunden.</div>';

    document.querySelectorAll(".btn-edit-an").forEach((btn) => {
      btn.addEventListener("click", () => {
        const an = ((catalogOverview.analysts_by_watcher || {})[w] || []).find((x) => x.id === btn.dataset.id);
        if (an) openAnalystModal(an);
      });
    });
    document.querySelectorAll(".btn-del-an").forEach((btn) => {
      btn.addEventListener("click", () => deleteAnalyst(w, btn.dataset.id));
    });
  }

  // ---- Channel Modal ----

  const modalChannel = document.getElementById("modal-channel");
  document.getElementById("btn-add-channel").addEventListener("click", () => openChannelModal(null));
  document.getElementById("btn-close-channel-modal").addEventListener("click", () => modalChannel.classList.remove("open"));
  document.getElementById("btn-cancel-channel").addEventListener("click", () => modalChannel.classList.remove("open"));

  function openChannelModal(existing) {
    const w = activeCatalogWatcher;
    editingChannelOriginal = existing ? { ...existing } : null;
    document.getElementById("modal-channel-title").textContent = existing
      ? `Kanal bearbeiten (${WATCHER_LABELS[w]})`
      : `Kanal hinzufügen (${WATCHER_LABELS[w]})`;

    document.getElementById("ch-resolve-input").value = "";
    document.getElementById("ch-resolve-msg").textContent = "";
    showEl(document.getElementById("ch-form-err"), false);

    const isCountry = w === "country";
    const isGeopol = w === "geopol";

    document.getElementById("lbl-ch-id").textContent = isCountry ? "YouTube Channel-ID (UC…) *" : "ID (Slug) *";
    document.getElementById("ch-id").placeholder = isCountry ? "UC1234567890123456789012" : "z. B. beispiel_podcast";
    showEl(document.getElementById("ch-yt-id-wrap"), !isCountry);
    showEl(document.getElementById("ch-rss-wrap"), !isCountry);
    showEl(document.getElementById("ch-host-wrap"), !isCountry);
    showEl(document.getElementById("ch-geopol-flags"), isGeopol);
    showEl(document.getElementById("ch-country-fields"), isCountry);

    // Populate host analyst dropdown
    if (!isCountry) {
      const sel = document.getElementById("ch-host-analyst");
      const analysts = (catalogOverview && (catalogOverview.analysts_by_watcher || {})[w]) || [];
      sel.innerHTML = '<option value="">Kein Host (Gast-/Interview-Kanal)</option>' +
        analysts
          .slice()
          .sort((a, b) => a.name.localeCompare(b.name))
          .map((a) => `<option value="${esc(a.id)}">${esc(a.name)} (${esc(a.id)})</option>`)
          .join("");
      sel.value = existing?.host_analyst_id || "";
    }

    document.getElementById("ch-id").value = existing?.id || "";
    document.getElementById("ch-id").readOnly = Boolean(existing);
    document.getElementById("ch-name").value = existing?.name || "";
    document.getElementById("ch-handle").value = existing?.handle || "";
    document.getElementById("ch-yt-id").value = existing?.channel_id || "";
    document.getElementById("ch-rss").value = existing?.rss_url || "";
    document.getElementById("ch-is-host").checked = Boolean(existing?.is_host_channel);
    document.getElementById("ch-is-mixed").checked = Boolean(existing?.is_mixed_macro);
    document.getElementById("ch-active").checked = existing ? existing.active !== false : true;
    document.getElementById("ch-notes").value = existing?.notes || "";

    modalChannel.classList.add("open");
  }

  document.getElementById("ch-name").addEventListener("input", () => {
    if (!editingChannelOriginal && activeCatalogWatcher !== "country") {
      const idEl = document.getElementById("ch-id");
      if (!idEl.dataset.touched) {
        idEl.value = slugify(document.getElementById("ch-name").value);
      }
    }
  });
  document.getElementById("ch-id").addEventListener("input", () => {
    document.getElementById("ch-id").dataset.touched = "1";
  });

  document.getElementById("btn-resolve-channel").addEventListener("click", async () => {
    const query = document.getElementById("ch-resolve-input").value.trim();
    const msgEl = document.getElementById("ch-resolve-msg");
    const btn = document.getElementById("btn-resolve-channel");
    if (!query) {
      msgEl.textContent = "Bitte Handle, URL oder UC-ID eingeben.";
      return;
    }
    btn.disabled = true;
    msgEl.textContent = "Löse Kanal über Proxy auf…";
    try {
      const res = await apiFetch("/api/catalog/resolve-channel", {
        method: "POST",
        body: JSON.stringify({ query }),
      });
      if (activeCatalogWatcher === "country") {
        if (!editingChannelOriginal) {
          document.getElementById("ch-id").value = res.channel_id;
        }
      } else {
        document.getElementById("ch-yt-id").value = res.channel_id;
        document.getElementById("ch-rss").value = res.rss_url;
      }
      if (res.handle && !document.getElementById("ch-handle").value) {
        document.getElementById("ch-handle").value = res.handle;
      }
      msgEl.textContent = `Aufgelöst: ${res.channel_id}`;
    } catch (err) {
      msgEl.textContent = `Fehler: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("channel-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const w = activeCatalogWatcher;
    const errEl = document.getElementById("ch-form-err");
    showEl(errEl, false);

    let payload;
    if (w === "country") {
      payload = {
        id: document.getElementById("ch-id").value.trim(),
        name: document.getElementById("ch-name").value.trim(),
        handle: document.getElementById("ch-handle").value.trim(),
        active: document.getElementById("ch-active").checked,
        notes: document.getElementById("ch-notes").value.trim(),
      };
    } else {
      const ytCid = document.getElementById("ch-yt-id").value.trim() || null;
      let rss = document.getElementById("ch-rss").value.trim() || null;
      if (!rss && ytCid) {
        rss = `https://www.youtube.com/feeds/videos.xml?channel_id=${ytCid}`;
      }
      payload = {
        id: document.getElementById("ch-id").value.trim(),
        name: document.getElementById("ch-name").value.trim(),
        handle: document.getElementById("ch-handle").value.trim() || null,
        channel_id: ytCid,
        rss_url: rss,
        host_analyst_id: document.getElementById("ch-host-analyst").value || null,
      };
      if (w === "geopol") {
        payload.is_host_channel = document.getElementById("ch-is-host").checked;
        payload.is_mixed_macro = document.getElementById("ch-is-mixed").checked;
      }
    }

    try {
      await apiFetch(`/api/catalog/${w}/channels`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      modalChannel.classList.remove("open");
      delete document.getElementById("ch-id").dataset.touched;
      await loadCatalog();
      refreshStatus();
    } catch (err) {
      errEl.textContent = err.message;
      showEl(errEl, true);
    }
  });

  async function deleteChannel(watcher, channelId) {
    if (!confirm(`Kanal '${channelId}' wirklich aus '${WATCHER_LABELS[watcher]}' löschen?`)) return;
    try {
      await apiFetch(`/api/catalog/${watcher}/channels/${encodeURIComponent(channelId)}`, {
        method: "DELETE",
      });
      await loadCatalog();
      refreshStatus();
    } catch (err) {
      alert(`Löschen fehlgeschlagen: ${err.message}`);
    }
  }

  // ---- Analyst Modal ----

  const modalAnalyst = document.getElementById("modal-analyst");
  document.getElementById("btn-add-analyst").addEventListener("click", () => openAnalystModal(null));
  document.getElementById("btn-close-analyst-modal").addEventListener("click", () => modalAnalyst.classList.remove("open"));
  document.getElementById("btn-cancel-analyst").addEventListener("click", () => modalAnalyst.classList.remove("open"));

  function openAnalystModal(existing) {
    const w = activeCatalogWatcher;
    editingAnalystOriginal = existing ? { ...existing } : null;
    document.getElementById("modal-analyst-title").textContent = existing
      ? `Analyst bearbeiten (${WATCHER_LABELS[w]})`
      : `Analyst hinzufügen (${WATCHER_LABELS[w]})`;
    showEl(document.getElementById("an-form-err"), false);

    document.getElementById("an-name").value = existing?.name || "";
    document.getElementById("an-id").value = existing?.id || "";
    document.getElementById("an-id").readOnly = Boolean(existing);
    delete document.getElementById("an-id").dataset.touched;
    document.getElementById("an-company").value = existing?.company || "";
    document.getElementById("an-aliases").value = (existing?.aliases || []).join(", ");
    document.getElementById("an-host-channels").value = (existing?.host_channels || []).join(", ");
    document.getElementById("an-is-host").checked = Boolean(existing?.is_host_channel);

    modalAnalyst.classList.add("open");
  }

  document.getElementById("an-name").addEventListener("input", () => {
    if (!editingAnalystOriginal) {
      const idEl = document.getElementById("an-id");
      if (!idEl.dataset.touched) {
        idEl.value = slugify(document.getElementById("an-name").value);
      }
    }
  });
  document.getElementById("an-id").addEventListener("input", () => {
    document.getElementById("an-id").dataset.touched = "1";
  });

  document.getElementById("analyst-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const w = activeCatalogWatcher;
    const errEl = document.getElementById("an-form-err");
    showEl(errEl, false);

    const parseCsv = (val) =>
      String(val || "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);

    const payload = {
      id: document.getElementById("an-id").value.trim(),
      name: document.getElementById("an-name").value.trim(),
      company: document.getElementById("an-company").value.trim(),
      aliases: parseCsv(document.getElementById("an-aliases").value),
      host_channels: parseCsv(document.getElementById("an-host-channels").value),
      is_host_channel: document.getElementById("an-is-host").checked,
    };

    if (w === "macro" && editingAnalystOriginal) {
      if (editingAnalystOriginal.current_stance !== undefined) {
        payload.current_stance = editingAnalystOriginal.current_stance;
      }
      if (editingAnalystOriginal.stance_updated_at !== undefined) {
        payload.stance_updated_at = editingAnalystOriginal.stance_updated_at;
      }
    }

    try {
      await apiFetch(`/api/catalog/${w}/analysts`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      modalAnalyst.classList.remove("open");
      await loadCatalog();
      refreshStatus();
    } catch (err) {
      errEl.textContent = err.message;
      showEl(errEl, true);
    }
  });

  async function deleteAnalyst(watcher, analystId) {
    if (!confirm(`Analyst '${analystId}' wirklich aus '${WATCHER_LABELS[watcher]}' löschen?`)) return;
    try {
      await apiFetch(`/api/catalog/${watcher}/analysts/${encodeURIComponent(analystId)}`, {
        method: "DELETE",
      });
      await loadCatalog();
      refreshStatus();
    } catch (err) {
      alert(`Löschen fehlgeschlagen: ${err.message}`);
    }
  }

  // ---- Reports ----

  async function loadReports() {
    const grid = document.getElementById("reports-grid");
    try {
      const files = await apiFetch("/api/reports");
      grid.innerHTML = files
        .map((rf) => {
          const updated = rf.updated_ts ? new Date(rf.updated_ts * 1000).toLocaleString("de-DE") : "—";
          return `
            <div class="card" style="margin-bottom:0; background:var(--surface-2);">
              <div class="card-header">
                <h3>${esc(rf.name)}</h3>
                <span class="badge ${rf.exists ? "ok" : "warn"}">${rf.exists ? "Vorhanden" : "Fehlt"}</span>
              </div>
              <div class="muted small">Watcher: <strong>${WATCHER_LABELS[rf.watcher] || esc(rf.watcher)}</strong></div>
              <div class="muted small">Größe: ${fmtBytes(rf.size_bytes)} • Aktualisiert: ${esc(updated)}</div>
              <div style="margin-top:0.85rem;">
                ${
                  rf.exists
                    ? `<a class="btn btn-primary btn-sm" href="${reportUrl(rf.name, rf.updated_ts)}" target="_blank" rel="noopener">Im Browser öffnen</a>`
                    : '<span class="muted small">Noch kein Report generiert.</span>'
                }
              </div>
            </div>`;
        })
        .join("");
    } catch (err) {
      grid.innerHTML = `<div class="banner err">${esc(err.message)}</div>`;
    }
  }

  document.getElementById("btn-refresh-reports").addEventListener("click", loadReports);

  // ---- Sandbox Evaluation ----
  const evalForm = document.getElementById("eval-form");
  const evalInputEl = document.getElementById("eval-input");
  const evalProviderEl = document.getElementById("eval-provider");
  const evalForceEl = document.getElementById("eval-force");
  const evalSubmitBtn = document.getElementById("btn-eval-submit");
  const evalErrorEl = document.getElementById("eval-error");
  const evalProgressBox = document.getElementById("eval-progress-box");
  const evalLogsWrap = document.getElementById("eval-logs-wrap");
  const evalLogsEl = document.getElementById("eval-logs");
  const evalListEl = document.getElementById("eval-list");
  const evalBannerEl = document.getElementById("eval-action-banner");
  const evalRefreshBtn = document.getElementById("btn-refresh-evals");
  const evalClearBtn = document.getElementById("btn-clear-evals");

  function showEvalBanner(msg, type = "ok") {
    if (!evalBannerEl) return;
    evalBannerEl.className = `banner ${type}`;
    evalBannerEl.textContent = msg;
    showEl(evalBannerEl, true);
  }

  function renderEvalJob(job) {
    if (!job) {
      showEl(evalProgressBox, false);
      showEl(evalLogsWrap, false);
      if (evalSubmitBtn) evalSubmitBtn.disabled = false;
      return;
    }
    const isRunning = job.status === "running";
    if (evalSubmitBtn) evalSubmitBtn.disabled = isRunning;

    if (job.error) {
      evalErrorEl.textContent = job.error;
      showEl(evalErrorEl, true);
    } else {
      showEl(evalErrorEl, false);
    }

    renderProgressBox(evalProgressBox, job.progress, job.started_at, job.finished_at, isRunning);
    if (job.logs && job.logs.length > 0) {
      evalLogsEl.textContent = job.logs.join("\n");
      showEl(evalLogsWrap, true);
    }
  }

  function startEvalPolling() {
    if (evalPollTimer) return;
    evalPollTimer = setInterval(async () => {
      try {
        const data = await apiFetch("/api/eval/current");
        if (data.job) {
          renderEvalJob(data.job);
          if (data.job.status !== "running") {
            clearInterval(evalPollTimer);
            evalPollTimer = null;
            await loadEvaluations();
            refreshStatus();
            loadReports();
          }
        }
      } catch (_e) {
        clearInterval(evalPollTimer);
        evalPollTimer = null;
      }
    }, 700);
  }

  async function fetchCurrentEval() {
    if (!evalForm) return;
    try {
      const data = await apiFetch("/api/eval/current");
      if (data.job) {
        renderEvalJob(data.job);
        if (data.job.status === "running") {
          startEvalPolling();
        }
      }
    } catch (_e) {
      // ignore initial poll failure
    }
  }

  if (evalForm) {
    evalForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      showEl(evalErrorEl, false);
      showEl(evalBannerEl, false);

      const rawInput = (evalInputEl.value || "").trim();
      const watchers = Array.from(document.querySelectorAll(".eval-watcher:checked")).map(
        (cb) => cb.value
      );
      if (!rawInput) {
        evalErrorEl.textContent = "Bitte mindestens eine YouTube-URL oder Video-ID eingeben.";
        showEl(evalErrorEl, true);
        return;
      }
      if (watchers.length === 0) {
        evalErrorEl.textContent = "Bitte mindestens einen Watcher auswählen.";
        showEl(evalErrorEl, true);
        return;
      }

      if (evalSubmitBtn) evalSubmitBtn.disabled = true;
      try {
        const job = await apiFetch("/api/eval/run", {
          method: "POST",
          body: JSON.stringify({
            raw_input: rawInput,
            watchers,
            force_refresh: Boolean(evalForceEl && evalForceEl.checked),
            llm_provider: evalProviderEl && evalProviderEl.value ? evalProviderEl.value : null,
          }),
        });
        renderEvalJob(job);
        startEvalPolling();
      } catch (err) {
        evalErrorEl.textContent = err.message;
        showEl(evalErrorEl, true);
        if (evalSubmitBtn) evalSubmitBtn.disabled = false;
      }
    });
  }

  function fitBadgeClass(fitLabel) {
    if (fitLabel === "STRONG_FIT") return "ok";
    if (fitLabel === "PARTIAL_FIT") return "warn";
    if (fitLabel === "ERROR") return "err";
    return "";
  }

  function formatEvalRecordRow(watcher, rec) {
    if (watcher === "macro" || watcher === "geopol") {
      const stance = rec.stance ? `[${esc(rec.stance)}]` : "";
      const conf = rec.confidence !== undefined && rec.confidence !== null ? ` · Conf ${esc(rec.confidence)}` : "";
      const analyst = rec.analyst_name || rec.analyst_id || "Sprecher";
      const target = rec.asset_or_topic || rec.region_or_topic || "";
      const thesis = rec.thesis || rec.summary || rec.quote || "";
      return `<li><strong>${esc(analyst)}</strong>${target ? ` (${esc(target)})` : ""} ${stance}${conf}: ${esc(thesis)}</li>`;
    }
    if (watcher === "country") {
      const country = rec.country || rec.country_code || "";
      const cat = rec.category || rec.topic || "";
      const sentiment = rec.sentiment || rec.stance || "";
      const headline = rec.summary || rec.thesis || rec.key_takeaway || JSON.stringify(rec);
      return `<li>${country ? `<strong>${esc(country)}</strong>` : ""}${cat ? ` [${esc(cat)}]` : ""}${sentiment ? ` (${esc(sentiment)})` : ""}: ${esc(headline)}</li>`;
    }
    return `<li>${esc(JSON.stringify(rec))}</li>`;
  }

  function renderEvaluationCards(records) {
    evalRecordsCache = Array.isArray(records) ? records : [];
    if (!evalListEl) return;

    if (evalRecordsCache.length === 0) {
      evalListEl.innerHTML =
        '<div class="card muted">Noch keine Sandbox-Evaluierungen gespeichert. Starte oben eine Analyse für ein Video.</div>';
      return;
    }

    evalListEl.innerHTML = evalRecordsCache
      .map((rec, idx) => {
        const recWatchers = Array.isArray(rec.recommended_watchers) ? rec.recommended_watchers : [];
        const speakers = Array.isArray(rec.detected_speakers) ? rec.detected_speakers : [];
        const watchersMap = rec.watchers || {};

        const watcherBlocks = ["macro", "geopol", "country"]
          .filter((w) => watchersMap[w])
          .map((w) => {
            const wRes = watchersMap[w];
            const recs = Array.isArray(wRes.records) ? wRes.records : [];
            const notes = Array.isArray(wRes.notes) ? wRes.notes : [];
            const matched = Array.isArray(wRes.matched_configured_analysts)
              ? wRes.matched_configured_analysts
              : [];

            const canPromote =
              wRes.fit_label === "STRONG_FIT" ||
              wRes.fit_label === "PARTIAL_FIT" ||
              (wRes.extracted_count || 0) > 0;

            return `
              <div class="card" style="margin-top:0.65rem; background: var(--surface);">
                <div class="card-header" style="margin-bottom:0.35rem;">
                  <div>
                    <strong>${esc(WATCHER_LABELS[w] || w)}</strong>
                    <span class="badge ${fitBadgeClass(wRes.fit_label)}" style="margin-left:0.4rem;">${esc(wRes.fit_label)}</span>
                    ${wRes.channel_already_monitored ? '<span class="badge ok" style="margin-left:0.35rem;">Kanal bereits überwacht</span>' : ""}
                    ${wRes.promoted_at ? `<span class="badge info" style="margin-left:0.35rem;">Übernommen: ${esc(fmtDate(wRes.promoted_at))}</span>` : ""}
                  </div>
                  <div class="checks">
                    <span class="muted small">Ext: ${esc(wRes.extracted_count)} · Rej: ${esc(wRes.rejected_count)} · Tok: ${esc(wRes.tokens_used)}</span>
                    <button class="btn btn-sm ${canPromote ? "btn-primary" : ""} eval-promote-btn" data-idx="${idx}" data-watcher="${esc(w)}">Für ${esc(w)} übernehmen…</button>
                  </div>
                </div>
                ${matched.length ? `<div class="muted small" style="margin-top:0.3rem;">Konfigurierte Analysten: ${matched.map(esc).join(", ")}</div>` : ""}
                ${wRes.stance_summary ? `<p class="small" style="margin:0.4rem 0 0;">${esc(wRes.stance_summary)}</p>` : ""}
                ${wRes.error ? `<div class="banner err" style="margin-top:0.4rem;">${esc(wRes.error)}</div>` : ""}
                ${
                  recs.length
                    ? `<ul class="small" style="margin:0.45rem 0 0; padding-left:1.2rem;">${recs
                        .map((item) => formatEvalRecordRow(w, item))
                        .join("")}</ul>`
                    : ""
                }
                ${
                  notes.length
                    ? `<div class="muted small" style="margin-top:0.4rem;">Abgelehnt/Hinweise: ${notes.map(esc).join(" | ")}</div>`
                    : ""
                }
              </div>
            `;
          })
          .join("");

        const channelButtons = ["macro", "geopol", "country"]
          .map((w) => {
            const already = watchersMap[w] && watchersMap[w].channel_already_monitored;
            return `<button class="btn btn-sm eval-add-channel-btn" data-idx="${idx}" data-watcher="${esc(w)}" ${already ? "disabled" : ""}>+ Kanal -> ${esc(w)}</button>`;
          })
          .join("");

        const speakerButtons = speakers
          .map((sp) => {
            return `
              <span class="eval-action-group">
                <span class="badge">${esc(sp)}</span>
                <button class="btn btn-sm eval-add-analyst-btn" data-idx="${idx}" data-speaker="${esc(sp)}" data-watcher="macro">+ Analyst (macro)</button>
                <button class="btn btn-sm eval-add-analyst-btn" data-idx="${idx}" data-speaker="${esc(sp)}" data-watcher="geopol">+ Analyst (geopol)</button>
              </span>
            `;
          })
          .join("");

        return `
          <div class="eval-card">
            <div class="card-header" style="margin-bottom:0.35rem;">
              <div>
                <h3 style="margin:0 0 0.25rem;">
                  <a href="${esc(rec.url || `https://www.youtube.com/watch?v=${rec.video_id}`)}" target="_blank" rel="noopener">${esc(rec.title || rec.video_id)}</a>
                </h3>
                <div class="muted small">
                  ID: <code>${esc(rec.video_id)}</code> · Kanal: <strong>${esc(rec.channel_name || "-")}</strong>
                  ${rec.channel_handle ? `(${esc(rec.channel_handle)})` : ""}
                  ${rec.channel_id ? ` · <code>${esc(rec.channel_id)}</code>` : ""}
                  · Evaluiert: ${esc(fmtDate(rec.evaluated_at))}
                  ${rec.transcript_chars ? ` · Transkript: ${esc(rec.transcript_chars)} Zeichen` : ""}
                </div>
              </div>
              <div class="checks">
                ${
                  recWatchers.length
                    ? `<button class="btn btn-sm btn-primary eval-promote-rec-btn" data-idx="${idx}">Empfohlene (${esc(recWatchers.join(", "))}) direkt einspeisen</button>`
                    : ""
                }
                <button class="btn btn-sm btn-danger eval-delete-btn" data-video-id="${esc(rec.video_id)}">Löschen</button>
              </div>
            </div>
            ${rec.error ? `<div class="banner err" style="margin-top:0.5rem;">${esc(rec.error)}</div>` : ""}
            <div class="eval-actions-bar">
              <div class="eval-action-group">${channelButtons}</div>
              ${speakerButtons}
            </div>
            ${watcherBlocks}
          </div>
        `;
      })
      .join("");
  }

  async function loadEvaluations() {
    if (!evalListEl) return;
    try {
      const items = await apiFetch("/api/eval/list");
      renderEvaluationCards(items);
    } catch (err) {
      showEvalBanner(`Evaluierungen konnten nicht geladen werden: ${err.message}`, "err");
    }
  }

  if (evalRefreshBtn) {
    evalRefreshBtn.addEventListener("click", () => {
      showEl(evalBannerEl, false);
      loadEvaluations();
    });
  }

  if (evalClearBtn) {
    evalClearBtn.addEventListener("click", async () => {
      if (!confirm("Alle gespeicherten Sandbox-Evaluierungen wirklich löschen?")) return;
      try {
        const res = await apiFetch("/api/eval", { method: "DELETE" });
        showEvalBanner(`${res.cleared} Evaluierung(en) gelöscht.`, "ok");
        await loadEvaluations();
        loadReports();
      } catch (err) {
        showEvalBanner(err.message, "err");
      }
    });
  }

  // ---- Eval Adoption Modal (4 Modes) ----
  const adoptModal = document.getElementById("modal-eval-adopt");
  const adoptForm = document.getElementById("eval-adopt-form");
  const adoptModalTitle = document.getElementById("adopt-modal-title");
  const adoptModalSubtitle = document.getElementById("adopt-modal-subtitle");
  const adoptExistingNote = document.getElementById("adopt-existing-note");
  const adoptChannelSection = document.getElementById("adopt-channel-section");
  const adoptAnalystSection = document.getElementById("adopt-analyst-section");
  const adoptAnalystHeading = document.getElementById("adopt-analyst-heading");
  const adoptSpeakersChips = document.getElementById("adopt-speakers-chips");
  const adoptSpeakerHint = document.getElementById("adopt-speaker-hint");
  const adoptChIdLabel = document.getElementById("lbl-adopt-ch-id");
  const adoptChIdInput = document.getElementById("adopt-ch-id");
  const adoptChNameInput = document.getElementById("adopt-ch-name");
  const adoptChHandleInput = document.getElementById("adopt-ch-handle");
  const adoptChYtIdInput = document.getElementById("adopt-ch-yt-id");
  const adoptResolveBtn = document.getElementById("btn-adopt-resolve");
  const adoptResolveMsg = document.getElementById("adopt-resolve-msg");
  const adoptGeopolOpts = document.getElementById("adopt-geopol-opts");
  const adoptChMixedInput = document.getElementById("adopt-ch-mixed");
  const adoptCountryOpts = document.getElementById("adopt-country-opts");
  const adoptChActiveInput = document.getElementById("adopt-ch-active");
  const adoptChNotesInput = document.getElementById("adopt-ch-notes");
  const adoptAnIdInput = document.getElementById("adopt-an-id");
  const adoptAnNameInput = document.getElementById("adopt-an-name");
  const adoptAnCompanyInput = document.getElementById("adopt-an-company");
  const adoptAnAliasesInput = document.getElementById("adopt-an-aliases");
  const adoptIncludePromoteWrap = document.getElementById("adopt-promote-wrap");
  const adoptIncludePromoteInput = document.getElementById("adopt-include-promote");
  const adoptFormErr = document.getElementById("adopt-form-err");
  const adoptSubmitBtn = document.getElementById("btn-submit-adopt");
  const adoptCloseBtn = document.getElementById("btn-close-adopt-modal");
  const adoptCancelBtn = document.getElementById("btn-cancel-adopt");

  let adoptCtx = null;
  let adoptAnIdManuallyEdited = false;

  function cleanSpeakerName(speaker, channelName) {
    let s = (speaker || "").trim();
    if (!s) return "";
    if (channelName) {
      const chSuffix = `(${channelName.trim()})`;
      if (s.toLowerCase().endsWith(chSuffix.toLowerCase())) {
        s = s.slice(0, -chSuffix.length).trim();
      }
    }
    s = s.replace(/\s*\(manual\s*import\)\s*$/i, "").trim();
    return s;
  }

  function getSelectedAdoptMode() {
    const checked = adoptForm ? adoptForm.querySelector('input[name="adopt-mode"]:checked') : null;
    return checked ? checked.value : "single";
  }

  function setAdoptAnalystFields(name, company, customId = null, customAliases = null) {
    const cleanName = (name || "").trim();
    adoptAnNameInput.value = cleanName;
    adoptAnCompanyInput.value = (company || cleanName || "Independent").trim();
    adoptAnIdInput.value = customId || slugify(cleanName);
    const aliasesList = customAliases && customAliases.length ? customAliases : cleanName ? [cleanName] : [];
    adoptAnAliasesInput.value = aliasesList.join(", ");
    adoptAnIdManuallyEdited = Boolean(customId);
  }

  function updateAdoptModalSections() {
    if (!adoptCtx) return;
    const { watcher, rec, existingAnalyst } = adoptCtx;
    const mode = getSelectedAdoptMode();

    document.querySelectorAll(".adopt-mode-card").forEach((card) => {
      const m = card.dataset.modeCard;
      card.classList.toggle("selected", m === mode);
    });

    const showChannel = mode === "host_channel" || mode === "guest_channel";
    const showAnalyst = (mode === "host_channel" || mode === "analyst_only") && watcher !== "country";

    showEl(adoptChannelSection, showChannel);
    showEl(adoptAnalystSection, showAnalyst);
    showEl(adoptGeopolOpts, showChannel && watcher === "geopol");
    showEl(adoptCountryOpts, showChannel && watcher === "country");

    if (watcher === "country") {
      adoptChIdLabel.textContent = "YouTube Channel-ID (UC…) *";
      adoptChIdInput.readOnly = true;
      adoptChIdInput.value = adoptChYtIdInput.value.trim();
    } else {
      adoptChIdLabel.textContent = "Kanal-ID (Slug) *";
      adoptChIdInput.readOnly = false;
    }

    if (mode === "single") {
      adoptIncludePromoteInput.checked = true;
      adoptIncludePromoteInput.disabled = true;
      adoptIncludePromoteWrap.style.opacity = "0.7";
    } else {
      adoptIncludePromoteInput.disabled = false;
      adoptIncludePromoteWrap.style.opacity = "1";
    }

    if (mode === "host_channel") {
      adoptAnalystHeading.textContent = "Verknüpfter Host-Analyst (is_host_channel: true)";
    } else if (mode === "analyst_only") {
      adoptAnalystHeading.textContent = "Analyst-Konfiguration (is_host_channel: false)";
    }

    const wRes = (rec.watchers && rec.watchers[watcher]) || {};
    const hasRecords = (wRes.extracted_count || 0) > 0;
    if (mode !== "single" && !hasRecords && wRes.fit_label === "ERROR") {
      adoptIncludePromoteInput.checked = false;
    }

    if (existingAnalyst && mode === "host_channel" && !adoptCtx.analystPopulatedForMode) {
      setAdoptAnalystFields(
        existingAnalyst.name,
        existingAnalyst.company,
        existingAnalyst.id,
        existingAnalyst.aliases
      );
      adoptCtx.analystPopulatedForMode = mode;
    }
  }

  async function openAdoptModal(
    rec,
    watcher,
    defaultMode = "single",
    defaultIncludePromote = true,
    preselectSpeaker = null
  ) {
    if (!adoptModal) return;
    showEl(adoptFormErr, false);
    adoptResolveMsg.textContent = "";
    adoptAnIdManuallyEdited = false;

    if (!catalogOverview) {
      try {
        catalogOverview = await apiFetch("/api/catalog");
      } catch (_e) {
        catalogOverview = { channels_by_watcher: {}, analysts_by_watcher: {} };
      }
    }

    const existingChannels = (catalogOverview.channels_by_watcher && catalogOverview.channels_by_watcher[watcher]) || [];
    const existingAnalysts = (catalogOverview.analysts_by_watcher && catalogOverview.analysts_by_watcher[watcher]) || [];

    const existingCh = existingChannels.find(
      (c) =>
        (rec.channel_id && (c.channel_id === rec.channel_id || c.id === rec.channel_id)) ||
        (rec.channel_name && (c.name || "").toLowerCase() === rec.channel_name.toLowerCase())
    );
    const existingAnByHost =
      existingCh && existingCh.host_analyst_id
        ? existingAnalysts.find((a) => a.id === existingCh.host_analyst_id)
        : null;

    let effectiveMode = defaultMode;
    if (watcher === "country" && (effectiveMode === "guest_channel" || effectiveMode === "analyst_only")) {
      effectiveMode = "host_channel";
    }

    adoptCtx = {
      rec,
      watcher,
      existingChannel: existingCh || null,
      existingAnalyst: existingAnByHost || null,
      analystPopulatedForMode: null,
      preselectSpeaker,
    };

    adoptModalTitle.textContent = `Übernahme für ${WATCHER_LABELS[watcher] || watcher}`;
    adoptModalSubtitle.textContent = `${rec.title || rec.video_id} (${rec.video_id}) · Kanal: ${rec.channel_name || "-"}`;

    // Configure watcher-specific mode availability
    const isCountry = watcher === "country";
    const descHost = document.getElementById("adopt-desc-host");
    if (descHost) {
      descHost.innerHTML = isCountry
        ? "Aktiviert den Kanal mit <code>UC…</code>-ID im CountryWatcher → künftig wird jede neue Folge ausgewertet."
        : "Legt verknüpften Host-Analysten (<code>is_host_channel: true</code>) + Kanal (<code>host_analyst_id</code>) an → künftig wird jede Folge ausgewertet.";
    }
    ["guest_channel", "analyst_only"].forEach((m) => {
      const card = adoptForm.querySelector(`[data-mode-card="${m}"]`);
      const radio = adoptForm.querySelector(`input[name="adopt-mode"][value="${m}"]`);
      if (card && radio) {
        radio.disabled = isCountry;
        card.classList.toggle("disabled", isCountry);
      }
    });

    const targetRadio = adoptForm.querySelector(`input[name="adopt-mode"][value="${effectiveMode}"]`);
    if (targetRadio) targetRadio.checked = true;
    adoptIncludePromoteInput.checked = Boolean(defaultIncludePromote);

    // Pre-fill channel fields
    const cleanHandle = (rec.channel_handle || "").replace(/^@/, "").trim();
    const defaultSlug =
      (existingCh && existingCh.id) ||
      (cleanHandle ? slugify(cleanHandle) : slugify(rec.channel_name || "")) ||
      rec.video_id.toLowerCase();

    adoptChYtIdInput.value = (existingCh && (existingCh.channel_id || existingCh.id)) || rec.channel_id || "";
    adoptChIdInput.value = isCountry ? adoptChYtIdInput.value : defaultSlug;
    adoptChNameInput.value = (existingCh && existingCh.name) || rec.channel_name || defaultSlug;
    adoptChHandleInput.value = (existingCh && existingCh.handle) || rec.channel_handle || "";
    adoptChMixedInput.checked = Boolean(existingCh && existingCh.is_mixed_macro);
    adoptChActiveInput.checked = existingCh ? Boolean(existingCh.active !== false) : true;
    adoptChNotesInput.value = (existingCh && existingCh.notes) || `Aus Sandbox-Eval (${rec.video_id})`;

    // Existing catalog notice
    if (existingCh) {
      const hostInfo = existingCh.host_analyst_id ? ` (Host-Analyst: ${existingCh.host_analyst_id})` : "";
      adoptExistingNote.textContent = `Hinweis: Kanal "${existingCh.name}" (${existingCh.id}) existiert bereits im Katalog von ${watcher}${hostInfo} und wird bei Kanal-Übernahme aktualisiert.`;
      showEl(adoptExistingNote, true);
    } else {
      showEl(adoptExistingNote, false);
    }

    // Speaker chips & initial analyst defaults
    const speakers = Array.isArray(rec.detected_speakers) ? rec.detected_speakers : [];
    const cleanedSpeakers = Array.from(
      new Set(speakers.map((sp) => cleanSpeakerName(sp, rec.channel_name)).filter(Boolean))
    );
    if (cleanedSpeakers.length > 0 && !isCountry) {
      adoptSpeakersChips.innerHTML =
        '<span class="muted small">Erkannte Sprecher:</span> ' +
        cleanedSpeakers
          .map(
            (sp) =>
              `<button type="button" class="btn btn-sm adopt-speaker-chip" data-speaker="${esc(sp)}">${esc(sp)}</button>`
          )
          .join("");
      showEl(adoptSpeakersChips, true);
    } else {
      adoptSpeakersChips.innerHTML = "";
      showEl(adoptSpeakersChips, false);
    }

    const hostFallbackName = (rec.channel_name || cleanedSpeakers[0] || rec.video_id).trim();
    const guestFallbackName = preselectSpeaker
      ? cleanSpeakerName(preselectSpeaker, rec.channel_name)
      : cleanedSpeakers[0] || hostFallbackName;

    if (effectiveMode === "analyst_only") {
      const matchedExisting = existingAnalysts.find(
        (a) => a.id === slugify(guestFallbackName) || (a.name || "").toLowerCase() === guestFallbackName.toLowerCase()
      );
      if (matchedExisting) {
        setAdoptAnalystFields(
          matchedExisting.name,
          matchedExisting.company,
          matchedExisting.id,
          matchedExisting.aliases
        );
      } else {
        setAdoptAnalystFields(guestFallbackName, rec.channel_name || "Independent");
      }
      const looksLikeChannel =
        rec.channel_name && guestFallbackName.toLowerCase() === rec.channel_name.toLowerCase();
      if (looksLikeChannel) {
        adoptSpeakerHint.textContent =
          "Hinweis: Im Video wurde kein separater Gastname erkannt – bitte bei Bedarf den Namen der Person eintragen.";
        showEl(adoptSpeakerHint, true);
      } else {
        showEl(adoptSpeakerHint, false);
      }
    } else {
      showEl(adoptSpeakerHint, false);
      if (existingAnByHost) {
        setAdoptAnalystFields(
          existingAnByHost.name,
          existingAnByHost.company,
          existingAnByHost.id,
          existingAnByHost.aliases
        );
      } else {
        setAdoptAnalystFields(hostFallbackName, rec.channel_name || hostFallbackName);
      }
    }

    updateAdoptModalSections();
    adoptModal.classList.add("open");
  }

  function closeAdoptModal() {
    if (adoptModal) adoptModal.classList.remove("open");
    adoptCtx = null;
  }

  if (adoptCloseBtn) adoptCloseBtn.addEventListener("click", closeAdoptModal);
  if (adoptCancelBtn) adoptCancelBtn.addEventListener("click", closeAdoptModal);

  if (adoptAnNameInput) {
    adoptAnNameInput.addEventListener("input", () => {
      if (!adoptAnIdManuallyEdited) {
        adoptAnIdInput.value = slugify(adoptAnNameInput.value);
      }
    });
  }
  if (adoptAnIdInput) {
    adoptAnIdInput.addEventListener("input", () => {
      adoptAnIdManuallyEdited = true;
    });
  }
  if (adoptChYtIdInput) {
    adoptChYtIdInput.addEventListener("input", () => {
      if (adoptCtx && adoptCtx.watcher === "country") {
        adoptChIdInput.value = adoptChYtIdInput.value.trim();
      }
    });
  }

  if (adoptForm) {
    adoptForm.addEventListener("change", (ev) => {
      const target = ev.target;
      if (!(target instanceof HTMLInputElement)) return;
      if (target.name === "adopt-mode" && adoptCtx) {
        const mode = target.value;
        const { rec, existingAnalyst } = adoptCtx;
        const speakers = Array.isArray(rec.detected_speakers) ? rec.detected_speakers : [];
        const cleanedSpeakers = speakers
          .map((sp) => cleanSpeakerName(sp, rec.channel_name))
          .filter(Boolean);
        if (mode === "host_channel") {
          showEl(adoptSpeakerHint, false);
          if (existingAnalyst) {
            setAdoptAnalystFields(
              existingAnalyst.name,
              existingAnalyst.company,
              existingAnalyst.id,
              existingAnalyst.aliases
            );
          } else {
            const hName = (rec.channel_name || cleanedSpeakers[0] || rec.video_id).trim();
            setAdoptAnalystFields(hName, rec.channel_name || hName);
          }
        } else if (mode === "analyst_only") {
          const gName = cleanedSpeakers[0] || rec.channel_name || "";
          setAdoptAnalystFields(gName, rec.channel_name || "Independent");
          const looksLikeChannel =
            rec.channel_name && gName.toLowerCase() === rec.channel_name.toLowerCase();
          if (looksLikeChannel) {
            adoptSpeakerHint.textContent =
              "Hinweis: Im Video wurde kein separater Gastname erkannt – bitte bei Bedarf den Namen der Person eintragen.";
            showEl(adoptSpeakerHint, true);
          } else {
            showEl(adoptSpeakerHint, false);
          }
        }
        updateAdoptModalSections();
      }
    });

    adoptForm.addEventListener("click", (ev) => {
      const target = ev.target;
      if (!(target instanceof HTMLElement)) return;
      const chip = target.closest(".adopt-speaker-chip");
      if (chip && adoptCtx) {
        const sp = chip.dataset.speaker || "";
        const mode = getSelectedAdoptMode();
        const company =
          mode === "host_channel"
            ? adoptCtx.rec.channel_name || sp
            : adoptCtx.rec.channel_name || "Independent";
        setAdoptAnalystFields(sp, company);
        showEl(adoptSpeakerHint, false);
      }
    });

    adoptForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (!adoptCtx) return;
      showEl(adoptFormErr, false);

      const { rec, watcher } = adoptCtx;
      const mode = getSelectedAdoptMode();
      const includePromote = mode === "single" ? true : Boolean(adoptIncludePromoteInput.checked);

      let channelPayload = null;
      if (mode === "host_channel" || mode === "guest_channel") {
        const ytCid = adoptChYtIdInput.value.trim();
        const chName = adoptChNameInput.value.trim();
        const chHandle = adoptChHandleInput.value.trim();
        if (watcher === "country") {
          const ucId = ytCid || adoptChIdInput.value.trim();
          if (!ucId.startsWith("UC")) {
            adoptFormErr.textContent =
              "CountryWatcher benötigt eine gültige YouTube Channel-ID (beginnend mit UC…).";
            showEl(adoptFormErr, true);
            return;
          }
          channelPayload = {
            id: ucId,
            channel_id: ucId,
            name: chName || ucId,
            handle: chHandle,
            active: Boolean(adoptChActiveInput.checked),
            notes: adoptChNotesInput.value.trim(),
          };
        } else {
          const slugId = adoptChIdInput.value.trim();
          if (!slugId || !chName) {
            adoptFormErr.textContent = "Bitte Kanal-ID (Slug) und Kanal-Name ausfüllen.";
            showEl(adoptFormErr, true);
            return;
          }
          channelPayload = {
            id: slugId,
            name: chName,
            handle: chHandle,
            channel_id: ytCid,
            rss_url: ytCid.startsWith("UC")
              ? `https://www.youtube.com/feeds/videos.xml?channel_id=${ytCid}`
              : "",
            is_mixed_macro: watcher === "geopol" ? Boolean(adoptChMixedInput.checked) : false,
          };
        }
      }

      let analystPayload = null;
      if ((mode === "host_channel" || mode === "analyst_only") && watcher !== "country") {
        const anId = adoptAnIdInput.value.trim();
        const anName = adoptAnNameInput.value.trim();
        if (!anId || !anName) {
          adoptFormErr.textContent = "Bitte Analyst-ID (Slug) und Analyst-Name ausfüllen.";
          showEl(adoptFormErr, true);
          return;
        }
        const aliases = adoptAnAliasesInput.value
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        analystPayload = {
          id: anId,
          name: anName,
          company: adoptAnCompanyInput.value.trim() || anName,
          aliases,
          host_channels: [],
        };
      }

      adoptSubmitBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/eval/${encodeURIComponent(rec.video_id)}/adopt`, {
          method: "POST",
          body: JSON.stringify({
            watcher,
            mode,
            include_promote: includePromote,
            channel: channelPayload,
            analyst: analystPayload,
          }),
        });
        catalogOverview = null;
        closeAdoptModal();

        const parts = [];
        if (res.analyst) parts.push(`Analyst "${res.analyst.id}"`);
        if (res.channel) parts.push(`Kanal "${res.channel.id}"`);
        if (res.promote && res.promote.records_promoted) {
          const cnt = res.promote.records_promoted[watcher] ?? 0;
          parts.push(`${cnt} Record(s) in Produktion`);
        } else if (res.promote) {
          parts.push("Video als Einzel-Ingestion übernommen");
        }
        showEvalBanner(`Übernahme (${mode}) für ${watcher} erfolgreich: ${parts.join(" · ")}.`, "ok");
        await loadEvaluations();
        refreshStatus();
        loadReports();
      } catch (err) {
        adoptFormErr.textContent = err.message;
        showEl(adoptFormErr, true);
      } finally {
        adoptSubmitBtn.disabled = false;
      }
    });
  }

  if (adoptResolveBtn) {
    adoptResolveBtn.addEventListener("click", async () => {
      if (!adoptCtx) return;
      const query =
        adoptChHandleInput.value.trim() ||
        adoptChYtIdInput.value.trim() ||
        adoptCtx.rec.url ||
        adoptChNameInput.value.trim();
      if (!query) {
        adoptResolveMsg.textContent = "Bitte @Handle oder Channel-ID eingeben.";
        return;
      }
      adoptResolveBtn.disabled = true;
      adoptResolveMsg.textContent = "Löse Kanal über Proxy auf…";
      try {
        const info = await apiFetch("/api/catalog/resolve", {
          method: "POST",
          body: JSON.stringify({ input: query }),
        });
        if (info.channel_id) {
          adoptChYtIdInput.value = info.channel_id;
          if (adoptCtx.watcher === "country") {
            adoptChIdInput.value = info.channel_id;
          }
        }
        if (info.handle && !adoptChHandleInput.value.trim()) {
          adoptChHandleInput.value = info.handle;
        }
        if (info.name && !adoptChNameInput.value.trim()) {
          adoptChNameInput.value = info.name;
        }
        adoptResolveMsg.textContent = `Aufgelöst: ${info.channel_id || "-"} (${info.rss_url || ""})`;
      } catch (err) {
        adoptResolveMsg.textContent = `Auflösung fehlgeschlagen: ${err.message}`;
      } finally {
        adoptResolveBtn.disabled = false;
      }
    });
  }

  if (evalListEl) {
    evalListEl.addEventListener("click", async (ev) => {
      const target = ev.target;
      if (!(target instanceof HTMLElement)) return;

      const promoteBtn = target.closest(".eval-promote-btn");
      if (promoteBtn) {
        const idx = Number(promoteBtn.dataset.idx);
        const watcher = promoteBtn.dataset.watcher;
        const rec = evalRecordsCache[idx];
        if (!rec || !watcher) return;
        const wRes = (rec.watchers && rec.watchers[watcher]) || {};
        const defaultMode = wRes.channel_already_monitored ? "single" : "host_channel";
        openAdoptModal(rec, watcher, defaultMode, true, null);
        return;
      }

      const promoteRecBtn = target.closest(".eval-promote-rec-btn");
      if (promoteRecBtn) {
        const idx = Number(promoteRecBtn.dataset.idx);
        const rec = evalRecordsCache[idx];
        if (!rec) return;
        try {
          const res = await apiFetch(`/api/eval/${encodeURIComponent(rec.video_id)}/promote`, {
            method: "POST",
            body: JSON.stringify({ watchers: null }),
          });
          showEvalBanner(
            `Empfohlene Watcher direkt eingespeist (${res.promoted_watchers.join(", ")}): ${JSON.stringify(res.records_promoted)}.`,
            "ok"
          );
          await loadEvaluations();
          refreshStatus();
          loadReports();
        } catch (err) {
          showEvalBanner(err.message, "err");
        }
        return;
      }

      const addChannelBtn = target.closest(".eval-add-channel-btn");
      if (addChannelBtn) {
        const idx = Number(addChannelBtn.dataset.idx);
        const watcher = addChannelBtn.dataset.watcher;
        const rec = evalRecordsCache[idx];
        if (!rec || !watcher) return;
        openAdoptModal(rec, watcher, "host_channel", false, null);
        return;
      }

      const addAnalystBtn = target.closest(".eval-add-analyst-btn");
      if (addAnalystBtn) {
        const idx = Number(addAnalystBtn.dataset.idx);
        const watcher = addAnalystBtn.dataset.watcher;
        const speaker = addAnalystBtn.dataset.speaker;
        const rec = evalRecordsCache[idx];
        if (!rec || !watcher || !speaker) return;
        openAdoptModal(rec, watcher, "analyst_only", false, speaker);
        return;
      }

      const deleteBtn = target.closest(".eval-delete-btn");
      if (deleteBtn) {
        const videoId = deleteBtn.dataset.videoId;
        if (!videoId) return;
        try {
          await apiFetch(`/api/eval/${encodeURIComponent(videoId)}`, { method: "DELETE" });
          showEvalBanner(`Evaluierung für ${videoId} gelöscht.`, "ok");
          await loadEvaluations();
          loadReports();
        } catch (err) {
          showEvalBanner(err.message, "err");
        }
      }
    });
  }

  // ---- Persistent Diagnostic Log Viewer ----
  const diagLogBtn = document.getElementById("btn-refresh-diag-logs");
  const diagLogBox = document.getElementById("diag-log-box");
  const diagLogPath = document.getElementById("diag-log-path");
  const diagLogDetails = document.getElementById("diag-log-details");

  async function loadDiagLogs() {
    if (!diagLogBox) return;
    try {
      const data = await apiFetch("/api/logs?lines=250");
      if (diagLogPath && data.log_file) {
        diagLogPath.innerHTML = `Datei: <code>${esc(data.log_file)}</code> (${esc(data.line_count)} Zeilen)`;
      }
      diagLogBox.textContent =
        data.lines && data.lines.length > 0
          ? data.lines.join("\n")
          : "Noch keine Einträge im Diagnose-Log.";
    } catch (err) {
      diagLogBox.textContent = `Fehler beim Laden des Diagnose-Logs: ${err.message}`;
    }
  }

  if (diagLogBtn) {
    diagLogBtn.addEventListener("click", () => {
      if (diagLogDetails) diagLogDetails.open = true;
      loadDiagLogs();
    });
  }

  const evalReportLink = document.getElementById("btn-open-eval-report");
  if (evalReportLink) {
    evalReportLink.addEventListener("click", () => {
      evalReportLink.href = reportUrl("eval_preview.html");
    });
  }

  // ---- 7-Day Cross-Watcher Briefings ----
  const briefingForm = document.getElementById("briefing-form");
  const briefingScopeEl = document.getElementById("briefing-scope");
  const briefingFilterEl = document.getElementById("briefing-target-filter");
  const briefingTargetEl = document.getElementById("briefing-target");
  const briefingDaysEl = document.getElementById("briefing-days");
  const briefingLangEl = document.getElementById("briefing-language");
  const briefingProviderEl = document.getElementById("briefing-provider");
  const briefingSubmitBtn = document.getElementById("btn-briefing-submit");
  const briefingRefreshTargetsBtn = document.getElementById("btn-refresh-briefing-targets");
  const briefingErrEl = document.getElementById("briefing-error");
  const briefingProgressBox = document.getElementById("briefing-progress-box");
  const briefingLogsWrap = document.getElementById("briefing-logs-wrap");
  const briefingLogsEl = document.getElementById("briefing-logs");
  const briefingResultCard = document.getElementById("briefing-result-card");
  const briefingResTitle = document.getElementById("briefing-res-title");
  const briefingResMeta = document.getElementById("briefing-res-meta");
  const briefingResKpis = document.getElementById("briefing-res-kpis");
  const briefingPreviewBox = document.getElementById("briefing-preview-box");
  const briefingRawBox = document.getElementById("briefing-raw-box");
  const briefingCopyBtn = document.getElementById("btn-briefing-copy");
  const briefingCopyBanner = document.getElementById("briefing-copy-banner");
  const briefingDownloadLink = document.getElementById("btn-briefing-download");
  const briefingViewPreviewBtn = document.getElementById("btn-briefing-view-preview");
  const briefingViewRawBtn = document.getElementById("btn-briefing-view-raw");
  const briefingRefreshListBtn = document.getElementById("btn-refresh-briefings");
  const briefingHistoryBanner = document.getElementById("briefing-history-banner");
  const briefingHistoryList = document.getElementById("briefing-history-list");

  function renderSafeInlineMarkdown(escapedLine) {
    let htmlLine = escapedLine.replace(
      /\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,
      (_m, label, url) => `<a href="${url}" target="_blank" rel="noopener">${label}</a>`
    );
    htmlLine = htmlLine.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    htmlLine = htmlLine.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    htmlLine = htmlLine.replace(/`([^`]+)`/g, "<code>$1</code>");
    return htmlLine;
  }

  function renderSafeMarkdown(mdText) {
    const lines = String(mdText || "").split(/\r?\n/);
    const parts = [];
    let inList = false;

    const closeList = () => {
      if (inList) {
        parts.push("</ul>");
        inList = false;
      }
    };

    for (const rawLine of lines) {
      const trimmed = rawLine.trim();
      if (!trimmed) {
        closeList();
        continue;
      }
      if (trimmed.startsWith("### ")) {
        closeList();
        parts.push(`<h3>${renderSafeInlineMarkdown(esc(trimmed.slice(4)))}</h3>`);
      } else if (trimmed.startsWith("## ")) {
        closeList();
        parts.push(`<h2>${renderSafeInlineMarkdown(esc(trimmed.slice(3)))}</h2>`);
      } else if (trimmed.startsWith("# ")) {
        closeList();
        parts.push(`<h1>${renderSafeInlineMarkdown(esc(trimmed.slice(2)))}</h1>`);
      } else if (/^[-*]\s+/.test(trimmed)) {
        if (!inList) {
          parts.push("<ul>");
          inList = true;
        }
        parts.push(`<li>${renderSafeInlineMarkdown(esc(trimmed.replace(/^[-*]\s+/, "")))}</li>`);
      } else {
        closeList();
        parts.push(`<p>${renderSafeInlineMarkdown(esc(trimmed))}</p>`);
      }
    }
    closeList();
    return parts.join("\n");
  }

  function renderBriefingTargetOptions() {
    if (!briefingTargetEl) return;
    const scope = briefingScopeEl ? briefingScopeEl.value : "country";
    const filter = (briefingFilterEl ? briefingFilterEl.value : "").trim().toLowerCase();
    const prevValue = briefingTargetEl.value;

    const items =
      briefingTargetsCache && scope === "region"
        ? briefingTargetsCache.regions || []
        : (briefingTargetsCache && briefingTargetsCache.countries) || [];

    const filtered = items.filter((item) => {
      if (!filter) return true;
      const hay = `${item.name || ""} ${item.iso || ""} ${item.region || ""} ${item.id || ""}`.toLowerCase();
      return hay.includes(filter);
    });

    if (filtered.length === 0) {
      briefingTargetEl.innerHTML = '<option value="">Keine passenden Einträge</option>';
      return;
    }

    briefingTargetEl.innerHTML = filtered
      .map((item) => {
        const val = item.name;
        const cnt = item.items_7d ?? 0;
        const detail =
          scope === "region"
            ? `${cnt} Treffer (GeoPol: ${item.geopol_count ?? 0}, Country: ${item.country_count ?? 0})`
            : `${cnt} Treffer · ${item.region || ""}`;
        return `<option value="${esc(val)}">${esc(item.name)}${item.iso ? ` [${esc(item.iso)}]` : ""} — ${esc(detail)}</option>`;
      })
      .join("");

    if (prevValue && filtered.some((it) => it.name === prevValue)) {
      briefingTargetEl.value = prevValue;
    }
  }

  async function loadBriefingTargets() {
    if (!briefingTargetEl) return;
    const days = briefingDaysEl ? Number(briefingDaysEl.value || 7) : 7;
    try {
      briefingTargetsCache = await apiFetch(`/api/briefings/targets?days=${encodeURIComponent(days)}`);
      renderBriefingTargetOptions();
    } catch (err) {
      if (briefingErrEl) {
        briefingErrEl.textContent = `Targets konnten nicht geladen werden: ${err.message}`;
        showEl(briefingErrEl, true);
      }
    }
  }

  function setBriefingViewMode(mode) {
    const isRaw = mode === "raw";
    showEl(briefingPreviewBox, !isRaw);
    showEl(briefingRawBox, isRaw);
    if (briefingViewPreviewBtn) briefingViewPreviewBtn.classList.toggle("btn-primary", !isRaw);
    if (briefingViewRawBtn) briefingViewRawBtn.classList.toggle("btn-primary", isRaw);
  }

  function renderBriefingResult(res) {
    if (!res || !briefingResultCard) return;
    currentBriefingResult = res;
    showEl(briefingCopyBanner, false);

    briefingResTitle.textContent = `${res.target} — ${res.days}-Tage-Briefing (${(res.language || "en").toUpperCase()})`;
    briefingResMeta.textContent = `ID: ${res.briefing_id} · Scope: ${res.scope} · Zeitraum: ${res.window_start} bis ${res.window_end} · Erstellt: ${fmtDate(res.generated_at)}`;

    const c = res.counts || {};
    briefingResKpis.innerHTML = `
      <div class="kpi"><div class="label">GeoPol-Hypothesen</div><div class="value">${esc(c.geopol_hypotheses ?? 0)}</div></div>
      <div class="kpi"><div class="label">Country-Events</div><div class="value">${esc(c.country_events ?? 0)}</div></div>
      <div class="kpi"><div class="label">Macro (direkt)</div><div class="value">${esc(c.macro_calls_direct ?? 0)}</div></div>
      <div class="kpi"><div class="label">Macro (global)</div><div class="value">${esc(c.macro_calls_global ?? 0)}</div></div>
      <div class="kpi"><div class="label">Quellen (zitiert)</div><div class="value">${esc((res.references || []).length)}</div></div>
      <div class="kpi"><div class="label">Tokens</div><div class="value">${esc(res.tokens_used ?? 0)}</div></div>
    `;

    briefingPreviewBox.innerHTML = renderSafeMarkdown(res.full_markdown || "");
    briefingRawBox.textContent = res.full_markdown || "";
    if (briefingDownloadLink && res.briefing_id) {
      briefingDownloadLink.href = `/api/briefings/${encodeURIComponent(res.briefing_id)}/markdown`;
    }
    showEl(briefingResultCard, true);
  }

  function renderBriefingJob(job) {
    if (!job) {
      showEl(briefingProgressBox, false);
      showEl(briefingLogsWrap, false);
      if (briefingSubmitBtn) briefingSubmitBtn.disabled = false;
      return;
    }
    const isRunning = job.status === "running";
    if (briefingSubmitBtn) briefingSubmitBtn.disabled = isRunning;

    if (job.error) {
      briefingErrEl.textContent = job.error;
      showEl(briefingErrEl, true);
    } else {
      showEl(briefingErrEl, false);
    }

    renderProgressBox(briefingProgressBox, job.progress, job.started_at, job.finished_at, isRunning);
    if (job.logs && job.logs.length > 0) {
      briefingLogsEl.textContent = job.logs.join("\n");
      showEl(briefingLogsWrap, true);
    }
    if (job.status === "completed" && job.result) {
      renderBriefingResult(job.result);
    }
  }

  function startBriefingPolling() {
    if (briefingPollTimer) return;
    briefingPollTimer = setInterval(async () => {
      try {
        const data = await apiFetch("/api/briefings/current");
        if (data.job) {
          renderBriefingJob(data.job);
          if (data.job.status !== "running") {
            clearInterval(briefingPollTimer);
            briefingPollTimer = null;
            await loadBriefingsList();
            refreshStatus();
          }
        }
      } catch (_e) {
        clearInterval(briefingPollTimer);
        briefingPollTimer = null;
      }
    }, 700);
  }

  async function fetchCurrentBriefing() {
    if (!briefingForm) return;
    try {
      const data = await apiFetch("/api/briefings/current");
      if (data.job) {
        renderBriefingJob(data.job);
        if (data.job.status === "running") {
          startBriefingPolling();
        }
      }
    } catch (_e) {
      // ignore initial poll failure
    }
  }

  async function loadBriefingsList() {
    if (!briefingHistoryList) return;
    try {
      const items = await apiFetch("/api/briefings/list");
      if (!items || items.length === 0) {
        briefingHistoryList.innerHTML =
          '<div class="muted small">Noch keine gespeicherten Briefings unter <code>data/briefings/</code>.</div>';
        return;
      }
      briefingHistoryList.innerHTML = items
        .map(
          (b) => `
          <div class="eval-card" style="margin-bottom:0.65rem; padding:0.75rem 0.9rem;">
            <div class="card-header" style="margin-bottom:0;">
              <div>
                <strong>${esc(b.target)}</strong>
                <span class="badge info" style="margin-left:0.35rem;">${esc(b.scope)}</span>
                <span class="badge" style="margin-left:0.25rem;">${esc((b.language || "en").toUpperCase())} · ${esc(b.days)}d</span>
                <div class="muted small" style="margin-top:0.25rem;">
                  ID: <code>${esc(b.briefing_id)}</code> · Erstellt: ${esc(fmtDate(b.generated_at))} · Tokens: ${esc(b.tokens_used ?? 0)}
                </div>
              </div>
              <div class="checks">
                <button class="btn btn-sm btn-primary briefing-open-btn" data-id="${esc(b.briefing_id)}" type="button">Anzeigen</button>
                <a class="btn btn-sm" href="/api/briefings/${encodeURIComponent(b.briefing_id)}/markdown">Als .md</a>
                <button class="btn btn-sm btn-danger briefing-delete-btn" data-id="${esc(b.briefing_id)}" type="button">Löschen</button>
              </div>
            </div>
          </div>`
        )
        .join("");
    } catch (err) {
      if (briefingHistoryBanner) {
        briefingHistoryBanner.className = "banner err";
        briefingHistoryBanner.textContent = `Gespeicherte Briefings konnten nicht geladen werden: ${err.message}`;
        showEl(briefingHistoryBanner, true);
      }
    }
  }

  if (briefingScopeEl) {
    briefingScopeEl.addEventListener("change", renderBriefingTargetOptions);
  }
  if (briefingFilterEl) {
    briefingFilterEl.addEventListener("input", renderBriefingTargetOptions);
  }
  if (briefingDaysEl) {
    briefingDaysEl.addEventListener("change", loadBriefingTargets);
  }
  if (briefingRefreshTargetsBtn) {
    briefingRefreshTargetsBtn.addEventListener("click", loadBriefingTargets);
  }
  if (briefingRefreshListBtn) {
    briefingRefreshListBtn.addEventListener("click", () => {
      showEl(briefingHistoryBanner, false);
      loadBriefingsList();
    });
  }
  if (briefingViewPreviewBtn) {
    briefingViewPreviewBtn.addEventListener("click", () => setBriefingViewMode("preview"));
  }
  if (briefingViewRawBtn) {
    briefingViewRawBtn.addEventListener("click", () => setBriefingViewMode("raw"));
  }
  if (briefingCopyBtn) {
    briefingCopyBtn.addEventListener("click", async () => {
      if (!currentBriefingResult || !currentBriefingResult.full_markdown) return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(currentBriefingResult.full_markdown);
        } else {
          const ta = document.createElement("textarea");
          ta.value = currentBriefingResult.full_markdown;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy");
          document.body.removeChild(ta);
        }
        briefingCopyBanner.className = "banner ok";
        briefingCopyBanner.textContent = "Markdown für Substack in die Zwischenablage kopiert.";
        showEl(briefingCopyBanner, true);
      } catch (err) {
        briefingCopyBanner.className = "banner err";
        briefingCopyBanner.textContent = `Kopieren fehlgeschlagen: ${err.message}`;
        showEl(briefingCopyBanner, true);
      }
    });
  }

  if (briefingForm) {
    briefingForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      showEl(briefingErrEl, false);
      showEl(briefingHistoryBanner, false);

      const scope = briefingScopeEl ? briefingScopeEl.value : "country";
      const target = (briefingTargetEl ? briefingTargetEl.value : "").trim();
      const days = briefingDaysEl ? Number(briefingDaysEl.value || 7) : 7;
      const language = briefingLangEl ? briefingLangEl.value : "en";
      const llmProvider = briefingProviderEl && briefingProviderEl.value ? briefingProviderEl.value : null;

      if (!target) {
        briefingErrEl.textContent = "Bitte ein Land oder eine Region auswählen.";
        showEl(briefingErrEl, true);
        return;
      }

      if (briefingSubmitBtn) briefingSubmitBtn.disabled = true;
      try {
        const job = await apiFetch("/api/briefings/generate", {
          method: "POST",
          body: JSON.stringify({
            scope,
            target,
            days,
            language,
            llm_provider: llmProvider,
          }),
        });
        renderBriefingJob(job);
        startBriefingPolling();
      } catch (err) {
        briefingErrEl.textContent = err.message;
        showEl(briefingErrEl, true);
        if (briefingSubmitBtn) briefingSubmitBtn.disabled = false;
      }
    });
  }

  if (briefingHistoryList) {
    briefingHistoryList.addEventListener("click", async (ev) => {
      const target = ev.target;
      if (!(target instanceof HTMLElement)) return;

      const openBtn = target.closest(".briefing-open-btn");
      if (openBtn) {
        const bid = openBtn.dataset.id;
        if (!bid) return;
        showEl(briefingHistoryBanner, false);
        try {
          const res = await apiFetch(`/api/briefings/${encodeURIComponent(bid)}`);
          renderBriefingResult(res);
          briefingResultCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
        } catch (err) {
          briefingHistoryBanner.className = "banner err";
          briefingHistoryBanner.textContent = `Briefing konnte nicht geladen werden: ${err.message}`;
          showEl(briefingHistoryBanner, true);
        }
        return;
      }

      const delBtn = target.closest(".briefing-delete-btn");
      if (delBtn) {
        const bid = delBtn.dataset.id;
        if (!bid) return;
        if (!confirm(`Briefing '${bid}' wirklich löschen (.json & .md)?`)) return;
        try {
          await apiFetch(`/api/briefings/${encodeURIComponent(bid)}`, { method: "DELETE" });
          if (currentBriefingResult && currentBriefingResult.briefing_id === bid) {
            currentBriefingResult = null;
            showEl(briefingResultCard, false);
          }
          briefingHistoryBanner.className = "banner ok";
          briefingHistoryBanner.textContent = `Briefing '${bid}' gelöscht.`;
          showEl(briefingHistoryBanner, true);
          await loadBriefingsList();
        } catch (err) {
          briefingHistoryBanner.className = "banner err";
          briefingHistoryBanner.textContent = `Löschen fehlgeschlagen: ${err.message}`;
          showEl(briefingHistoryBanner, true);
        }
      }
    });
  }

  // ---- Init ----
  refreshStatus();
  fetchCurrentCheck();
  fetchCurrentRun();
  fetchCurrentIngest();
  fetchCurrentEval();
  fetchCurrentBriefing();
  loadBriefingTargets();
  loadBriefingsList();
  loadEvaluations();
  loadReports();
})();
