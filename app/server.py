"""Starlette + Uvicorn HTTP & SSE Server for the Zamp PS-1 AP Invoice Decision Engine."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import uuid
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.db import LedgerDB
from app.pipeline.orchestrator import APInvoiceOrchestrator, STAGES

BASE_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = DATA_DIR / "uploads"
CACHE_DIR = DATA_DIR / "cache"
SAMPLES_DIR = BASE_DIR / "sample_data" / "invoices"
STATIC_DIR = BASE_DIR / "static"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)

db = LedgerDB()

SAMPLE_CATALOG: List[Dict[str, Any]] = [
    {
        "filename": "INV-2026-8841_Apex_Cloud_Clean.pdf",
        "tag": "HAPPY PATH",
        "title": "Clean Digital Tax Invoice",
        "vendor": "Apex Cloud Infrastructure Inc.",
        "po": "PO-2026-0412",
        "amount": "$19,980.00",
        "expectedDecision": "AUTO_APPROVED",
        "summary": "Machine-readable PDF, explicit PO#, 3 itemized lines match PO 1:1, separated 8% sales tax.",
    },
    {
        "filename": "INV-NF-9023_Northstar_Freight_Scan.pdf",
        "tag": "EDGE CASE 1 · SCAN + SPLIT",
        "title": "Scanned PDF + Split-PO Tolerance",
        "vendor": "Northstar Logistics & Freight LLC",
        "po": "PO-2026-0389",
        "amount": "$10,140.00",
        "expectedDecision": "APPROVED_WITH_TOLERANCE",
        "summary": "Zero embedded text (real 180-DPI scan); draws down remaining $10K PO balance with +1.4% ($140) fuel surcharge.",
    },
    {
        "filename": "INV-VGD-4410_Vanguard_Bundled_ImpliedPO.pdf",
        "tag": "EDGE CASE 2 · IMPLIED PO",
        "title": "Omitted PO# + Bundled + Embedded Tax",
        "vendor": "Vanguard CyberSec Partners",
        "po": "PO-2026-0501 (Implied)",
        "amount": "$13,750.00",
        "expectedDecision": "ESCALATE_REVIEW",
        "summary": "Omits PO# (only PRJ-SEC-Q4), bundles 3 PO lines into 1 lump sum inclusive of 10% tax -> backs out $12,500 pre-tax.",
    },
    {
        "filename": "PROFORMA_Summit_Hardware_Missing_Fields.pdf",
        "tag": "EDGE CASE 3 · MISSING DATA",
        "title": "Missing Inv#, Date & Conflicting Totals",
        "vendor": "Summit Precision Hardware Co.",
        "po": "PO-2026-0477",
        "amount": "$8,200 / $8,856",
        "expectedDecision": "HOLD_MISSING_INFO",
        "summary": "Invoice# TBD, Date Pending, ambiguous tax-exempt total. Grounding gate refuses hallucination; drafts vendor email.",
    },
    {
        "filename": "INV-2026-7710_Meridian_Overbill.pdf",
        "tag": "EDGE CASE 4 · OVER-BILL",
        "title": "Unapproved Extra Charge (+18.5%)",
        "vendor": "Meridian Facilities Group",
        "po": "PO-2026-0395",
        "amount": "$19,197.00",
        "expectedDecision": "REJECTED",
        "summary": "Sneaks in unauthorized $2,775 Weekend Mobilization Fee exceeding 5% tolerance ceiling -> blocks payment & drafts dispute.",
    },
    {
        "filename": "INV-NF-8801_Northstar_Duplicate.pdf",
        "tag": "EDGE CASE 5 · DUPLICATE",
        "title": "Duplicate Invoice Submission",
        "vendor": "Northstar Logistics & Freight LLC",
        "po": "PO-2026-0389",
        "amount": "$14,000.00",
        "expectedDecision": "REJECTED",
        "summary": "Re-submits Milestone 1 INV-NF-8801 already PAID in ledger -> blocked by Duplicate Gate.",
    },
]


def _parse_multipart(content_type: str, body: bytes) -> Tuple[Dict[str, str], Optional[Tuple[str, bytes]]]:
    """Parse multipart/form-data cleanly using Python's stdlib email parser (no extra dependencies)."""
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    msg = BytesParser(policy=email_default_policy).parsebytes(raw_msg)
    fields: Dict[str, str] = {}
    uploaded: Optional[Tuple[str, bytes]] = None
    if msg.is_multipart():
        for part in msg.iter_parts():
            disp = part.get("Content-Disposition", "")
            name_m = re.search(r'name="([^"]+)"', disp)
            fname_m = re.search(r'filename="([^"]*)"', disp)
            payload = part.get_payload(decode=True) or b""
            if fname_m and fname_m.group(1):
                uploaded = (Path(fname_m.group(1)).name, payload)
            elif name_m:
                fields[name_m.group(1)] = payload.decode("utf-8", errors="replace")
    return fields, uploaded


