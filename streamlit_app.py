"""Streamlit Cloud / Local Deployment Entrypoint for the Zamp PS-1 AP Invoice Extractor.

Reuses the exact `--ex-*` tokens and interactive Split-Viewer DOM/CSS from
`static/styles.css` so Streamlit Cloud matches the localhost experience 1:1.
"""

from __future__ import annotations

import base64
import html
import io
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import streamlit as st
import streamlit.components.v1 as components
from PIL import Image

from app.db import LedgerDB
from app.pipeline.orchestrator import APInvoiceOrchestrator
from app.pipeline.pattern_engine import format_usd

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
SAMPLES_DIR = BASE_DIR / "sample_data" / "invoices"
SHARED_CSS_PATH = BASE_DIR / "static" / "styles.css"

STAGE_LABELS = [
    ("ingest_ocr", "1. Ingest & OCR"),
    ("classify", "2. Classify"),
    ("deterministic", "3. Extract & Math"),
    ("ai_grounding", "4. Grounding Gate"),
    ("procurement_match", "5. PO Match"),
    ("decision_gate", "6. Decision"),
]

st.set_page_config(
    page_title="AP Invoice Extractor · PS-1",
    page_icon="📄",
    layout="wide",
    initial_sidebar_state="collapsed",
)


def _load_shared_css() -> str:
    if SHARED_CSS_PATH.exists():
        return SHARED_CSS_PATH.read_text(encoding="utf-8")
    return ""


