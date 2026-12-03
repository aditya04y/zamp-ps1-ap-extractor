/* AP Invoice Extractor — Split-Viewer adapted from tender_extraction */

const state = {
  activeTab: "workbench",
  viewMode: "split",        // split | criteria | pdf
  activeCategory: "ALL",    // ALL | FIELDS | LINES | RULES | OUTPUT
  expandedKeys: new Set(),
  expandedRules: new Set(),
  currentRun: null,
  activeCitationId: null,
  pdfZoom: 1.0,
  pdfPage: 1,
  logsVisible: false,
  isRunning: false,
  runsFilter: "ALL",
  samples: [],
  runsData: null,
  stagesDef: [],
  liveStages: {},
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtUsd(val, currency = "USD") {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const num = Number(val);
  const sym = { INR: "₹", EUR: "€", GBP: "£" }[String(currency || "USD").toUpperCase()] || "$";
  return `${num < 0 ? "-" : ""}${sym}${Math.abs(num).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function showToast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2500);
}

function decisionMeta(status) {
  const map = {
    AUTO_APPROVED: { label: "AUTO APPROVED", banner: "APPROVED", st: "VERIFIED" },
    APPROVED_WITH_TOLERANCE: { label: "APPROVED · TOLERANCE", banner: "APPROVED", st: "VERIFIED" },
    MANUALLY_APPROVED: { label: "CONTROLLER APPROVED", banner: "APPROVED", st: "VERIFIED" },
    ESCALATE_REVIEW: { label: "ESCALATE · REVIEW", banner: "REVIEW", st: "WARN" },
    HOLD_MISSING_INFO: { label: "HOLD · MISSING INFO", banner: "HOLD", st: "WARN" },
    REJECTED: { label: "REJECTED", banner: "REJECTED", st: "FAIL" },
    MANUALLY_REJECTED: { label: "CONTROLLER REJECTED", banner: "REJECTED", st: "FAIL" },
  };
  return map[status] || { label: status || "UNKNOWN", banner: "REVIEW", st: "WARN" };
}

function shortSampleLabel(s) {
  const map = {
    "INV-2026-8841_Apex_Cloud_Clean.pdf": ["Happy Path", "Clean Invoice", "ok"],
    "INV-NF-9023_Northstar_Freight_Scan.pdf": ["Scan + Split PO", "Tilted OCR +1.4%", "warn"],
    "INV-VGD-4410_Vanguard_Bundled_ImpliedPO.pdf": ["Implied PO", "Bundled + Tax", "warn"],
    "PROFORMA_Summit_Hardware_Missing_Fields.pdf": ["Missing Data", "Hold Draft", "warn"],
    "INV-2026-7710_Meridian_Overbill.pdf": ["Over-Bill", "+18.5% Extra Fee", "bad"],
    "INV-NF-8801_Northstar_Duplicate.pdf": ["Duplicate", "Already Paid", "bad"],
  };
  return map[s.filename] || [s.tag, s.title, "warn"];
}

// ── Init ──
async function init() {
  bindNavigation();
  bindIntake();
  bindDashboardFilters();
  bindPolicyForm();
  await Promise.all([loadHealth(), loadSamples(), loadRuns()]);
}

async function loadHealth() {
  try {
    const res = await fetch("/api/health");
    const data = await res.json();
    state.stagesDef = data.stages || [];
    $("#health-badges").innerHTML = [
      `<span class="health-pill"><span class="health-dot ${data.pdfHelperAvailable ? "" : "off"}"></span>PDFKit</span>`,
      `<span class="health-pill"><span class="health-dot ${data.tesseractAvailable ? "" : "off"}"></span>OCR</span>`,
      `<span class="health-pill"><span class="health-dot ${data.geminiAvailable ? "" : "off"}"></span>Gemini</span>`,
    ].join("");
  } catch (e) {
    console.error(e);
  }
}

async function loadSamples() {
  const res = await fetch("/api/samples");
  const data = await res.json();
  state.samples = data.samples || [];
  const box = $("#sample-chips");
  box.innerHTML = state.samples.map((s) => {
    const [tag, title, tone] = shortSampleLabel(s);
    const active = state.currentRun?.document?.filename === s.filename ? "selected" : "";
    return `
      <button class="sample-btn ${active}" data-sample="${esc(s.filename)}" type="button" ${state.isRunning ? "disabled" : ""}>
        <div class="sample-top">
          <span class="sample-tag ${tone}">${esc(tag)}</span>
          ${s.bookedInLedger ? `<span class="booked-dot">BOOKED</span>` : ""}
        </div>
        <div class="sample-title">${esc(title)}</div>
        <div class="sample-amt">${esc(s.amount)}</div>
      </button>
    `;
  }).join("");

  $$(".sample-btn", box).forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.isRunning) return;
      $$(".sample-btn", box).forEach((b) => b.classList.remove("selected"));
      btn.classList.add("selected");
      runPipeline({ sample_filename: btn.dataset.sample });
    });
  });
}

async function loadRuns() {
  const res = await fetch("/api/runs");
  const data = await res.json();
  state.runsData = data;
  $("#nav-run-count").textContent = String(data.kpis?.totalRuns ?? 0);
  renderDashboard();
}

async function loadLedger() {
  const res = await fetch("/api/ledger");
  const data = await res.json();
  renderLedger(data);
  populatePolicyForm(data.policyConfig || {});
}

function bindNavigation() {
  $$(".nav-tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

  $("#btn-reset-ledger").addEventListener("click", async () => {
    if (state.isRunning) return;
    await fetch("/api/ledger/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_runs: true }),
    });
    state.currentRun = null;
    state.activeCitationId = null;
    state.expandedKeys.clear();
    state.expandedRules.clear();
    $("#live-pipeline-card").classList.add("hidden");
    $("#inspector-section").innerHTML = `
      <div class="empty-box">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
        <span>Ledger reset — select a sample or drop an invoice PDF</span>
      </div>`;
    await Promise.all([loadSamples(), loadRuns(), loadLedger()]);
    showToast("Ledger reset");
  });

  $("#btn-toggle-logs").addEventListener("click", () => {
    state.logsVisible = !state.logsVisible;
    $("#stage-logs-panel").classList.toggle("hidden", !state.logsVisible);
    $("#btn-toggle-logs").textContent = state.logsVisible ? "Hide Logs" : "Logs";
  });
}

function switchTab(tab) {
  state.activeTab = tab;
  $$(".nav-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".tab-view").forEach((v) => v.classList.toggle("active", v.id === `view-${tab}`));
  if (tab === "dashboard") loadRuns();
  if (tab === "ledger" || tab === "policy") loadLedger();
}

function bindIntake() {
  const dz = $("#dropzone");
  const fi = $("#file-input");
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag-over"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("drag-over");
    if (!state.isRunning && e.dataTransfer?.files?.[0]) runPipeline({ file: e.dataTransfer.files[0] });
  });
  fi.addEventListener("change", () => {
    if (!state.isRunning && fi.files?.[0]) runPipeline({ file: fi.files[0] });
    fi.value = "";
  });
}

// ── Live Streaming Pipeline ──
async function runPipeline({ sample_filename = null, file = null }) {
  state.isRunning = true;
  state.activeCitationId = null;
  state.expandedKeys.clear();
  state.expandedRules.clear();
  state.activeCategory = "ALL";
  state.pdfPage = 1;
  state.pdfZoom = 1.0;
  $$(".sample-btn").forEach((b) => (b.disabled = true));

  const useLlm = $("#chk-use-llm").checked;
  const pipeCard = $("#live-pipeline-card");
  pipeCard.classList.remove("hidden");
  $("#pipeline-status-dot").classList.remove("done");
  $("#pipeline-run-title").textContent = file ? file.name : sample_filename;
  $("#pipeline-elapsed").textContent = "...";
  $("#stage-logs-panel").innerHTML = "";
  state.liveStages = {};
  renderStagesRail();

  const t0 = performance.now();
  const timerId = setInterval(() => {
    $("#pipeline-elapsed").textContent = `${Math.round(performance.now() - t0)} ms`;
  }, 80);

  try {
    const fetchOpts = file
      ? (() => {
          const fd = new FormData();
          fd.append("file", file);
          fd.append("use_llm", String(useLlm));
          return { method: "POST", body: fd };
        })()
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sample_filename, use_llm: useLlm }),
        };

    const resp = await fetch("/api/process/stream", fetchOpts);
    if (!resp.ok || !resp.body) throw new Error((await resp.text()) || `HTTP ${resp.status}`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop() || "";
      for (const chunk of parts) {
        const line = chunk.split("\n").find((ln) => ln.startsWith("data: "));
        if (line) handleStreamEvent(JSON.parse(line.slice(6)));
      }
    }
  } catch (err) {
    appendLog("ERROR", err.message || String(err), "fail");
    showToast(`Error: ${err.message || err}`);
  } finally {
    clearInterval(timerId);
    state.isRunning = false;
    $$(".sample-btn").forEach((b) => (b.disabled = false));
    $("#pipeline-status-dot").classList.add("done");
    await Promise.all([loadSamples(), loadRuns()]);
  }
}

function handleStreamEvent(ev) {
  if (ev.type === "run_init") {
    state.stagesDef = ev.stages || state.stagesDef;
    renderStagesRail();
  } else if (ev.type === "stage_start") {
    state.liveStages[ev.stageId] = { status: "RUNNING", durationMs: null };
    renderStagesRail();
  } else if (ev.type === "stage_complete") {
    state.liveStages[ev.stageId] = { status: ev.status, durationMs: ev.durationMs };
    renderStagesRail();
    const cls = ev.status === "FAIL" ? "fail" : ev.status === "WARN" ? "warn" : "done";
    (ev.logs || []).forEach((m) => appendLog(ev.stageId.toUpperCase(), m, cls));
  } else if (ev.type === "pipeline_complete") {
    const res = ev.result;
    state.currentRun = res;
    $("#pipeline-run-title").textContent = `${res.document?.filename} · ${decisionMeta(res.decision?.status).label}`;
    $("#pipeline-elapsed").textContent = `${res.durationMs} ms`;
    renderSplitViewer(res);
  } else if (ev.type === "pipeline_error") {
    appendLog("ERROR", ev.error || "Failed", "fail");
  }
}

function appendLog(tag, msg, cls = "") {
  const panel = $("#stage-logs-panel");
  const row = document.createElement("div");
  row.className = `log-line ${cls}`;
  row.innerHTML = `<span class="log-tag">[${esc(tag)}]</span><span>${esc(msg)}</span>`;
  panel.appendChild(row);
  panel.scrollTop = panel.scrollHeight;
}

function renderStagesRail() {
  const short = {
    ingest_ocr: "1 Ingest/OCR",
    classify: "2 Classify",
    deterministic: "3 Extract",
    ai_grounding: "4 AI Gate",
    procurement_match: "5 PO Match",
    decision_gate: "6 Decide",
  };
  const defs = state.stagesDef.length ? state.stagesDef : Object.keys(short).map((id, i) => ({ id, index: i + 1 }));
  $("#stages-rail").innerHTML = defs.map((st) => {
    const live = state.liveStages[st.id] || { status: "PENDING", durationMs: null };
    const ms = live.durationMs !== null ? ` · ${live.durationMs}ms` : "";
    return `<span class="st-chip ${live.status.toLowerCase()}">${esc(short[st.id] || st.id)}${ms}</span>`;
  }).join("");
}

// ── EXACT TENDER-EXTRACTION SPLIT VIEWER ──
function docCitations(run) {
  return (run?.citations || []).filter((c) => c.pageNumber && (c.rects || []).length > 0);
}

function renderSplitViewer(run) {
  const sec = $("#inspector-section");
  if (!run) return;
  const doc = run.document || {};
  const dec = run.decision || {};
  const pages = doc.pages || [];
  const dCits = docCitations(run);
  const warnings = dec.warnings || [];
  const isLow = String(dec.confidenceGrade || "").toUpperCase() === "LOW";
  const pageHlCount = dCits.filter((c) => c.pageNumber === state.pdfPage).length;

  const showDoc = state.viewMode !== "criteria";
  const showCriteria = state.viewMode !== "pdf";
  const colCls = state.viewMode === "split" ? "elig-col-6" : "elig-col-12";

  sec.innerHTML = `
    <div class="elig-wrap">
      <!-- TOP CONTROL & VIEW-MODE TOOLBAR -->
      <div class="elig-toolbar">
        <div class="elig-tb-left">
          <div class="elig-tb-icon">
            <svg width="16" height="16" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"/></svg>
          </div>
          <div>
            <h3 class="elig-tb-title">Invoice Extraction</h3>
            <p class="elig-tb-sub">Tap a field to view it in the document</p>
          </div>
        </div>
        <div class="elig-tb-right">
          <div class="elig-mode-switch">
            <button type="button" class="elig-mode-btn ${state.viewMode === "split" ? "active" : ""}" data-mode="split">Split View</button>
            <button type="button" class="elig-mode-btn ${state.viewMode === "criteria" ? "active" : ""}" data-mode="criteria">Fields</button>
            <button type="button" class="elig-mode-btn ${state.viewMode === "pdf" ? "active" : ""}" data-mode="pdf">Document</button>
          </div>
        </div>
      </div>

      ${(warnings.length || isLow) ? `
        <details class="elig-warn-details">
          <summary>Source review needed ${isLow ? `<span class="elig-status" style="margin-left:6px;">Low confidence</span>` : ""}</summary>
          ${warnings.length ? `<ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""}
        </details>
      ` : ""}

      <div class="elig-grid">
        ${showDoc ? `
          <div class="elig-doc-panel ${colCls}">
            <div class="elig-doc-toolbar">
              <div class="elig-doc-pick">
                <span class="elig-doc-pill" title="${esc(doc.filename)}">${esc(doc.filename)}</span>
                ${pageHlCount ? `<span class="elig-hl-count"><span class="elig-hl-dot"></span>${pageHlCount} on page</span>` : ""}
              </div>
              <div class="elig-doc-nav">
                <div class="elig-seg">
                  <button id="btn-prev-page" type="button" ${state.pdfPage <= 1 ? "disabled" : ""}>&larr;</button>
                  <span id="lbl-page-num">${state.pdfPage} / ${Math.max(1, pages.length)}</span>
                  <button id="btn-next-page" type="button" ${state.pdfPage >= pages.length ? "disabled" : ""}>&rarr;</button>
                </div>
                <div class="elig-seg">
                  <button id="btn-zoom-out" type="button">-</button>
                  <span id="lbl-zoom">${Math.round(state.pdfZoom * 100)}%</span>
                  <button id="btn-zoom-in" type="button">+</button>
                </div>
              </div>
            </div>
            <div id="pdf-scroll" class="elig-pdf-scroll"></div>
            ${renderActiveCitationBar(dCits)}
          </div>
        ` : ""}

        ${showCriteria ? `
          <div class="elig-criteria-panel ${colCls}">
            ${renderCriteriaStudio(run)}
          </div>
        ` : ""}
      </div>
    </div>
  `;

  if (showDoc) renderPdfPages(run);
  bindViewerHandlers(run);
}

function renderActiveCitationBar(dCits) {
  if (!dCits.length) return "";
  const idx = dCits.findIndex((c) => c.id === state.activeCitationId);
  const active = idx >= 0 ? dCits[idx] : null;
  return `
    <div class="elig-active-bar">
      <button type="button" class="elig-step" id="btn-cit-prev" ${dCits.length <= 1 ? "disabled" : ""} aria-label="Previous">&#8249;</button>
      <div class="elig-active-info">
        ${active ? `
          <div class="elig-active-title">${esc(active.label)}</div>
          <div class="elig-active-meta"><span class="elig-active-value">${esc(active.value)} · </span>p.${active.pageNumber} · ${idx + 1} of ${dCits.length}</div>
        ` : `
          <div class="elig-active-title">${dCits.length} fields cited</div>
          <div class="elig-active-meta">Tap a field or highlight</div>
        `}
      </div>
      <button type="button" class="elig-step" id="btn-cit-next" ${dCits.length <= 1 ? "disabled" : ""} aria-label="Next">&#8250;</button>
    </div>
  `;
}

function renderPdfPages(run) {
  const scroll = $("#pdf-scroll");
  if (!scroll) return;
  const pages = run.document?.pages || [];
  const cits = run.citations || [];
  const baseWidth = Math.round(520 * state.pdfZoom);

  scroll.innerHTML = pages.map((pg) => {
    const aspect = pg.widthPx && pg.heightPx ? `aspect-ratio:${pg.widthPx} / ${pg.heightPx};` : "";
    const pageCits = cits.filter((c) => c.pageNumber === pg.pageNo && (c.rects || []).length > 0);
    const piecesHtml = pageCits.flatMap((c) =>
      (c.rects || []).map((r) => `
        <div class="elig-hl ${c.status === "CONFLICT" ? "is-conflict" : ""} ${state.activeCitationId === c.id ? "is-active" : ""}"
             data-cit-id="${esc(c.id)}"
             title="${esc(c.label)}: ${esc(c.value)}"
             style="left:${(r.x * 100).toFixed(2)}%;top:${(r.y * 100).toFixed(2)}%;width:${(r.w * 100).toFixed(2)}%;height:${(r.h * 100).toFixed(2)}%;"></div>
      `)
    ).join("");

    // Margin indicator bars beside highlighted rows
    const barsHtml = pageCits.map((c) => {
      const ys = (c.rects || []).map((r) => r.y);
      const yEnds = (c.rects || []).map((r) => r.y + r.h);
      if (!ys.length) return "";
      const top = Math.min(...ys);
      const h = Math.max(0.012, Math.max(...yEnds) - top);
      return `<button type="button" class="elig-hl-bar ${state.activeCitationId === c.id ? "is-active" : ""}" data-cit-id="${esc(c.id)}" style="top:${(top * 100).toFixed(2)}%;height:${(h * 100).toFixed(2)}%;" title="${esc(c.label)}"><span></span></button>`;
    }).join("");

    return `
      <div class="pdf-page-container" id="pdf-page-${pg.pageNo}" style="width:${baseWidth}px;${aspect}">
        <div class="pdf-page-tag">${pg.pageNo} / ${pages.length}</div>
        ${pg.imageUrl ? `<img src="${esc(pg.imageUrl)}" alt="Page ${pg.pageNo}" />` : `<pre style="padding:16px;">${esc(pg.textPreview)}</pre>`}
        <div class="elig-hl-layer">${piecesHtml}${barsHtml}</div>
      </div>
    `;
  }).join("");

  $$("[data-cit-id]", scroll).forEach((el) => {
    el.addEventListener("click", () => focusCitation(el.dataset.citId, false));
  });
}

function renderCriteriaStudio(run) {
  const dec = run.decision || {};
  const ext = run.extraction || {};
  const match = run.matching || {};
  const dmeta = decisionMeta(dec.status);
  const canOverride = dec.status === "ESCALATE_REVIEW" && !run.bookedToLedger;

  const keyCits = (run.citations || []).filter((c) => !c.field.startsWith("line_"));
  const lineCits = (run.citations || []).filter((c) => c.field.startsWith("line_"));
  const rules = dec.rules || [];

  const tabs = [
    { key: "ALL", label: "All", cnt: keyCits.length + lineCits.length },
    { key: "FIELDS", label: "Fields", cnt: keyCits.length },
    { key: "LINES", label: "Lines & PO", cnt: (match.lineReconciliation || []).length },
    { key: "RULES", label: "Rules", cnt: rules.length },
    { key: "OUTPUT", label: "Output", cnt: 1 },
  ];

  const showFields = state.activeCategory === "ALL" || state.activeCategory === "FIELDS";
  const showLines = state.activeCategory === "ALL" || state.activeCategory === "LINES";
  const showRules = state.activeCategory === "ALL" || state.activeCategory === "RULES";
  const showOutput = state.activeCategory === "OUTPUT";

  return `
    <div class="elig-cat-bar">
      ${tabs.map((t) => `
        <button type="button" class="elig-cat-btn ${state.activeCategory === t.key ? "active" : ""}" data-cat="${t.key}">
          <span>${t.label}</span>
          <span class="elig-cat-cnt">(${t.cnt})</span>
        </button>
      `).join("")}
    </div>

    <div class="elig-criteria-list">
      <!-- Compact Verdict Strip -->
      <div class="verdict-strip ${dmeta.banner}">
        <div class="verdict-left">
          <div class="verdict-pills">
            <span class="elig-status" data-status="${dmeta.st}">${esc(dmeta.label)}</span>
            <span class="mono-pill">${Math.round((dec.confidenceScore || 0) * 100)}% ${esc(dec.confidenceGrade)}</span>
            ${match.poNumber ? `<span class="mono-pill">${esc(match.poNumber)} · ${esc(match.poMatchKind)}</span>` : ""}
            ${run.bookedToLedger ? `<span class="elig-status" data-status="VERIFIED">Booked</span>` : ""}
          </div>
          <div class="verdict-line">${esc(dec.summary)}</div>
        </div>
        ${canOverride ? `
          <div class="verdict-actions">
            <button id="btn-controller-approve" class="btn-green" type="button">Approve</button>
            <button id="btn-controller-reject" class="btn-rose" type="button">Reject</button>
          </div>
        ` : ""}
      </div>

      ${showFields && keyCits.length ? `
        <div>
          <div class="elig-sec-head">
            <span class="elig-sec-label"><span class="dot dot-indigo"></span>Key extracted fields</span>
          </div>
          <div class="elig-key-list">
            ${keyCits.map((c) => {
              const isOpen = state.expandedKeys.has(c.id);
              const isAct = state.activeCitationId === c.id;
              const valCls = c.status === "MISSING" || c.status === "CONFLICT" ? "is-conflict" : c.status === "INFERRED" ? "is-inferred" : "";
              return `
                <div class="elig-key-row ${isAct ? "is-active" : ""}" id="card-${esc(c.id)}">
                  <button type="button" class="elig-key-head" data-key-cit="${esc(c.id)}">
                    <span class="elig-key-label">${esc(c.label)}</span>
                    <span class="elig-key-value ${valCls}">${esc(c.value)}</span>
                    <svg class="elig-key-chevron ${isOpen ? "is-open" : ""}" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"/></svg>
                  </button>
                  ${isOpen ? `
                    <div class="elig-key-body">
                      ${c.highlightText ? `<p class="elig-key-clause">"${esc(c.highlightText)}"</p>` : ""}
                      <div class="elig-src">
                        ${c.pageNumber ? `<span class="elig-src-page">p.${c.pageNumber}</span><span class="elig-src-sep">·</span>` : ""}
                        <span class="elig-src-doc">${esc(c.source)}</span>
                        <span class="elig-status" data-status="${esc(c.status)}" style="margin-left:auto;">${esc(c.status)}</span>
                      </div>
                    </div>
                  ` : ""}
                </div>
              `;
            }).join("")}
          </div>
        </div>
      ` : ""}

      ${showLines ? renderLinesAndPoSection(run) : ""}
      ${showRules ? renderRulesSection(rules) : ""}
      ${showOutput ? renderOutputSection(run) : ""}
    </div>
  `;
}

function renderLinesAndPoSection(run) {
  const match = run.matching || {};
  const ext = run.extraction || {};
  const recs = match.lineReconciliation || [];
  const lineCits = (run.citations || []).filter((c) => c.field.startsWith("line_"));

  const poTot = Number(match.poTotalAmount || 0);
  const prior = Number(match.poBilledBefore || 0);
  const cur = Number(ext.totalAmount || 0);
  const rem = Number(match.poRemainingBefore || 0);
  const pPrior = poTot > 0 ? Math.min(100, (prior / poTot) * 100) : 0;
  const pCur = poTot > 0 ? Math.min(100 - pPrior, (Math.min(cur, rem) / poTot) * 100) : 0;
  const pOver = poTot > 0 && cur > rem ? Math.min(100 - pPrior - pCur, ((cur - rem) / poTot) * 100) : 0;

  return `
    <div>
      <div class="elig-sec-head">
        <span class="elig-sec-label"><span class="dot dot-cyan"></span>Line items &amp; PO match</span>
        <span class="mono" style="font-size:11px;color:var(--ex-muted);">${recs.length}</span>
      </div>
      ${poTot > 0 ? `
        <div class="po-mini" style="margin-bottom:8px;">
          <div style="display:flex;justify-content:space-between;gap:8px;">
            <strong>${esc(match.poNumber)} (${esc(match.poMatchKind)})</strong>
            <span class="mono">Rem: ${fmtUsd(rem)} · Var: ${match.varianceAmount !== null ? `${fmtUsd(match.varianceAmount)} (${match.variancePct >= 0 ? "+" : ""}${match.variancePct}%)` : "—"}</span>
          </div>
          <div class="progress-track">
            <div class="progress-prior" style="width:${pPrior.toFixed(1)}%"></div>
            <div class="progress-current" style="width:${pCur.toFixed(1)}%"></div>
            ${pOver > 0 ? `<div class="progress-over" style="width:${pOver.toFixed(1)}%"></div>` : ""}
          </div>
        </div>
      ` : ""}
      <div class="elig-rows-stack">
        ${recs.map((r, i) => {
          const cit = lineCits[i];
          const citId = cit ? cit.id : "";
          const isAct = citId && state.activeCitationId === citId;
          const sub = r.poSku ? `${r.poSku}: ${r.poDescription}` : (r.matchedPoLines ? `Bundled → ${r.matchedPoLines.length} PO lines` : (r.note || ""));
          return `
            <div class="elig-stat-row ${isAct ? "is-active" : ""}" ${citId ? `data-line-cit="${esc(citId)}"` : ""}>
              <div class="elig-row-main">
                <div class="elig-row-title">${esc(r.invoiceDescription)}</div>
                <div class="elig-row-sub">${esc(sub)}</div>
              </div>
              <div class="elig-row-right">
                <span class="mono" style="font-weight:700;">${fmtUsd(r.invoiceAmount, ext.currency)}</span>
                <span class="elig-status" data-status="${esc(r.matchStatus)}">${esc(r.matchStatus)}</span>
              </div>
            </div>
          `;
        }).join("")}
      </div>
    </div>
  `;
}

function renderRulesSection(rules) {
  return `
    <div>
      <div class="elig-sec-head">
        <span class="elig-sec-label"><span class="dot dot-emerald"></span>Policy rules</span>
        <span class="mono" style="font-size:11px;color:var(--ex-muted);">${rules.length}</span>
      </div>
      <div class="elig-rows-stack">
        ${rules.map((r) => {
          const isOpen = state.expandedRules.has(r.rule_id);
          return `
            <div class="elig-stat-row" data-rule-id="${esc(r.rule_id)}">
              <div class="elig-row-main">
                <div class="elig-row-title">${esc(r.rule_id)} · ${esc(r.name)}</div>
                <div class="elig-row-sub">${esc(r.actual)}${isOpen ? ` — ${esc(r.rationale)}` : ""}</div>
              </div>
              <div class="elig-row-right">
                <span class="elig-status" data-status="${esc(r.status)}">${esc(r.status)}</span>
              </div>
            </div>
          `;
        }).join("")}
      </div>
    </div>
  `;
}

function renderOutputSection(run) {
  const draft = run.decision?.draftCommunication || {};
  const bodyTxt = typeof draft.body === "string" ? draft.body : JSON.stringify(draft.body || {}, null, 2);
  const ai = run.aiDiagnostics || {};
  return `
    <div>
      <div class="elig-sec-head">
        <span class="elig-sec-label"><span class="dot dot-amber"></span>${esc(draft.title || "Output")}</span>
        <button id="btn-copy-draft" class="btn-pill" type="button" style="height:24px;font-size:11px;">Copy</button>
      </div>
      ${typeof draft.body === "string" ? `<div class="email-box">${esc(bodyTxt)}</div>` : `<pre class="code-box">${esc(bodyTxt)}</pre>`}
      <div class="po-mini" style="margin-top:8px;">
        <strong>Grounding Diagnostics:</strong>
        <span class="mono">status=${esc(ai.status || "n/a")} · ${(ai.groundedFields || []).length} grounded · ${(ai.rejectedClaims || []).length} rejected</span>
      </div>
    </div>
  `;
}

function bindViewerHandlers(run) {
  const sec = $("#inspector-section");
  $$("[data-mode]", sec).forEach((b) => {
    b.addEventListener("click", () => {
      state.viewMode = b.dataset.mode;
      renderSplitViewer(run);
    });
  });

  $$("[data-cat]", sec).forEach((b) => {
    b.addEventListener("click", () => {
      state.activeCategory = b.dataset.cat;
      renderSplitViewer(run);
    });
  });

  $$("[data-key-cit]", sec).forEach((b) => {
    b.addEventListener("click", () => {
      const id = b.dataset.keyCit;
      if (state.expandedKeys.has(id)) state.expandedKeys.delete(id);
      else state.expandedKeys.add(id);
      focusCitation(id, true);
    });
  });

  $$("[data-line-cit]", sec).forEach((row) => {
    row.addEventListener("click", () => focusCitation(row.dataset.lineCit, true));
  });

  $$("[data-rule-id]", sec).forEach((row) => {
    row.addEventListener("click", () => {
      const rid = row.dataset.ruleId;
      if (state.expandedRules.has(rid)) state.expandedRules.delete(rid);
      else state.expandedRules.add(rid);
      renderSplitViewer(run);
    });
  });

  $("#btn-copy-draft", sec)?.addEventListener("click", () => {
    const draft = run.decision?.draftCommunication || {};
    const txt = typeof draft.body === "string" ? draft.body : JSON.stringify(draft.body || {}, null, 2);
    navigator.clipboard?.writeText(txt);
    showToast("Copied");
  });

  const pages = run.document?.pages || [];
  $("#btn-prev-page", sec)?.addEventListener("click", () => {
    if (state.pdfPage > 1) { state.pdfPage--; renderSplitViewer(run); }
  });
  $("#btn-next-page", sec)?.addEventListener("click", () => {
    if (state.pdfPage < pages.length) { state.pdfPage++; renderSplitViewer(run); }
  });
  $("#btn-zoom-out", sec)?.addEventListener("click", () => {
    state.pdfZoom = Math.max(0.65, Number((state.pdfZoom - 0.15).toFixed(2)));
    $("#lbl-zoom").textContent = `${Math.round(state.pdfZoom * 100)}%`;
    renderPdfPages(run);
  });
  $("#btn-zoom-in", sec)?.addEventListener("click", () => {
    state.pdfZoom = Math.min(1.75, Number((state.pdfZoom + 0.15).toFixed(2)));
    $("#lbl-zoom").textContent = `${Math.round(state.pdfZoom * 100)}%`;
    renderPdfPages(run);
  });

  const dCits = docCitations(run);
  $("#btn-cit-prev", sec)?.addEventListener("click", () => stepCit(dCits, -1));
  $("#btn-cit-next", sec)?.addEventListener("click", () => stepCit(dCits, 1));

  $("#btn-controller-approve", sec)?.addEventListener("click", async () => {
    const resp = await fetch(`/api/runs/${encodeURIComponent(run.runId)}/approve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ note: "Controller approved" }),
    });
    const updated = await resp.json();
    state.currentRun = updated;
    const pt = $("#pipeline-run-title");
    if (pt) pt.textContent = `${updated.document?.filename} · ${decisionMeta(updated.decision?.status).label}`;
    renderSplitViewer(updated);
    await Promise.all([loadSamples(), loadRuns()]);
    showToast("Approved & booked");
  });

  $("#btn-controller-reject", sec)?.addEventListener("click", async () => {
    const resp = await fetch(`/api/runs/${encodeURIComponent(run.runId)}/reject`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ note: "Controller rejected" }),
    });
    const updated = await resp.json();
    state.currentRun = updated;
    const pt = $("#pipeline-run-title");
    if (pt) pt.textContent = `${updated.document?.filename} · ${decisionMeta(updated.decision?.status).label}`;
    renderSplitViewer(updated);
    await Promise.all([loadSamples(), loadRuns()]);
    showToast("Rejected");
  });
}

function stepCit(dCits, delta) {
  if (!dCits.length) return;
  const cur = dCits.findIndex((c) => c.id === state.activeCitationId);
  const next = cur < 0 ? 0 : (cur + delta + dCits.length) % dCits.length;
  focusCitation(dCits[next].id, true);
}

function focusCitation(citId, scrollPdf = true) {
  state.activeCitationId = citId;
  const run = state.currentRun;
  if (!run) return;
  const cit = (run.citations || []).find((c) => c.id === citId);
  if (cit?.pageNumber) state.pdfPage = cit.pageNumber;
  renderSplitViewer(run);
  if (scrollPdf) {
    const el = $(`.elig-hl[data-cit-id="${citId}"]`);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

// ── Dashboard ──
function bindDashboardFilters() {
  $$("#dashboard-filters .filter-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      state.runsFilter = pill.dataset.filter;
      $$("#dashboard-filters .filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
      renderDashboard();
    });
  });
}

function renderDashboard() {
  const data = state.runsData;
  if (!data) return;
  const k = data.kpis || {};
  $("#kpi-strip").innerHTML = `
    <div class="kpi-card"><div class="kpi-label">Processed</div><div class="kpi-val">${k.totalRuns || 0}</div></div>
    <div class="kpi-card"><div class="kpi-label">Approved</div><div class="kpi-val" style="color:var(--ex-green);">${k.approvedCount || 0}</div></div>
    <div class="kpi-card"><div class="kpi-label">Review / Hold</div><div class="kpi-val" style="color:var(--ex-amber);">${k.reviewOrHoldCount || 0}</div></div>
    <div class="kpi-card"><div class="kpi-label">Rejected</div><div class="kpi-val" style="color:var(--ex-rose);">${k.rejectedCount || 0}</div></div>
  `;

  let rows = data.runs || [];
  if (state.runsFilter === "APPROVED") rows = rows.filter((r) => ["AUTO_APPROVED", "APPROVED_WITH_TOLERANCE", "MANUALLY_APPROVED"].includes(r.decision));
  else if (state.runsFilter === "REVIEW") rows = rows.filter((r) => ["ESCALATE_REVIEW", "HOLD_MISSING_INFO"].includes(r.decision));
  else if (state.runsFilter === "REJECTED") rows = rows.filter((r) => ["REJECTED", "MANUALLY_REJECTED"].includes(r.decision));

  const tbody = $("#runs-tbody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;color:var(--ex-muted);padding:20px;">No runs yet</td></tr>`;
    return;
  }

  tbody.innerHTML = rows.map((r) => {
    const dm = decisionMeta(r.decision);
    const vTxt = r.variance_amount !== null && r.variance_amount !== undefined ? `${fmtUsd(r.variance_amount)} (${r.variance_pct >= 0 ? "+" : ""}${r.variance_pct}%)` : "—";
    return `
      <tr class="clickable" data-run-id="${esc(r.run_id)}">
        <td class="mono">${esc((r.created_at || "").slice(11, 19))}</td>
        <td><strong>${esc(r.invoice_number || "MISSING")}</strong></td>
        <td>${esc(r.vendor_name || "Unknown")}</td>
        <td class="mono">${esc(r.po_number || "—")}</td>
        <td class="num">${fmtUsd(r.extracted_total)}</td>
        <td class="num">${esc(vTxt)}</td>
        <td><span class="elig-status" data-status="${dm.st}">${esc(dm.label)}</span></td>
        <td class="mono">${Math.round((r.confidence_score || 0) * 100)}%</td>
        <td class="num">${r.duration_ms}</td>
      </tr>
    `;
  }).join("");

  $$("tr.clickable", tbody).forEach((tr) => {
    tr.addEventListener("click", async () => {
      const resp = await fetch(`/api/runs/${encodeURIComponent(tr.dataset.runId)}`);
      const run = await resp.json();
      state.currentRun = run;
      state.activeCitationId = null;
      state.pdfPage = 1;
      switchTab("workbench");
      $("#live-pipeline-card").classList.add("hidden");
      renderSplitViewer(run);
    });
  });
}

// ── Ledger & Policy ──
function renderLedger(data) {
  $("#po-ledger-list").innerHTML = (data.purchaseOrders || []).map((po) => {
    const pct = po.total_amount > 0 ? Math.min(100, (po.billed_total / po.total_amount) * 100) : 0;
    const st = po.status === "CLOSED" ? "VERIFIED" : po.status === "PARTIALLY_INVOICED" ? "WARN" : "INFERRED";
    return `
      <div class="po-item-card">
        <div class="po-item-head">
          <div><strong>${esc(po.po_number)}</strong> · ${esc(po.vendor_name)}</div>
          <span class="elig-status" data-status="${st}">${esc(po.status)}</span>
        </div>
        <div class="progress-track"><div class="progress-prior" style="width:${pct.toFixed(1)}%"></div></div>
        <div class="mono" style="display:flex;justify-content:space-between;font-size:11.5px;">
          <span>${fmtUsd(po.billed_total)} / ${fmtUsd(po.total_amount)}</span>
          <span>Rem: <strong>${fmtUsd(po.remaining_total)}</strong></span>
        </div>
        <div class="po-lines-mini">
          ${(po.lines || []).map((ln) => `<div class="po-line-row"><span>${ln.line_no}. ${esc(ln.description)}</span><span class="mono">${fmtUsd(ln.line_total)}</span></div>`).join("")}
        </div>
      </div>
    `;
  }).join("");

  $("#vendors-tbody").innerHTML = (data.vendors || []).map((v) => `
    <tr>
      <td class="mono">${esc(v.vendor_id)}</td>
      <td>${esc(v.legal_name)}</td>
      <td class="mono">${esc(v.tax_id)}</td>
      <td><span class="elig-status" data-status="${v.status === "ACTIVE" ? "VERIFIED" : "FAIL"}">${esc(v.status)}</span></td>
    </tr>
  `).join("");

  $("#settled-tbody").innerHTML = (data.settledInvoices || []).map((s) => `
    <tr>
      <td class="mono">${esc(s.invoice_number)}</td>
      <td class="mono">${esc(s.po_number || "—")}</td>
      <td class="num">${fmtUsd(s.total_amount)}</td>
      <td><span class="elig-status" data-status="VERIFIED">${esc(s.status)}</span></td>
    </tr>
  `).join("");
}

function populatePolicyForm(cfg) {
  $("#pol-auto-pct").value = cfg.auto_approve_max_pct ?? 2.0;
  $("#pol-auto-abs").value = cfg.auto_approve_max_abs_usd ?? 500.0;
  $("#pol-esc-pct").value = cfg.escalate_max_pct ?? 5.0;
  $("#pol-esc-abs").value = cfg.escalate_max_abs_usd ?? 2500.0;
  $("#pol-ocr-min").value = cfg.min_ocr_confidence_auto ?? 0.78;
  $("#pol-allow-implied").checked = Boolean(cfg.allow_implied_po_auto_approve);
  $("#pol-allow-bundled").checked = Boolean(cfg.allow_bundled_lines_auto_approve);
}

function bindPolicyForm() {
  $("#policy-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      auto_approve_max_pct: Number($("#pol-auto-pct").value),
      auto_approve_max_abs_usd: Number($("#pol-auto-abs").value),
      escalate_max_pct: Number($("#pol-esc-pct").value),
      escalate_max_abs_usd: Number($("#pol-esc-abs").value),
      min_ocr_confidence_auto: Number($("#pol-ocr-min").value),
      allow_implied_po_auto_approve: $("#pol-allow-implied").checked,
      allow_bundled_lines_auto_approve: $("#pol-allow-bundled").checked,
    };
    const resp = await fetch("/api/policy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (resp.ok) {
      $("#policy-save-msg").textContent = "Saved";
      setTimeout(() => ($("#policy-save-msg").textContent = ""), 2000);
      showToast("Policy saved");
    }
  });
}

document.addEventListener("DOMContentLoaded", init);