def _safe_sample_path(filename: str) -> Optional[Path]:
    clean = Path(filename or "").name
    target = (SAMPLES_DIR / clean).resolve()
    if target.parent == SAMPLES_DIR.resolve() and target.is_file():
        return target
    return None


async def _resolve_request_input(request) -> Tuple[Optional[str], bool, Optional[str]]:
    ctype = (request.headers.get("content-type") or "").lower()
    use_llm = True
    if "multipart/form-data" in ctype:
        body = await request.body()
        fields, uploaded = _parse_multipart(request.headers.get("content-type", ""), body)
        use_llm = fields.get("use_llm", "true").lower() != "false"
        if uploaded:
            orig_name, file_bytes = uploaded
            if not file_bytes:
                return None, use_llm, "Uploaded file is empty."
            safe_name = re.sub(r"[^A-Za-z0-9._\-]", "_", orig_name) or "invoice.pdf"
            dest = UPLOADS_DIR / f"{uuid.uuid4().hex[:8]}_{safe_name}"
            dest.write_bytes(file_bytes)
            return str(dest), use_llm, None
        sample_name = fields.get("sample_filename", "")
        sample_path = _safe_sample_path(sample_name)
        if sample_path:
            return str(sample_path), use_llm, None
        return None, use_llm, "No file or valid sample_filename provided."

    try:
        payload = await request.json()
    except Exception:
        return None, use_llm, "Expected JSON or multipart/form-data request."
    use_llm = bool(payload.get("use_llm", True))
    sample_path = _safe_sample_path(str(payload.get("sample_filename") or ""))
    if not sample_path:
        return None, use_llm, "Unknown sample_filename."
    return str(sample_path), use_llm, None


async def index(request):
    return FileResponse(STATIC_DIR / "index.html")


async def health(request):
    orch = APInvoiceOrchestrator(db=db, cache_root=CACHE_DIR, use_llm=True)
    return JSONResponse({
        "ok": True,
        "geminiAvailable": bool(orch.gemini and orch.gemini.is_available()),
        "tesseractAvailable": bool(shutil.which("tesseract")),
        "pdfHelperAvailable": (BASE_DIR / "bin" / "pdf_helper").exists(),
        "stages": STAGES,
    })


async def get_samples(request):
    settled = db.list_settled_invoices()
    settled_keys = {(s["vendor_id"], s["invoice_number"].upper()) for s in settled}
    settled_nums = {s["invoice_number"].upper() for s in settled}
    items = []
    for entry in SAMPLE_CATALOG:
        fpath = SAMPLES_DIR / entry["filename"]
        # Infer invoice number prefix from filename if present
        inv_prefix = entry["filename"].split("_")[0].upper()
        already_booked = inv_prefix in settled_nums or any(inv_prefix == k[1] for k in settled_keys)
        items.append({
            **entry,
            "exists": fpath.is_file(),
            "sizeBytes": fpath.stat().st_size if fpath.is_file() else 0,
            "bookedInLedger": already_booked,
        })
    return JSONResponse({"samples": items})


async def process_stream(request):
    file_path, use_llm, err = await _resolve_request_input(request)
    if err or not file_path:
        return JSONResponse({"error": err or "Invalid input"}, status_code=400)

    orch = APInvoiceOrchestrator(db=db, cache_root=CACHE_DIR, use_llm=use_llm)

    async def event_generator():
        q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def run_worker() -> None:
            try:
                for ev in orch.run_stream(file_path, use_llm=use_llm, book_if_approved=True):
                    loop.call_soon_threadsafe(q.put_nowait, ev)
            except Exception as exc:
                loop.call_soon_threadsafe(q.put_nowait, {"type": "pipeline_error", "error": str(exc)})
            finally:
                loop.call_soon_threadsafe(q.put_nowait, None)

        loop.run_in_executor(None, run_worker)

        while True:
            item = await q.get()
            if item is None:
                break
            yield f"data: {json.dumps(item)}\n\n".encode("utf-8")

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def process_sync(request):
    file_path, use_llm, err = await _resolve_request_input(request)
    if err or not file_path:
        return JSONResponse({"error": err or "Invalid input"}, status_code=400)
    orch = APInvoiceOrchestrator(db=db, cache_root=CACHE_DIR, use_llm=use_llm)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, lambda: orch.run_sync(file_path, use_llm=use_llm, book_if_approved=True))
    return JSONResponse(result)