def _inject_shell_css() -> None:
    st.markdown(
        """
        <style>
          [data-testid="stAppViewContainer"] { background: #f8fafc; color: #0f172a; }
          header[data-testid="stHeader"] { background: rgba(248, 250, 252, 0.72); backdrop-filter: blur(8px); }
          .block-container {
            padding-top: 3.4rem !important;
            padding-bottom: 1.5rem !important;
            max-width: 1440px !important;
          }
          /* Compact localhost-style top bar & scenario cards */
          .st-shell-bar {
            display: flex; align-items: center; justify-content: space-between; gap: 12px;
            background: #ffffff; border: 1px solid #e2e8f0; border-radius: 14px;
            padding: 8px 14px; margin-bottom: 10px;
          }
          .st-brand { display: flex; align-items: center; gap: 9px; }
          .st-brand-mark {
            width: 28px; height: 28px; border-radius: 8px;
            background: rgba(79, 70, 229, 0.1); border: 1px solid rgba(79, 70, 229, 0.35);
            color: #4f46e5; display: flex; align-items: center; justify-content: center;
          }
          .st-brand-name { font-size: 14px; font-weight: 700; letter-spacing: -0.02em; color: #0f172a; }
          .st-health-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
          .st-hpill {
            display: inline-flex; align-items: center; gap: 5px;
            padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
            color: #64748b; background: #f1f5f9; border: 1px solid #e2e8f0;
          }
          .st-hdot { width: 6px; height: 6px; border-radius: 50%; background: #059669; }
          .st-hdot.off { background: #cbd5e1; }
          /* Sleek button & uploader polish */
          div[data-testid="stFileUploader"] section {
            padding: 6px 12px !important; min-height: 46px !important;
            border-radius: 12px !important; background: #ffffff !important;
            border: 1px dashed #cbd5e1 !important;
          }
          div.stButton > button {
            border-radius: 11px !important; font-size: 12px !important; font-weight: 600 !important;
            border: 1px solid #e2e8f0 !important; background: #ffffff !important; color: #0f172a !important;
            padding: 6px 10px !important; min-height: 36px !important;
          }
          div.stButton > button:hover {
            border-color: rgba(79, 70, 229, 0.45) !important; background: #f1f5f9 !important;
          }
          div.stButton > button[kind="primary"] {
            background: #059669 !important; border-color: #059669 !important; color: #ffffff !important;
          }
          /* Live pipeline bar & KPI cards in Streamlit canvas */
          .st-pipe-bar {
            background: #ffffff; border: 1px solid #e2e8f0; border-radius: 14px;
            padding: 8px 12px; margin: 8px 0 10px;
          }
          .st-pipe-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
          .st-pipe-title { font-size: 12px; font-weight: 700; color: #0f172a; }
          .st-pipe-ms {
            font-family: ui-monospace, monospace; font-size: 10.5px; padding: 1px 7px;
            border-radius: 999px; background: #f1f5f9; color: #64748b; border: 1px solid #e2e8f0;
          }
          .st-chips { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
          .st-chip {
            padding: 2px 8px; border-radius: 999px; font-size: 10.5px; font-weight: 600;
            border: 1px solid #e2e8f0; background: #f8fafc; color: #64748b;
          }
          .st-chip.done { border-color: #a7f3d0; color: #059669; background: #ecfdf5; }
          .st-chip.warn { border-color: #fde68a; color: #b45309; background: #fffbeb; }
          .st-chip.fail { border-color: #fecdd3; color: #e11d48; background: #fff1f2; }
          .st-chip.running { border-color: #4f46e5; color: #4f46e5; background: rgba(79,70,229,0.1); }
          .st-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }
          .st-kpi { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 14px; padding: 12px 14px; }
          .st-kpi-lbl { font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; }
          .st-kpi-val { font-size: 22px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _ensure_samples_exist() -> None:
    if not (SAMPLES_DIR / "INV-2026-8841_Apex_Cloud_Clean.pdf").exists():
        from scripts.generate_samples import main as gen_samples
        gen_samples()


@st.cache_resource
def _get_db() -> LedgerDB:
    _ensure_samples_exist()
    return LedgerDB()


def _init_api_key_from_secrets() -> None:
    if not os.getenv("GEMINI_API_KEY"):
        try:
            key = st.secrets.get("GEMINI_API_KEY") or st.secrets.get("GOOGLE_API_KEY")
            if key:
                os.environ["GEMINI_API_KEY"] = str(key)
        except Exception:
            pass


def _page_data_uri(img_path: Path) -> str:
    raw = img_path.read_bytes()
    if len(raw) > 350_000:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=86, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _render_pipeline_html(title: str, elapsed_ms: int, stage_map: Dict[str, Dict[str, Any]], logs: List[str]) -> str:
    chips = []
    for sid, label in STAGE_LABELS:
        st_rec = stage_map.get(sid) or {}
        status = (st_rec.get("status") or "PENDING").lower()
        ms = st_rec.get("durationMs")
        ms_txt = f" · {ms}ms" if ms is not None else ""
        chips.append(f'<span class="st-chip {html.escape(status)}">{html.escape(label)}{html.escape(ms_txt)}</span>')
    log_html = ""
    if logs:
        lines = "".join(f"<div>{html.escape(line)}</div>" for line in logs)
        log_html = (
            f'<details style="margin-top:6px;font-size:11px;color:#475569;">'
            f'<summary style="cursor:pointer;font-weight:600;">Execution Logs ({len(logs)})</summary>'
            f'<div style="margin-top:6px;background:#0f172a;color:#e2e8f0;border-radius:8px;padding:8px 10px;'
            f'font-family:ui-monospace,monospace;font-size:11px;max-height:140px;overflow-y:auto;">{lines}</div>'
            f"</details>"
        )
    return (
        f'<div class="st-pipe-bar"><div class="st-pipe-row">'
        f'<div style="display:flex;align-items:center;gap:8px;">'
        f'<span class="st-pipe-title">{html.escape(title)}</span>'
        f'<span class="st-pipe-ms">{int(elapsed_ms)} ms</span></div>'
        f'<div class="st-chips">{"".join(chips)}</div>'
        f"</div>{log_html}</div>"
    )


def _run_file(db: LedgerDB, file_path: str, use_llm: bool) -> Dict[str, Any]:
    orch = APInvoiceOrchestrator(db=db, cache_root=CACHE_DIR, use_llm=use_llm)
    slot = st.empty()
    stage_map: Dict[str, Dict[str, Any]] = {}
    logs: List[str] = []
    total_ms = 0
    fname = Path(file_path).name
    final_res: Optional[Dict[str, Any]] = None

    slot.markdown(_render_pipeline_html(f"Running {fname}...", 0, stage_map, logs), unsafe_allow_html=True)
    for ev in orch.run_stream(file_path, use_llm=use_llm, book_if_approved=True):
        etype = ev.get("type")
        if etype == "stage_start":
            sid = ev.get("stageId", "")
            stage_map[sid] = {"status": "RUNNING", "durationMs": None}
            slot.markdown(_render_pipeline_html(f"Running {fname}...", total_ms, stage_map, logs), unsafe_allow_html=True)
        elif etype == "stage_complete":
            sid = ev.get("stageId", "")
            dur = int(ev.get("durationMs") or 0)
            total_ms += dur
            stage_map[sid] = {"status": ev.get("status", "DONE"), "durationMs": dur}
            for ln in ev.get("logs") or []:
                logs.append(f"[{sid}] {ln}")
            slot.markdown(_render_pipeline_html(f"Running {fname}...", total_ms, stage_map, logs), unsafe_allow_html=True)
        elif etype == "pipeline_complete":
            final_res = ev["result"]
            st.session_state["last_logs"] = logs

    assert final_res is not None
    dec_st = (final_res.get("decision") or {}).get("status", "")
    slot.markdown(
        _render_pipeline_html(f"{final_res['document']['filename']} · {dec_st}", final_res.get("durationMs") or total_ms, stage_map, logs),
        unsafe_allow_html=True,
    )
    return final_res


def _build_split_viewer_html(run: Dict[str, Any]) -> str:
    """Render the exact localhost Split-Viewer (`static/styles.css` + interactive JS highlights)."""
    payload = json.loads(json.dumps(run))
    doc = payload.get("document") or {}
    sha = doc.get("sha256", "")
    for pg in doc.get("pages") or []:
        pno = pg.get("pageNo", 1)
        img_path = CACHE_DIR / "renders" / sha / f"page_{pno}.png"
        if img_path.exists():
            pg["imageUrl"] = _page_data_uri(img_path)

    run_json = json.dumps(payload).replace("</", "<\\/")
    shared_css = _load_shared_css()

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<style>
{shared_css}
html, body {{ background: transparent; padding: 0; margin: 0; overflow: hidden; }}
.elig-doc-panel, .elig-criteria-panel {{ height: 740px; max-height: none; }}
</style>
</head>
<body>
<div id="root"></div>
<script>
const RUN = {run_json};
const state = {{
  viewMode: "split",
  activeCategory: "ALL",
  expandedKeys: new Set(),
  expandedRules: new Set(),
  activeCitationId: null,
  pdfZoom: 1.0,
  pdfPage: 1,
}};

function esc(v) {{
  return String(v ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}}

function fmtUsd(val, currency = "USD") {{
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const num = Number(val);
  const sym = {{ INR: "₹", EUR: "€", GBP: "£" }}[String(currency || "USD").toUpperCase()] || "$";
  return `${{num < 0 ? "-" : ""}}${{sym}}${{Math.abs(num).toLocaleString("en-US", {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }})}}`;
}}

function decisionMeta(status) {{
  const map = {{
    AUTO_APPROVED: {{ label: "AUTO APPROVED", banner: "APPROVED", st: "VERIFIED" }},
    APPROVED_WITH_TOLERANCE: {{ label: "APPROVED · TOLERANCE", banner: "APPROVED", st: "VERIFIED" }},
    MANUALLY_APPROVED: {{ label: "CONTROLLER APPROVED", banner: "APPROVED", st: "VERIFIED" }},
    ESCALATE_REVIEW: {{ label: "ESCALATE · REVIEW", banner: "REVIEW", st: "WARN" }},
    HOLD_MISSING_INFO: {{ label: "HOLD · MISSING INFO", banner: "HOLD", st: "WARN" }},
    REJECTED: {{ label: "REJECTED", banner: "REJECTED", st: "FAIL" }},
    MANUALLY_REJECTED: {{ label: "CONTROLLER REJECTED", banner: "REJECTED", st: "FAIL" }},
  }};
  return map[status] || {{ label: status || "UNKNOWN", banner: "REVIEW", st: "WARN" }};
}}

function docCitations() {{
  return (RUN.citations || []).filter((c) => c.pageNumber && (c.rects || []).length > 0);
}}

function renderActiveCitationBar(dCits) {{
  if (!dCits.length) return "";
  const idx = dCits.findIndex((c) => c.id === state.activeCitationId);
  const active = idx >= 0 ? dCits[idx] : null;
  return `
    <div class="elig-active-bar">
      <button type="button" class="elig-step" id="btn-cit-prev" ${{dCits.length <= 1 ? "disabled" : ""}}>&#8249;</button>
      <div class="elig-active-info">
        ${{active ? `
          <div class="elig-active-title">${{esc(active.label)}}</div>
          <div class="elig-active-meta"><span class="elig-active-value">${{esc(active.value)}} · </span>p.${{active.pageNumber}} · ${{idx + 1}} of ${{dCits.length}}</div>
        ` : `
          <div class="elig-active-title">${{dCits.length}} fields cited</div>
          <div class="elig-active-meta">Tap a field or highlight</div>
        `}}
      </div>
      <button type="button" class="elig-step" id="btn-cit-next" ${{dCits.length <= 1 ? "disabled" : ""}}>&#8250;</button>
    </div>
  `;
}}

function renderPdfPages() {{
  const scroll = document.getElementById("pdf-scroll");
  if (!scroll) return;
  const pages = RUN.document?.pages || [];
  const cits = RUN.citations || [];
  const baseWidth = Math.round(520 * state.pdfZoom);

  scroll.innerHTML = pages.map((pg) => {{
    const aspect = pg.widthPx && pg.heightPx ? `aspect-ratio:${{pg.widthPx}} / ${{pg.heightPx}};` : "";
    const pageCits = cits.filter((c) => c.pageNumber === pg.pageNo && (c.rects || []).length > 0);
    const piecesHtml = pageCits.flatMap((c) =>
      (c.rects || []).map((r) => `
        <div class="elig-hl ${{c.status === "CONFLICT" ? "is-conflict" : ""}} ${{state.activeCitationId === c.id ? "is-active" : ""}}"
             data-cit-id="${{esc(c.id)}}"
             title="${{esc(c.label)}}: ${{esc(c.value)}}"
             style="left:${{(r.x * 100).toFixed(2)}}%;top:${{(r.y * 100).toFixed(2)}}%;width:${{(r.w * 100).toFixed(2)}}%;height:${{(r.h * 100).toFixed(2)}}%;"></div>
      `)
    ).join("");
    const barsHtml = pageCits.map((c) => {{
      const ys = (c.rects || []).map((r) => r.y);
      const yEnds = (c.rects || []).map((r) => r.y + r.h);
      if (!ys.length) return "";
      const top = Math.min(...ys);
      const h = Math.max(0.012, Math.max(...yEnds) - top);
      return `<button type="button" class="elig-hl-bar ${{state.activeCitationId === c.id ? "is-active" : ""}}" data-cit-id="${{esc(c.id)}}" style="top:${{(top * 100).toFixed(2)}}%;height:${{(h * 100).toFixed(2)}}%;" title="${{esc(c.label)}}"><span></span></button>`;
    }}).join("");

    return `
      <div class="pdf-page-container" id="pdf-page-${{pg.pageNo}}" style="width:${{baseWidth}}px;${{aspect}}">
        <div class="pdf-page-tag">${{pg.pageNo}} / ${{pages.length}}</div>
        ${{pg.imageUrl ? `<img src="${{pg.imageUrl}}" alt="Page ${{pg.pageNo}}" />` : `<pre style="padding:16px;">${{esc(pg.textPreview)}}</pre>`}}
        <div class="elig-hl-layer">${{piecesHtml}}${{barsHtml}}</div>
      </div>
    `;
  }}).join("");

  scroll.querySelectorAll("[data-cit-id]").forEach((el) => {{
    el.addEventListener("click", () => focusCitation(el.dataset.citId, false));
  }});
}}

function renderLinesAndPoSection() {{
  const match = RUN.matching || {{}};
  const ext = RUN.extraction || {{}};
  const curCode = ext.currency || "USD";
  const recs = match.lineReconciliation || [];
  const lineCits = (RUN.citations || []).filter((c) => c.field.startsWith("line_"));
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
        <span class="mono" style="font-size:11px;color:var(--ex-muted);">${{recs.length}}</span>
      </div>
      ${{poTot > 0 ? `
        <div class="po-mini" style="margin-bottom:8px;">
          <div style="display:flex;justify-content:space-between;gap:8px;">
            <strong>${{esc(match.poNumber)}} (${{esc(match.poMatchKind)}})</strong>
            <span class="mono">Rem: ${{fmtUsd(rem, curCode)}} · Var: ${{match.varianceAmount !== null ? `${{fmtUsd(match.varianceAmount, curCode)}} (${{match.variancePct >= 0 ? "+" : ""}}${{match.variancePct}}%)` : "—"}}</span>
          </div>
          <div class="progress-track">
            <div class="progress-prior" style="width:${{pPrior.toFixed(1)}}%"></div>
            <div class="progress-current" style="width:${{pCur.toFixed(1)}}%"></div>
            ${{pOver > 0 ? `<div class="progress-over" style="width:${{pOver.toFixed(1)}}%"></div>` : ""}}
          </div>
        </div>
      ` : ""}}
      <div class="elig-rows-stack">
        ${{recs.map((r, i) => {{
          const cit = lineCits[i];
          const citId = cit ? cit.id : "";
          const isAct = citId && state.activeCitationId === citId;
          const sub = r.poSku ? `${{r.poSku}}: ${{r.poDescription}}` : (r.matchedPoLines ? `Bundled → ${{r.matchedPoLines.length}} PO lines` : (r.note || ""));
          return `
            <div class="elig-stat-row ${{isAct ? "is-active" : ""}}" ${{citId ? `data-line-cit="${{esc(citId)}}"` : ""}}>
              <div class="elig-row-main">
                <div class="elig-row-title">${{esc(r.invoiceDescription)}}</div>
                <div class="elig-row-sub">${{esc(sub)}}</div>
              </div>
              <div class="elig-row-right">
                <span class="mono" style="font-weight:700;">${{fmtUsd(r.invoiceAmount, curCode)}}</span>
                <span class="elig-status" data-status="${{esc(r.matchStatus)}}">${{esc(r.matchStatus)}}</span>
              </div>
            </div>
          `;
        }}).join("")}}
      </div>
    </div>
  `;
}}

function renderRulesSection(rules) {{
  return `
    <div>
      <div class="elig-sec-head">
        <span class="elig-sec-label"><span class="dot dot-emerald"></span>Policy rules</span>
        <span class="mono" style="font-size:11px;color:var(--ex-muted);">${{rules.length}}</span>
      </div>
      <div class="elig-rows-stack">
        ${{rules.map((r) => {{
          const isOpen = state.expandedRules.has(r.rule_id);
          return `
            <div class="elig-stat-row" data-rule-id="${{esc(r.rule_id)}}">
              <div class="elig-row-main">
                <div class="elig-row-title">${{esc(r.rule_id)}} · ${{esc(r.name)}}</div>
                <div class="elig-row-sub">${{esc(r.actual)}}${{isOpen ? ` — ${{esc(r.rationale)}}` : ""}}</div>
              </div>
              <div class="elig-row-right">
                <span class="elig-status" data-status="${{esc(r.status)}}">${{esc(r.status)}}</span>
              </div>
            </div>
          `;
        }}).join("")}}
      </div>
    </div>
  `;
}}

function renderOutputSection() {{
  const draft = RUN.decision?.draftCommunication || {{}};
  const bodyTxt = typeof draft.body === "string" ? draft.body : JSON.stringify(draft.body || {{}}, null, 2);
  const ai = RUN.aiDiagnostics || {{}};
  return `
    <div>
      <div class="elig-sec-head">
        <span class="elig-sec-label"><span class="dot dot-amber"></span>${{esc(draft.title || "Output")}}</span>
      </div>
      ${{typeof draft.body === "string" ? `<div class="email-box">${{esc(bodyTxt)}}</div>` : `<pre class="code-box">${{esc(bodyTxt)}}</pre>`}}
      <div class="po-mini" style="margin-top:8px;">
        <strong>Grounding Diagnostics:</strong>
        <span class="mono">status=${{esc(ai.status || "n/a")}} · ${{(ai.groundedFields || []).length}} grounded · ${{(ai.rejectedClaims || []).length}} rejected</span>
      </div>
    </div>
  `;
}}

function renderCriteriaStudio() {{
  const dec = RUN.decision || {{}};
  const match = RUN.matching || {{}};
  const dmeta = decisionMeta(dec.status);
  const keyCits = (RUN.citations || []).filter((c) => !c.field.startsWith("line_"));
  const lineCits = (RUN.citations || []).filter((c) => c.field.startsWith("line_"));
  const rules = dec.rules || [];
  const tabs = [
    {{ key: "ALL", label: "All", cnt: keyCits.length + lineCits.length }},
    {{ key: "FIELDS", label: "Fields", cnt: keyCits.length }},
    {{ key: "LINES", label: "Lines & PO", cnt: (match.lineReconciliation || []).length }},
    {{ key: "RULES", label: "Rules", cnt: rules.length }},
    {{ key: "OUTPUT", label: "Output", cnt: 1 }},
  ];
  const showFields = state.activeCategory === "ALL" || state.activeCategory === "FIELDS";
  const showLines = state.activeCategory === "ALL" || state.activeCategory === "LINES";
  const showRules = state.activeCategory === "ALL" || state.activeCategory === "RULES";
  const showOutput = state.activeCategory === "OUTPUT";

  return `
    <div class="elig-cat-bar">
      ${{tabs.map((t) => `
        <button type="button" class="elig-cat-btn ${{state.activeCategory === t.key ? "active" : ""}}" data-cat="${{t.key}}">
          <span>${{t.label}}</span><span class="elig-cat-cnt">(${{t.cnt}})</span>
        </button>
      `).join("")}}
    </div>
    <div class="elig-criteria-list">
      <div class="verdict-strip ${{dmeta.banner}}">
        <div class="verdict-left">
          <div class="verdict-pills">
            <span class="elig-status" data-status="${{dmeta.st}}">${{esc(dmeta.label)}}</span>
            <span class="mono-pill">${{Math.round((dec.confidenceScore || 0) * 100)}}% ${{esc(dec.confidenceGrade)}}</span>
            ${{match.poNumber ? `<span class="mono-pill">${{esc(match.poNumber)}} · ${{esc(match.poMatchKind)}}</span>` : ""}}
            ${{RUN.bookedToLedger ? `<span class="elig-status" data-status="VERIFIED">Booked</span>` : ""}}
          </div>
          <div class="verdict-line">${{esc(dec.summary)}}</div>
        </div>
      </div>

      ${{showFields && keyCits.length ? `
        <div>
          <div class="elig-sec-head"><span class="elig-sec-label"><span class="dot dot-indigo"></span>Key extracted fields</span></div>
          <div class="elig-key-list">
            ${{keyCits.map((c) => {{
              const isOpen = state.expandedKeys.has(c.id);
              const isAct = state.activeCitationId === c.id;
              const valCls = c.status === "MISSING" || c.status === "CONFLICT" ? "is-conflict" : c.status === "INFERRED" ? "is-inferred" : "";
              return `
                <div class="elig-key-row ${{isAct ? "is-active" : ""}}">
                  <button type="button" class="elig-key-head" data-key-cit="${{esc(c.id)}}">
                    <span class="elig-key-label">${{esc(c.label)}}</span>
                    <span class="elig-key-value ${{valCls}}">${{esc(c.value)}}</span>
                    <svg class="elig-key-chevron ${{isOpen ? "is-open" : ""}}" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"/></svg>
                  </button>
                  ${{isOpen ? `
                    <div class="elig-key-body">
                      ${{c.highlightText ? `<p class="elig-key-clause">"${{esc(c.highlightText)}}"</p>` : ""}}
                      <div class="elig-src">
                        ${{c.pageNumber ? `<span class="elig-src-page">p.${{c.pageNumber}}</span><span class="elig-src-sep">·</span>` : ""}}
                        <span class="elig-src-doc">${{esc(c.source)}}</span>
                        <span class="elig-status" data-status="${{esc(c.status)}}" style="margin-left:auto;">${{esc(c.status)}}</span>
                      </div>
                    </div>
                  ` : ""}}
                </div>
              `;
            }}).join("")}}
          </div>
        </div>
      ` : ""}}

      ${{showLines ? renderLinesAndPoSection() : ""}}
      ${{showRules ? renderRulesSection(rules) : ""}}
      ${{showOutput ? renderOutputSection() : ""}}
    </div>
  `;
}}

function focusCitation(citId, scrollPdf = true) {{
  state.activeCitationId = citId;
  const cit = (RUN.citations || []).find((c) => c.id === citId);
  if (cit?.pageNumber) state.pdfPage = cit.pageNumber;
  render();
  if (scrollPdf) {{
    const el = document.querySelector(`.elig-hl[data-cit-id="${{citId}}"]`);
    if (el) el.scrollIntoView({{ behavior: "smooth", block: "center" }});
  }}
}}

function stepCit(dCits, delta) {{
  if (!dCits.length) return;
  const cur = dCits.findIndex((c) => c.id === state.activeCitationId);
  const next = cur < 0 ? 0 : (cur + delta + dCits.length) % dCits.length;
  focusCitation(dCits[next].id, true);
}}

function render() {{
  const root = document.getElementById("root");
  const doc = RUN.document || {{}};
  const dec = RUN.decision || {{}};
  const pages = doc.pages || [];
  const dCits = docCitations();
  const warnings = dec.warnings || [];
  const isLow = String(dec.confidenceGrade || "").toUpperCase() === "LOW";
  const pageHlCount = dCits.filter((c) => c.pageNumber === state.pdfPage).length;
  const showDoc = state.viewMode !== "criteria";
  const showCriteria = state.viewMode !== "pdf";
  const colCls = state.viewMode === "split" ? "elig-col-6" : "elig-col-12";

  root.innerHTML = `
    <div class="elig-wrap">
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
            <button type="button" class="elig-mode-btn ${{state.viewMode === "split" ? "active" : ""}}" data-mode="split">Split View</button>
            <button type="button" class="elig-mode-btn ${{state.viewMode === "criteria" ? "active" : ""}}" data-mode="criteria">Fields</button>
            <button type="button" class="elig-mode-btn ${{state.viewMode === "pdf" ? "active" : ""}}" data-mode="pdf">Document</button>
          </div>
        </div>
      </div>

      ${{(warnings.length || isLow) ? `
        <details class="elig-warn-details">
          <summary>Source review needed ${{isLow ? `<span class="elig-status" style="margin-left:6px;">Low confidence</span>` : ""}}</summary>
          ${{warnings.length ? `<ul>${{warnings.map((w) => `<li>${{esc(w)}}</li>`).join("")}}</ul>` : ""}}
        </details>
      ` : ""}}

      <div class="elig-grid">
        ${{showDoc ? `
          <div class="elig-doc-panel ${{colCls}}">
            <div class="elig-doc-toolbar">
              <div class="elig-doc-pick">
                <span class="elig-doc-pill" title="${{esc(doc.filename)}}">${{esc(doc.filename)}}</span>
                ${{pageHlCount ? `<span class="elig-hl-count"><span class="elig-hl-dot"></span>${{pageHlCount}} on page</span>` : ""}}
              </div>
              <div class="elig-doc-nav">
                <div class="elig-seg">
                  <button id="btn-prev-page" type="button" ${{state.pdfPage <= 1 ? "disabled" : ""}}>&larr;</button>
                  <span>${{state.pdfPage}} / ${{Math.max(1, pages.length)}}</span>
                  <button id="btn-next-page" type="button" ${{state.pdfPage >= pages.length ? "disabled" : ""}}>&rarr;</button>
                </div>
                <div class="elig-seg">
                  <button id="btn-zoom-out" type="button">-</button>
                  <span id="lbl-zoom">${{Math.round(state.pdfZoom * 100)}}%</span>
                  <button id="btn-zoom-in" type="button">+</button>
                </div>
              </div>
            </div>
            <div id="pdf-scroll" class="elig-pdf-scroll"></div>
            ${{renderActiveCitationBar(dCits)}}
          </div>
        ` : ""}}
        ${{showCriteria ? `<div class="elig-criteria-panel ${{colCls}}">${{renderCriteriaStudio()}}</div>` : ""}}
      </div>
    </div>
  `;

  if (showDoc) renderPdfPages();
  root.querySelectorAll("[data-mode]").forEach((b) => b.addEventListener("click", () => {{ state.viewMode = b.dataset.mode; render(); }}));
  root.querySelectorAll("[data-cat]").forEach((b) => b.addEventListener("click", () => {{ state.activeCategory = b.dataset.cat; render(); }}));
  root.querySelectorAll("[data-key-cit]").forEach((b) => b.addEventListener("click", () => {{
    const id = b.dataset.keyCit;
    if (state.expandedKeys.has(id)) state.expandedKeys.delete(id);
    else state.expandedKeys.add(id);
    focusCitation(id, true);
  }}));
  root.querySelectorAll("[data-line-cit]").forEach((r) => r.addEventListener("click", () => focusCitation(r.dataset.lineCit, true)));
  root.querySelectorAll("[data-rule-id]").forEach((r) => r.addEventListener("click", () => {{
    const rid = r.dataset.ruleId;
    if (state.expandedRules.has(rid)) state.expandedRules.delete(rid);
    else state.expandedRules.add(rid);
    render();
  }}));
  document.getElementById("btn-prev-page")?.addEventListener("click", () => {{ if (state.pdfPage > 1) {{ state.pdfPage--; render(); }} }});
  document.getElementById("btn-next-page")?.addEventListener("click", () => {{ if (state.pdfPage < pages.length) {{ state.pdfPage++; render(); }} }});
  document.getElementById("btn-zoom-out")?.addEventListener("click", () => {{
    state.pdfZoom = Math.max(0.65, Number((state.pdfZoom - 0.15).toFixed(2)));
    document.getElementById("lbl-zoom").textContent = `${{Math.round(state.pdfZoom * 100)}}%`;
    renderPdfPages();
  }});
  document.getElementById("btn-zoom-in")?.addEventListener("click", () => {{
    state.pdfZoom = Math.min(1.75, Number((state.pdfZoom + 0.15).toFixed(2)));
    document.getElementById("lbl-zoom").textContent = `${{Math.round(state.pdfZoom * 100)}}%`;
    renderPdfPages();
  }});
  document.getElementById("btn-cit-prev")?.addEventListener("click", () => stepCit(dCits, -1));
  document.getElementById("btn-cit-next")?.addEventListener("click", () => stepCit(dCits, 1));
}}

render();
</script>
</body>
</html>"""


def main() -> None:
    _init_api_key_from_secrets()
    _inject_shell_css()
    db = _get_db()

    ocr_ok = bool(shutil.which("tesseract"))
    gem_ok = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))

    h1, h2 = st.columns([5.5, 1])
    h1.markdown(
        f"""
        <div class="st-shell-bar">
          <div class="st-brand">
            <div class="st-brand-mark">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><path d="m9 15 2 2 4-4"/>
              </svg>
            </div>
            <span class="st-brand-name">AP Invoice Extractor · PS-1</span>
          </div>
          <div class="st-health-row">
            <span class="st-hpill"><span class="st-hdot"></span>PyMuPDF</span>
            <span class="st-hpill"><span class="st-hdot {"" if ocr_ok else "off"}"></span>OCR</span>
            <span class="st-hpill"><span class="st-hdot {"" if gem_ok else "off"}"></span>Gemini</span>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    with h2:
        st.markdown('<div style="padding-top:4px;"></div>', unsafe_allow_html=True)
        if st.button("Reset Demo", use_container_width=True):
            db.reset_demo_ledger(clear_runs=True)
            st.session_state.pop("current_run", None)
            st.session_state.pop("last_logs", None)
            st.session_state.pop("last_upload_sig", None)
            st.rerun()

    tab_wb, tab_runs, tab_ledger, tab_policy = st.tabs(["Workbench", "Runs", "Ledger", "Policy"])

    with tab_wb:
        c_up, c_ai = st.columns([4.6, 1])
        uploaded = c_up.file_uploader(
            "Drop PDF / Image",
            type=["pdf", "png", "jpg", "jpeg", "heic", "heif", "webp"],
            label_visibility="collapsed",
        )
        use_llm = c_ai.toggle("Gemini AI", value=gem_ok)

        samples = [
            ("Happy Path ($19.98K)", "INV-2026-8841_Apex_Cloud_Clean.pdf"),
            ("Scan + Split PO ($10.14K)", "INV-NF-9023_Northstar_Freight_Scan.pdf"),
            ("Implied PO + Tax ($13.75K)", "INV-VGD-4410_Vanguard_Bundled_ImpliedPO.pdf"),
            ("Missing Data (Hold)", "PROFORMA_Summit_Hardware_Missing_Fields.pdf"),
            ("Over-Bill +18.5% (Reject)", "INV-2026-7710_Meridian_Overbill.pdf"),
            ("Duplicate (Reject)", "INV-NF-8801_Northstar_Duplicate.pdf"),
        ]
        cols = st.columns(6)
        chosen_sample: Optional[str] = None
        for idx, (label, fname) in enumerate(samples):
            if cols[idx].button(label, use_container_width=True):
                chosen_sample = fname

        if chosen_sample:
            st.session_state["current_run"] = _run_file(db, str(SAMPLES_DIR / chosen_sample), use_llm)
        elif uploaded is not None:
            sig = f"{uploaded.name}:{uploaded.size}"
            if st.session_state.get("last_upload_sig") != sig:
                st.session_state["last_upload_sig"] = sig
                with tempfile.NamedTemporaryFile(suffix=Path(uploaded.name).suffix, delete=False) as tf:
                    tf.write(uploaded.getvalue())
                    tmp_path = tf.name
                st.session_state["current_run"] = _run_file(db, tmp_path, use_llm)

        run = st.session_state.get("current_run")
        if run:
            if not chosen_sample and not uploaded:
                # Re-display completed stage bar on reruns (e.g., after Approve & Book)
                s_map = {s["stageId"]: s for s in (run.get("stages") or [])}
                dec_st = (run.get("decision") or {}).get("status", "")
                st.markdown(
                    _render_pipeline_html(
                        f"{run['document']['filename']} · {dec_st}",
                        run.get("durationMs") or 0,
                        s_map,
                        st.session_state.get("last_logs") or [],
                    ),
                    unsafe_allow_html=True,
                )

            dec_status = (run.get("decision") or {}).get("status")
            if dec_status == "ESCALATE_REVIEW" and not run.get("bookedToLedger"):
                b1, b2, _ = st.columns([1.2, 1.2, 4])
                if b1.button("Approve & Book", type="primary", use_container_width=True):
                    st.session_state["current_run"] = db.approve_escalated_run(run["runId"])
                    st.rerun()
                if b2.button("Reject Escalation", use_container_width=True):
                    run["decision"]["status"] = "MANUALLY_REJECTED"
                    db.save_run(run, booked_to_ledger=False)
                    st.session_state["current_run"] = run
                    st.rerun()

            viewer_html = _build_split_viewer_html(run)
            has_warnings = bool((run.get("decision") or {}).get("warnings") or (run.get("decision") or {}).get("confidenceGrade") == "LOW")
            components.html(viewer_html, height=865 if has_warnings else 825, scrolling=False)
        else:
            st.markdown(
                """
                <div style="height:220px;border-radius:16px;border:1px dashed #cbd5e1;background:#ffffff;color:#64748b;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;font-size:13px;font-weight:600;margin-top:8px;">
                  <span>Select a sample above or drop an invoice PDF / photo</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

    with tab_runs:
        runs = db.list_runs()
        approved = sum(1 for r in runs if r["decision"] in ("AUTO_APPROVED", "APPROVED_WITH_TOLERANCE", "MANUALLY_APPROVED"))
        review_hold = sum(1 for r in runs if r["decision"] in ("ESCALATE_REVIEW", "HOLD_MISSING_INFO"))
        rejected = sum(1 for r in runs if r["decision"] in ("REJECTED", "MANUALLY_REJECTED"))
        st.markdown(
            f"""
            <div class="st-kpis">
              <div class="st-kpi"><div class="st-kpi-lbl">Processed</div><div class="st-kpi-val">{len(runs)}</div></div>
              <div class="st-kpi"><div class="st-kpi-lbl">Approved</div><div class="st-kpi-val" style="color:#059669;">{approved}</div></div>
              <div class="st-kpi"><div class="st-kpi-lbl">Review / Hold</div><div class="st-kpi-val" style="color:#b45309;">{review_hold}</div></div>
              <div class="st-kpi"><div class="st-kpi-lbl">Rejected</div><div class="st-kpi-val" style="color:#e11d48;">{rejected}</div></div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        if not runs:
            st.info("No runs recorded yet.")
        else:
            st.dataframe(
                [
                    {
                        "Time": (r["created_at"] or "")[11:19],
                        "Invoice": r["invoice_number"] or "MISSING",
                        "Vendor": r["vendor_name"] or "Unknown",
                        "PO": r["po_number"] or "—",
                        "Total": format_usd(r["extracted_total"]),
                        "Decision": r["decision"],
                        "Confidence": f"{round((r['confidence_score'] or 0) * 100)}%",
                        "ms": r["duration_ms"],
                    }
                    for r in runs
                ],
                use_container_width=True,
                hide_index=True,
            )

    with tab_ledger:
        st.caption("Purchase Orders")
        for po in db.list_purchase_orders():
            with st.expander(f"{po['po_number']} · {po['vendor_name']} — {po['status']} (Rem: {format_usd(po['remaining_total'])})"):
                st.dataframe(po["lines"], use_container_width=True, hide_index=True)
        c1, c2 = st.columns(2)
        with c1:
            st.caption("Vendors")
            st.dataframe(db.list_vendors(), use_container_width=True, hide_index=True)
        with c2:
            st.caption("Settled Invoices")
            st.dataframe(db.list_settled_invoices(), use_container_width=True, hide_index=True)

    with tab_policy:
        pol = db.get_policy()
        with st.form("pol_form"):
            c1, c2 = st.columns(2)
            auto_pct = c1.number_input("Auto Variance %", value=float(pol.get("auto_approve_max_pct", 2.0)))
            auto_abs = c2.number_input("Auto Cap ($)", value=float(pol.get("auto_approve_max_abs_usd", 500.0)))
            esc_pct = c1.number_input("Reject Above %", value=float(pol.get("escalate_max_pct", 5.0)))
            esc_abs = c2.number_input("Reject Above ($)", value=float(pol.get("escalate_max_abs_usd", 2500.0)))
            allow_imp = st.checkbox("Auto-approve implied PO", value=bool(pol.get("allow_implied_po_auto_approve", False)))
            allow_bun = st.checkbox("Auto-approve bundled lines", value=bool(pol.get("allow_bundled_lines_auto_approve", False)))
            if st.form_submit_button("Save"):
                db.update_policy({
                    "auto_approve_max_pct": auto_pct,
                    "auto_approve_max_abs_usd": auto_abs,
                    "escalate_max_pct": esc_pct,
                    "escalate_max_abs_usd": esc_abs,
                    "allow_implied_po_auto_approve": allow_imp,
                    "allow_bundled_lines_auto_approve": allow_bun,
                })
                st.success("Policy saved")


if __name__ == "__main__":
    main()
