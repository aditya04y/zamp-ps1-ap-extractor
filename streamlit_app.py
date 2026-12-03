"""Streamlit Cloud / Local Deployment Entrypoint for the Zamp PS-1 AP Invoice Extractor."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import streamlit as st
from PIL import Image, ImageDraw

from app.db import LedgerDB
from app.pipeline.orchestrator import APInvoiceOrchestrator
from app.pipeline.pattern_engine import format_usd

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
SAMPLES_DIR = BASE_DIR / "sample_data" / "invoices"

st.set_page_config(
    page_title="AP Invoice Extractor · PS-1",
    page_icon="📄",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Minimal CSS aligned with tender_extraction split-viewer tokens
st.markdown(
    """
    <style>
      .block-container { padding-top: 1.2rem; padding-bottom: 2rem; max-width: 1400px; }
      div[data-testid="stExpander"] details { border-radius: 12px; border-color: #e2e8f0; background: #ffffff; }
      .verdict-box { padding: 10px 14px; border-radius: 12px; border: 1px solid #e2e8f0; margin-bottom: 10px; font-size: 13px; }
      .verdict-ok { background: #ecfdf5; border-color: #a7f3d0; color: #065f46; }
      .verdict-warn { background: #fffbeb; border-color: #fde68a; color: #92400e; }
      .verdict-bad { background: #fff1f2; border-color: #fecdd3; color: #9f1239; }
      .key-pill { display:inline-block; padding:1px 8px; border-radius:999px; font-size:11px; font-weight:700; }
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


def _render_highlighted_page(image_path: str, page_no: int, citations: List[Dict[str, Any]], active_cit_id: Optional[str]) -> Image.Image:
    im = Image.open(image_path).convert("RGBA")
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = im.size

    for cit in citations:
        if cit.get("pageNumber") != page_no or not cit.get("rects"):
            continue
        is_act = cit.get("id") == active_cit_id
        is_conflict = cit.get("status") in ("CONFLICT", "MISSING")
        fill = (254, 205, 211, 140) if is_conflict else ((250, 204, 21, 165) if is_act else (254, 240, 138, 120))
        stroke = (225, 29, 72, 240) if is_conflict else (79, 70, 229, 240)
        rects = cit["rects"]
        for r in rects:
            x0, y0 = r["x"] * w, r["y"] * h
            x1, y1 = (r["x"] + r["w"]) * w, (r["y"] + r["h"]) * h
            draw.rectangle([x0, y0, x1, y1], fill=fill)
            if is_act or is_conflict:
                draw.line([x0, y1, x1, y1], fill=stroke, width=max(3, int(h * 0.0025)))
        # Left margin bar
        ys = [r["y"] * h for r in rects]
        ye = [(r["y"] + r["h"]) * h for r in rects]
        bar_col = (79, 70, 229, 235) if is_act else (234, 179, 8, 190)
        draw.rectangle([max(4, int(w * 0.012)), min(ys), max(9, int(w * 0.017)), max(ye)], fill=bar_col)

    return Image.alpha_composite(im, overlay).convert("RGB")


def _run_file(db: LedgerDB, file_path: str, use_llm: bool) -> Dict[str, Any]:
    orch = APInvoiceOrchestrator(db=db, cache_root=CACHE_DIR, use_llm=use_llm)
    with st.status("Processing invoice...", expanded=True) as status:
        final_res: Optional[Dict[str, Any]] = None
        for ev in orch.run_stream(file_path, use_llm=use_llm, book_if_approved=True):
            etype = ev.get("type")
            if etype == "stage_complete":
                icon = "✅" if ev["status"] == "DONE" else ("⚠️" if ev["status"] == "WARN" else "❌")
                st.write(f"{icon} **{ev['stageId']}** · {ev['durationMs']}ms — {(ev.get('logs') or [''])[0]}")
            elif etype == "pipeline_complete":
                final_res = ev["result"]
        if final_res:
            status.update(label=f"{final_res['document']['filename']} · {final_res['decision']['status']} ({final_res['durationMs']}ms)", state="complete", expanded=False)
    assert final_res is not None
    return final_res


def _render_split_viewer(db: LedgerDB, run: Dict[str, Any]) -> None:
    doc = run.get("document") or {}
    dec = run.get("decision") or {}
    ext = run.get("extraction") or {}
    match = run.get("matching") or {}
    citations = run.get("citations") or []
    doc_cits = [c for c in citations if c.get("pageNumber") and c.get("rects")]

    top_l, top_r = st.columns([2, 1])
    with top_l:
        st.markdown(f"**Invoice Extraction** — `{doc.get('filename', '')}`")
    with top_r:
        mode = st.radio("View", ["Split View", "Fields", "Document"], horizontal=True, label_visibility="collapsed")

    warnings = dec.get("warnings") or []
    if warnings or dec.get("confidenceGrade") == "LOW":
        with st.expander("Source review needed", expanded=False):
            for w in warnings:
                st.write(f"• {w}")

    if mode == "Split View":
        col_doc, col_fields = st.columns([1, 1.05], gap="medium")
    elif mode == "Document":
        col_doc, col_fields = st.container(), None
    else:
        col_doc, col_fields = None, st.container()

    if col_doc is not None:
        with col_doc:
            pages = doc.get("pages") or []
            p_idx = st.session_state.get("page_idx", 0)
            p_idx = max(0, min(p_idx, max(0, len(pages) - 1)))
            if pages:
                pg = pages[p_idx]
                pno = pg["pageNo"]
                img_path = CACHE_DIR / "renders" / doc["sha256"] / f"page_{pno}.png"
                if img_path.exists():
                    rendered = _render_highlighted_page(str(img_path), pno, citations, st.session_state.get("active_cit_id"))
                    st.image(rendered, use_container_width=True)
                else:
                    st.code(pg.get("textPreview", ""))

            if doc_cits:
                cur_id = st.session_state.get("active_cit_id")
                idx = next((i for i, c in enumerate(doc_cits) if c["id"] == cur_id), -1)
                c1, c2, c3 = st.columns([1, 5, 1])
                with c1:
                    if st.button("◀", key="cit_prev", use_container_width=True):
                        nxt = (idx - 1) % len(doc_cits)
                        st.session_state["active_cit_id"] = doc_cits[nxt]["id"]
                        st.rerun()
                with c2:
                    if idx >= 0:
                        act = doc_cits[idx]
                        st.caption(f"**{act['label']}** · {act['value']} · p.{act['pageNumber']} ({idx + 1}/{len(doc_cits)})")
                    else:
                        st.caption(f"{len(doc_cits)} fields cited · tap a field to highlight")
                with c3:
                    if st.button("▶", key="cit_next", use_container_width=True):
                        nxt = 0 if idx < 0 else (idx + 1) % len(doc_cits)
                        st.session_state["active_cit_id"] = doc_cits[nxt]["id"]
                        st.rerun()

    if col_fields is not None:
        with col_fields:
            st_code = dec.get("status", "")
            box_cls = "verdict-ok" if "APPROVED" in st_code else ("verdict-bad" if "REJECTED" in st_code else "verdict-warn")
            conf_pct = round((dec.get("confidenceScore") or 0) * 100)
            st.markdown(
                f"""<div class="verdict-box {box_cls}">
                    <strong>{st_code}</strong> · {conf_pct}% {dec.get('confidenceGrade', '')}
                    {f" · <code>{match['poNumber']}</code> ({match['poMatchKind']})" if match.get('poNumber') else ""}
                    <div style="margin-top:4px;">{dec.get('summary', '')}</div>
                </div>""",
                unsafe_allow_html=True,
            )

            if st_code == "ESCALATE_REVIEW" and not run.get("bookedToLedger"):
                b1, b2 = st.columns(2)
                if b1.button("Approve & Book", type="primary", use_container_width=True):
                    updated = db.approve_escalated_run(run["runId"])
                    st.session_state["current_run"] = updated
                    st.rerun()
                if b2.button("Reject", use_container_width=True):
                    run["decision"]["status"] = "MANUALLY_REJECTED"
                    db.save_run(run, booked_to_ledger=False)
                    st.session_state["current_run"] = run
                    st.rerun()

            cat = st.segmented_control("Section", ["All", "Fields", "Lines & PO", "Rules", "Output"], default="All", label_visibility="collapsed")
            key_cits = [c for c in citations if not c["field"].startswith("line_")]
            line_cits = [c for c in citations if c["field"].startswith("line_")]

            if cat in ("All", "Fields") and key_cits:
                st.caption("KEY EXTRACTED FIELDS")
                for c in key_cits:
                    with st.expander(f"{c['label']}  —  **{c['value']}**", expanded=(st.session_state.get("active_cit_id") == c["id"])):
                        if c.get("highlightText"):
                            st.code(c["highlightText"], language=None)
                        meta_col, btn_col = st.columns([3, 1])
                        meta_col.caption(f"p.{c.get('pageNumber') or '-'} · {c.get('source')} · {c.get('status')}")
                        if c.get("rects") and btn_col.button("Highlight", key=f"hl_{c['id']}"):
                            st.session_state["active_cit_id"] = c["id"]
                            st.rerun()

            if cat in ("All", "Lines & PO"):
                recs = match.get("lineReconciliation") or []
                if match.get("poTotalAmount"):
                    po_tot = float(match["poTotalAmount"])
                    prior = float(match.get("poBilledBefore") or 0)
                    rem = float(match.get("poRemainingBefore") or 0)
                    cur_v = ext.get("currency", "USD")
                    st.progress(min(1.0, prior / po_tot) if po_tot > 0 else 0.0, text=f"{match['poNumber']} · Rem: {format_usd(rem, cur_v)} · Var: {match.get('variancePct') or 0:+.2f}%")
                if recs:
                    st.caption("LINE ITEMS")
                    for idx, r in enumerate(recs):
                        cit_id = line_cits[idx]["id"] if idx < len(line_cits) else None
                        c1, c2 = st.columns([4, 1])
                        c1.markdown(f"**{r['invoiceDescription']}** · `{r['matchStatus']}`")
                        if cit_id and line_cits[idx].get("rects") and c2.button(format_usd(r.get("invoiceAmount"), ext.get("currency", "USD")), key=f"ln_{idx}"):
                            st.session_state["active_cit_id"] = cit_id
                            st.rerun()

            if cat in ("All", "Rules"):
                st.caption("POLICY RULES")
                for r in dec.get("rules") or []:
                    st.markdown(f"- **{r['rule_id']}** {r['name']} — `{r['status']}` ({r['actual']})")

            if cat == "Output":
                draft = dec.get("draftCommunication") or {}
                st.caption(draft.get("title", "Output"))
                body = draft.get("body")
                if isinstance(body, str):
                    st.text_area("Draft", body, height=180, label_visibility="collapsed")
                else:
                    st.json(body or {})
                st.caption(f"AI Diagnostics: `{json.dumps(run.get('aiDiagnostics') or {})}`")


def main() -> None:
    _init_api_key_from_secrets()
    db = _get_db()

    # Header bar
    h1, h2 = st.columns([5, 1])
    h1.markdown("### AP Invoice Extractor · PS-1")
    if h2.button("Reset Demo", use_container_width=True):
        db.reset_demo_ledger(clear_runs=True)
        st.session_state.pop("current_run", None)
        st.session_state.pop("active_cit_id", None)
        st.rerun()

    tab_wb, tab_runs, tab_ledger, tab_policy = st.tabs(["Workbench", "Runs", "Ledger", "Policy"])

    with tab_wb:
        c_up, c_ai = st.columns([4, 1])
        uploaded = c_up.file_uploader(
            "Upload Invoice PDF or Photo",
            type=["pdf", "png", "jpg", "jpeg", "heic", "heif", "webp"],
            label_visibility="collapsed",
        )
        use_llm = c_ai.toggle("Gemini Grounding", value=True)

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
            st.session_state["active_cit_id"] = None
            st.session_state["current_run"] = _run_file(db, str(SAMPLES_DIR / chosen_sample), use_llm)
        elif uploaded is not None:
            sig = f"{uploaded.name}:{uploaded.size}"
            if st.session_state.get("last_upload_sig") != sig:
                st.session_state["last_upload_sig"] = sig
                st.session_state["active_cit_id"] = None
                with tempfile.NamedTemporaryFile(suffix=Path(uploaded.name).suffix, delete=False) as tf:
                    tf.write(uploaded.getvalue())
                    tmp_path = tf.name
                st.session_state["current_run"] = _run_file(db, tmp_path, use_llm)

        if st.session_state.get("current_run"):
            _render_split_viewer(db, st.session_state["current_run"])
        else:
            st.info("Select a scenario above or upload an invoice PDF / image.")

    with tab_runs:
        runs = db.list_runs()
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