async def list_runs(request):
    runs = db.list_runs(limit=150)
    total = len(runs)
    approved = sum(1 for r in runs if r["decision"] in ("AUTO_APPROVED", "APPROVED_WITH_TOLERANCE", "MANUALLY_APPROVED"))
    review = sum(1 for r in runs if r["decision"] in ("ESCALATE_REVIEW", "HOLD_MISSING_INFO"))
    rejected = sum(1 for r in runs if r["decision"] in ("REJECTED", "MANUALLY_REJECTED"))
    volume = round(sum(float(r["extracted_total"] or 0) for r in runs), 2)
    avg_ms = round(sum(int(r["duration_ms"] or 0) for r in runs) / total) if total else 0
    return JSONResponse({
        "kpis": {
            "totalRuns": total,
            "approvedCount": approved,
            "reviewOrHoldCount": review,
            "rejectedCount": rejected,
            "totalVolumeUsd": volume,
            "avgLatencyMs": avg_ms,
        },
        "runs": runs,
    })


async def get_run_detail(request):
    run_id = request.path_params["run_id"]
    run = db.get_run(run_id)
    if not run:
        return JSONResponse({"error": "Run not found"}, status_code=404)
    return JSONResponse(run)


async def approve_run(request):
    run_id = request.path_params["run_id"]
    note = "Approved by AP Controller during review"
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("note"):
            note = str(body["note"])[:240]
    except Exception:
        pass
    updated = db.approve_escalated_run(run_id, reviewer_note=note)
    if not updated:
        return JSONResponse({"error": "Run not found"}, status_code=404)
    return JSONResponse(updated)


async def reject_run(request):
    run_id = request.path_params["run_id"]
    run = db.get_run(run_id)
    if not run:
        return JSONResponse({"error": "Run not found"}, status_code=404)
    note = "Rejected by AP Controller during review"
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("note"):
            note = str(body["note"])[:240]
    except Exception:
        pass
    run["decision"]["status"] = "MANUALLY_REJECTED"
    run["decision"]["reviewerNote"] = note
    run["decision"]["nextAction"] = "Rejected by AP Controller; payment blocked and dispute noted."
    run["decision"]["summary"] = run["decision"].get("summary", "") + f" Manually rejected ({note})."
    db.save_run(run, booked_to_ledger=bool(run.get("bookedToLedger")))
    return JSONResponse(run)


async def get_ledger(request):
    return JSONResponse({
        "vendors": db.list_vendors(),
        "purchaseOrders": db.list_purchase_orders(),
        "settledInvoices": db.list_settled_invoices(),
        "policyConfig": db.get_policy(),
    })


async def update_policy(request):
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse({"error": "Invalid JSON object"}, status_code=400)
        updated = db.update_policy(payload)
        return JSONResponse({"policyConfig": updated})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def reset_ledger(request):
    clear_runs = True
    try:
        body = await request.json()
        if isinstance(body, dict) and "clear_runs" in body:
            clear_runs = bool(body["clear_runs"])
    except Exception:
        pass
    db.reset_demo_ledger(clear_runs=clear_runs)
    return JSONResponse({"ok": True, "message": "Procurement ledger and policy reset to baseline."})


async def serve_render(request):
    sha = re.sub(r"[^a-f0-9]", "", request.path_params["sha256"].lower())
    fname = Path(request.path_params["filename"]).name
    if not sha or not re.fullmatch(r"page_\d+\.png", fname):
        return Response("Not found", status_code=404)
    target = (CACHE_DIR / "renders" / sha / fname).resolve()
    if not target.is_file():
        return Response("Not found", status_code=404)
    return FileResponse(target, media_type="image/png")


routes = [
    Route("/", index, methods=["GET"]),
    Route("/api/health", health, methods=["GET"]),
    Route("/api/samples", get_samples, methods=["GET"]),
    Route("/api/process/stream", process_stream, methods=["POST"]),
    Route("/api/process", process_sync, methods=["POST"]),
    Route("/api/runs", list_runs, methods=["GET"]),
    Route("/api/runs/{run_id}", get_run_detail, methods=["GET"]),
    Route("/api/runs/{run_id}/approve", approve_run, methods=["POST"]),
    Route("/api/runs/{run_id}/reject", reject_run, methods=["POST"]),
    Route("/api/ledger", get_ledger, methods=["GET"]),
    Route("/api/policy", update_policy, methods=["POST"]),
    Route("/api/ledger/reset", reset_ledger, methods=["POST"]),
    Route("/api/renders/{sha256}/{filename}", serve_render, methods=["GET"]),
    Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
]

app = Starlette(routes=routes)
