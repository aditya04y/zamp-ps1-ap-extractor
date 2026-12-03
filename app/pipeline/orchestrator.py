"""6-Stage Streaming Invoice Decision Orchestrator.

Coordinates Ingestion/OCR -> Classification -> Deterministic Extraction ->
Gemini Grounded Disambiguation -> Procurement Matching -> Policy & Decision,
emitting real-time stage events and building Split-Viewer citation boxes.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from app.db import LedgerDB
from app.models import EvidenceCitation, NormalizedDocument
from app.pipeline.classifier import InvoiceClassifier
from app.pipeline.evidence import locate_quote_rects
from app.pipeline.gemini_resolver import GeminiInvoiceResolver
from app.pipeline.matcher import ProcurementMatcher
from app.pipeline.normalizer import DocumentNormalizer
from app.pipeline.pattern_engine import DeterministicInvoiceEngine, format_usd
from app.pipeline.policy_engine import APPolicyEngine

STAGES = [
    {"id": "ingest_ocr", "index": 1, "name": "Ingestion, PDFKit & Local OCR", "subtitle": "SHA-256 hash, native text or Tesseract TSV OCR"},
    {"id": "classify", "index": 2, "name": "Classification & Region Slicing", "subtitle": "Invoice kind & semantic billing zone scoring"},
    {"id": "deterministic", "index": 3, "name": "Deterministic Pattern & Math Audit", "subtitle": "Regex keys, tax mode, line-item math check"},
    {"id": "ai_grounding", "index": 4, "name": "Gemini Resolver & Grounding Gate", "subtitle": "Multimodal disambiguation + source quote verification"},
    {"id": "procurement_match", "index": 5, "name": "Procurement 3-Way / PO Matching", "subtitle": "Duplicates, vendor registry, split-PO & line match"},
    {"id": "decision_gate", "index": 6, "name": "AP Policy Rules & Decision Gate", "subtitle": "Confidence scoring, coverage & actionable output"},
]


class APInvoiceOrchestrator:
    """Runs the 6-stage grounded AP pipeline synchronously or as a live event stream."""

    def __init__(
        self,
        db: LedgerDB,
        cache_root: str | Path,
        use_llm: bool = True,
        asset_prefix: str = "/api",
    ):
        self.db = db
        self.normalizer = DocumentNormalizer(cache_root=cache_root)
        self.det_engine = DeterministicInvoiceEngine()
        self.gemini = GeminiInvoiceResolver() if use_llm else None
        self.matcher = ProcurementMatcher(db)
        self.policy_engine = APPolicyEngine()
        self.asset_prefix = asset_prefix

    def run_stream(
        self,
        file_path: str,
        use_llm: Optional[bool] = None,
        book_if_approved: bool = True,
    ) -> Iterator[Dict[str, Any]]:
        run_id = f"run_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        pipeline_t0 = time.perf_counter()
        stage_records: List[Dict[str, Any]] = []
        policy = self.db.get_policy()
        llm_enabled = (self.gemini is not None) if use_llm is None else (use_llm and self.gemini is not None)

        yield {
            "type": "run_init",
            "runId": run_id,
            "filename": Path(file_path).name,
            "stages": STAGES,
        }

        # ── STAGE 1: Document Ingestion & OCR ──
        s1_t0 = time.perf_counter()
        yield {"type": "stage_start", "stageId": "ingest_ocr", "index": 1}
        doc = self.normalizer.normalize(file_path, asset_prefix=self.asset_prefix)
        s1_ms = int((time.perf_counter() - s1_t0) * 1000)
        s1_logs = [
            f"SHA-256 fingerprint: {doc.sha256[:16]}... ({doc.file_size_bytes:,} bytes)",
            f"Pages inspected: {doc.total_pages} | Scanned OCR pages: {len(doc.ocr_pages)} | OCR confidence: {doc.ocr_confidence:.0%}",
        ]
        for w in doc.warnings:
            s1_logs.append(f"Warning: {w}")
        s1_summary = {
            "stageId": "ingest_ocr",
            "status": "WARN" if (doc.read_incomplete or doc.ocr_incomplete or doc.is_scanned) else "DONE",
            "durationMs": s1_ms,
            "logs": s1_logs,
            "metrics": {
                "pages": doc.total_pages,
                "ocrPages": doc.ocr_pages,
                "ocrConfidence": doc.ocr_confidence,
            },
        }
        stage_records.append(s1_summary)
        yield {"type": "stage_complete", **s1_summary}

        # ── STAGE 2: Classification & Region Slicing ──
        s2_t0 = time.perf_counter()
        yield {"type": "stage_start", "stageId": "classify", "index": 2}
        cls_res = InvoiceClassifier.classify(doc)
        s2_ms = int((time.perf_counter() - s2_t0) * 1000)
        amb_signals = cls_res.get("ambiguitySignals") or []
        s2_logs = [
            f"Classified document as {cls_res['docKind']} ({'Scanned' if cls_res['isScanned'] else 'Machine-readable'})",
            f"Detected billing zones: {', '.join(cls_res['zonesFound']) or 'None'}",
        ]
        if amb_signals:
            s2_logs.append(f"Ambiguity signals: {'; '.join(amb_signals)}")
        s2_summary = {
            "stageId": "classify",
            "status": "WARN" if amb_signals else "DONE",
            "durationMs": s2_ms,
            "logs": s2_logs,
            "metrics": {"docKind": cls_res["docKind"], "zones": cls_res["zonesFound"]},
        }
        stage_records.append(s2_summary)
        yield {"type": "stage_complete", **s2_summary}

        # ── STAGE 3: Deterministic Extraction & Math Audit ──
        s3_t0 = time.perf_counter()
        yield {"type": "stage_start", "stageId": "deterministic", "index": 3}
        extracted = self.det_engine.extract(doc)
        s3_ms = int((time.perf_counter() - s3_t0) * 1000)
        s3_logs = [
            f"Inv#: {extracted.get('invoiceNumber') or 'MISSING'} | Date: {extracted.get('invoiceDate') or 'MISSING'} | PO#: {extracted.get('poNumber') or 'NOT PRINTED'}",
            f"Vendor: {extracted.get('vendorName') or 'MISSING'} | Tax Mode: {extracted.get('taxMode')} | Total: {format_usd(extracted.get('totalAmount'), currency=extracted.get('currency', 'USD'))}",
            f"Line items extracted: {len(extracted.get('lineItems') or [])} | Math reconciled: {extracted['mathAudit']['reconciled']}",
        ]
        s3_summary = {
            "stageId": "deterministic",
            "status": "WARN" if (not extracted.get("invoiceNumber") or not extracted.get("poNumber") or extracted.get("totalConflict")) else "DONE",
            "durationMs": s3_ms,
            "logs": s3_logs,
            "metrics": {
                "invoiceNumber": extracted.get("invoiceNumber"),
                "poNumber": extracted.get("poNumber"),
                "lineCount": len(extracted.get("lineItems") or []),
            },
        }
        stage_records.append(s3_summary)
        yield {"type": "stage_complete", **s3_summary}

        # ── STAGE 4: Gemini Ambiguity Resolver + Strict Grounding Gate ──
        s4_t0 = time.perf_counter()
        yield {"type": "stage_start", "stageId": "ai_grounding", "index": 4}
        needs_ai = bool(
            amb_signals
            or doc.is_scanned
            or not extracted.get("poNumber")
            or not extracted.get("invoiceNumber")
            or not extracted.get("lineItems")
            or extracted.get("totalConflict")
        )
        ai_diag: Dict[str, Any] = {"status": "disabled", "groundedFields": [], "rejectedClaims": []}
        has_vision = any(p.image_path and Path(p.image_path).exists() for p in doc.pages)
        if llm_enabled and self.gemini and self.gemini.is_available() and (not doc.read_incomplete or has_vision):
            grounded = self.gemini.resolve(doc, extracted, amb_signals)
            ai_diag = dict(self.gemini.last_diagnostics)
            if grounded:
                self._merge_grounded(extracted, grounded, ocr_confidence=doc.ocr_confidence)
                # Re-run arithmetic audit with merged subtotal/tax/total/lines
                line_objs = [
                    type("_L", (), {"amount": li.get("amount")})()
                    for li in (extracted.get("lineItems") or [])
                ]
                extracted["mathAudit"] = self.det_engine._audit_math(
                    line_objs,
                    extracted.get("subtotal"),
                    extracted.get("taxAmount"),
                    extracted.get("totalAmount"),
                    extracted.get("taxMode", "UNKNOWN"),
                    bool(extracted.get("totalConflict")),
                    currency=extracted.get("currency", "USD"),
                )
            s4_logs = [
                f"Gemini resolver status: {ai_diag.get('status')} (triggered: {'ambiguity/scan' if needs_ai else 'verification'}, vision pages: {ai_diag.get('visionPagesAttached', 0)})",
                f"Source-Grounding Gate verified {len(ai_diag.get('groundedFields') or [])} field(s): {', '.join(ai_diag.get('groundedFields') or []) or 'none'}",
            ]
            if ai_diag.get("rejectedClaims"):
                s4_logs.append(f"Grounding Gate rejected {len(ai_diag['rejectedClaims'])} ungrounded claim(s): {ai_diag['rejectedClaims']}")
        else:
            reason = "read_incomplete" if doc.read_incomplete else ("disabled" if not llm_enabled else "api_key_not_configured")
            ai_diag = {"status": "skipped", "reason": reason, "groundedFields": [], "rejectedClaims": []}
            s4_logs = [f"Gemini resolver skipped ({reason}); deterministic + OCR extraction used directly."]

        s4_ms = int((time.perf_counter() - s4_t0) * 1000)
        s4_summary = {
            "stageId": "ai_grounding",
            "status": "DONE" if ai_diag.get("status") in ("completed", "skipped") else "WARN",
            "durationMs": s4_ms,
            "logs": s4_logs,
            "metrics": ai_diag,
        }
        stage_records.append(s4_summary)
        yield {"type": "stage_complete", **s4_summary}

        # ── STAGE 5: Procurement 3-Way / PO Matching ──
        s5_t0 = time.perf_counter()
        yield {"type": "stage_start", "stageId": "procurement_match", "index": 5}
        matching = self.matcher.match(doc, extracted, policy)
        s5_ms = int((time.perf_counter() - s5_t0) * 1000)
        s5_logs = [
            f"Vendor resolution: {matching.get('vendorName') or 'Unmatched'} ({matching.get('vendorMatchMethod')}, status={matching.get('vendorStatus')})",
            f"PO resolution: {matching.get('poNumber') or 'None'} ({matching.get('poMatchKind')}) | Remaining before: {format_usd(matching.get('poRemainingBefore'))}",
            f"Duplicate check: {len(matching.get('duplicates') or [])} match(es) | Line mode: {matching.get('lineMatchMode')}",
        ]
        if matching.get("varianceAmount") is not None:
            s5_logs.append(f"Variance vs PO balance: {format_usd(matching['varianceAmount'])} ({matching['variancePct']:+.2f}%)")
        s5_summary = {
            "stageId": "procurement_match",
            "status": "FAIL" if matching.get("duplicates") else ("WARN" if matching.get("poMatchKind") in ("IMPLIED", "NONE", "NOT_FOUND") or matching.get("unapprovedLines") else "DONE"),
            "durationMs": s5_ms,
            "logs": s5_logs,
            "metrics": {
                "poNumber": matching.get("poNumber"),
                "poMatchKind": matching.get("poMatchKind"),
                "variancePct": matching.get("variancePct"),
                "duplicates": len(matching.get("duplicates") or []),
            },
        }
        stage_records.append(s5_summary)
        yield {"type": "stage_complete", **s5_summary}

        # ── STAGE 6: AP Policy Rules & Decision Gate ──
        s6_t0 = time.perf_counter()
        yield {"type": "stage_start", "stageId": "decision_gate", "index": 6}
        decision = self.policy_engine.evaluate(doc, extracted, matching, policy)
        citations = self._build_citations(doc, extracted, matching, decision)
        s6_ms = int((time.perf_counter() - s6_t0) * 1000)
        s6_logs = [
            f"Decision: {decision['status']} (Confidence: {decision['confidenceScore']:.0%} · {decision['confidenceGrade']})",
            f"Summary: {decision['summary']}",
        ]
        s6_summary = {
            "stageId": "decision_gate",
            "status": "DONE" if decision["status"] in ("AUTO_APPROVED", "APPROVED_WITH_TOLERANCE") else ("WARN" if decision["status"] in ("ESCALATE_REVIEW", "HOLD_MISSING_INFO") else "FAIL"),
            "durationMs": s6_ms,
            "logs": s6_logs,
            "metrics": {
                "decision": decision["status"],
                "confidenceScore": decision["confidenceScore"],
                "confidenceGrade": decision["confidenceGrade"],
            },
        }
        stage_records.append(s6_summary)
        yield {"type": "stage_complete", **s6_summary}

        total_ms = int((time.perf_counter() - pipeline_t0) * 1000)

        # Auto-book clean or tolerance-approved invoices to SQLite ledger
        booked = False
        if book_if_approved and decision["status"] in ("AUTO_APPROVED", "APPROVED_WITH_TOLERANCE"):
            if extracted.get("invoiceNumber") and matching.get("vendorId") and extracted.get("totalAmount") is not None:
                sub = matching.get("normalizedInvoiceSubtotal")
                if sub is None:
                    sub = extracted.get("subtotal") if extracted.get("subtotal") is not None else extracted["totalAmount"]
                tax = extracted.get("taxAmount") if extracted.get("taxAmount") is not None else round(float(extracted["totalAmount"]) - float(sub), 2)
                self.db.book_settled_invoice(
                    invoice_number=extracted["invoiceNumber"],
                    vendor_id=matching["vendorId"],
                    po_number=matching.get("poNumber"),
                    invoice_date=extracted.get("invoiceDate"),
                    subtotal=float(sub),
                    tax_amount=float(tax),
                    total_amount=float(extracted["totalAmount"]),
                    sha256=doc.sha256,
                    status="APPROVED_POSTED",
                    notes=f"{decision['status']} ({run_id})",
                )
                booked = True

        full_result: Dict[str, Any] = {
            "runId": run_id,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "durationMs": total_ms,
            "bookedToLedger": booked,
            "document": {
                "filename": doc.filename,
                "filePath": doc.file_path,
                "sha256": doc.sha256,
                "fileSizeBytes": doc.file_size_bytes,
                "docKind": doc.doc_kind,
                "totalPages": doc.total_pages,
                "isScanned": doc.is_scanned,
                "ocrPages": doc.ocr_pages,
                "ocrConfidence": doc.ocr_confidence,
                "pages": [p.to_dict(include_words=False) for p in doc.pages],
                "fullText": doc.full_text,
            },
            "stages": stage_records,
            "aiDiagnostics": ai_diag,
            "extraction": extracted,
            "matching": matching,
            "decision": decision,
            "citations": [c.to_dict() for c in citations],
            "policyApplied": policy,
        }
        self.db.save_run(full_result, booked_to_ledger=booked)

        yield {"type": "pipeline_complete", "result": full_result}

    def run_sync(
        self,
        file_path: str,
        use_llm: Optional[bool] = None,
        book_if_approved: bool = True,
    ) -> Dict[str, Any]:
        final_result: Optional[Dict[str, Any]] = None
        for ev in self.run_stream(file_path, use_llm=use_llm, book_if_approved=book_if_approved):
            if ev.get("type") == "pipeline_complete":
                final_result = ev["result"]
        assert final_result is not None
        return final_result

    @staticmethod
    def _merge_grounded(extracted: Dict[str, Any], grounded: Dict[str, Any], ocr_confidence: float = 0.98) -> None:
        prov = extracted.setdefault("provenance", {})
        g_prov = grounded.get("provenance") or {}

        for key in ("invoiceNumber", "invoiceDate", "dueDate", "vendorName", "vendorTaxId", "poNumber", "projectRef"):
            gval = grounded.get(key)
            if not gval:
                continue
            # On scanned/OCR pages where Vision read cleanly, let Gemini override noisy OCR vendor/taxId
            should_override = (ocr_confidence < 0.85 and key in ("vendorName", "vendorTaxId", "invoiceDate", "invoiceNumber"))
            if not extracted.get(key) or should_override:
                extracted[key] = gval
                if key in g_prov:
                    prov[key] = g_prov[key]

        if grounded.get("totalConflict"):
            extracted["totalConflict"] = True
            extracted["totalAmount"] = None
        elif extracted.get("totalAmount") is None and grounded.get("totalAmount") is not None and not extracted.get("totalConflict"):
            extracted["totalAmount"] = grounded["totalAmount"]
            if "totalAmount" in g_prov:
                prov["totalAmount"] = g_prov["totalAmount"]

        if extracted.get("subtotal") is None and grounded.get("subtotal") is not None:
            extracted["subtotal"] = grounded["subtotal"]
            if "subtotal" in g_prov:
                prov["subtotal"] = g_prov["subtotal"]
        if extracted.get("taxAmount") is None and grounded.get("taxAmount") is not None:
            extracted["taxAmount"] = grounded["taxAmount"]
            if "taxAmount" in g_prov:
                prov["taxAmount"] = g_prov["taxAmount"]
        if extracted.get("taxMode") == "UNKNOWN" and grounded.get("taxMode"):
            extracted["taxMode"] = grounded["taxMode"]
        if extracted.get("taxRatePct") is None and grounded.get("taxRatePct") is not None:
            extracted["taxRatePct"] = grounded["taxRatePct"]
        if grounded.get("currency"):
            extracted["currency"] = grounded["currency"]
        if grounded.get("aiNotes"):
            extracted["aiNotes"] = grounded["aiNotes"]

        # Only override deterministic line items if deterministic missed them or Gemini extracted cleaner count
        if not extracted.get("lineItems") and grounded.get("lineItems"):
            extracted["lineItems"] = grounded["lineItems"]
        elif grounded.get("isBundled") and extracted.get("lineItems") and len(grounded.get("lineItems") or []) == 1:
            extracted["isBundled"] = True

    @staticmethod
    def _build_citations(
        doc: NormalizedDocument,
        extracted: Dict[str, Any],
        matching: Dict[str, Any],
        decision: Dict[str, Any],
    ) -> List[EvidenceCitation]:
        citations: List[EvidenceCitation] = []
        prov = extracted.get("provenance") or {}

        def make_rects(page_no: Optional[int], quote: str) -> List[Dict[str, float]]:
            if not page_no or not quote:
                return []
            page = doc.get_page(page_no)
            if not page or not page.words:
                return []
            return locate_quote_rects(quote, page.words)

        cur = extracted.get("currency", "USD")
        field_specs = [
            ("invoiceNumber", "Invoice Number", "IDENTITY", extracted.get("invoiceNumber")),
            ("invoiceDate", "Invoice Date", "IDENTITY", extracted.get("invoiceDate")),
            ("vendorName", "Vendor", "VENDOR", matching.get("vendorName") or extracted.get("vendorName")),
            ("vendorTaxId", "Vendor Tax ID", "VENDOR", extracted.get("vendorTaxId")),
            ("poNumber", "PO Reference", "PO_REF", extracted.get("poNumber") or (f"{matching.get('poNumber')} (Implied)" if matching.get("poMatchKind") == "IMPLIED" else None)),
            ("projectRef", "Project / Ref Clue", "PO_REF", extracted.get("projectRef")),
            ("subtotal", "Pre-Tax Subtotal", "FINANCIAL", format_usd(matching.get("normalizedInvoiceSubtotal") or extracted.get("subtotal"), cur) if (matching.get("normalizedInvoiceSubtotal") is not None or extracted.get("subtotal") is not None) else None),
            ("taxAmount", "Tax", "FINANCIAL", format_usd(extracted.get("taxAmount"), cur) if extracted.get("taxAmount") is not None else None),
            ("taxMode", "Tax Treatment", "FINANCIAL", extracted.get("taxMode") if extracted.get("taxMode") == "EMBEDDED" else None),
            ("totalAmount", "Total Amount", "FINANCIAL", "CONFLICTING TOTALS" if extracted.get("totalConflict") else (format_usd(extracted.get("totalAmount"), cur) if extracted.get("totalAmount") is not None else None)),
        ]

        for idx, (fkey, label, cat, display_val) in enumerate(field_specs, start=1):
            meta = prov.get(fkey) or {}
            if display_val is None and fkey not in ("invoiceNumber", "invoiceDate", "poNumber", "totalAmount"):
                continue
            status = "VERIFIED"
            if display_val is None:
                status = "MISSING"
                display_str = "Missing / Not Found"
            elif fkey == "totalAmount" and extracted.get("totalConflict"):
                status = "CONFLICT"
                display_str = "Conflicting Totals"
            elif fkey == "poNumber" and matching.get("poMatchKind") == "IMPLIED":
                status = "INFERRED"
                display_str = str(display_val)
            else:
                display_str = str(display_val)

            pno = meta.get("pageNumber")
            quote = meta.get("highlightText", "")
            citations.append(EvidenceCitation(
                id=f"cit_{idx}_{fkey}",
                field=fkey,
                label=label,
                value=display_str,
                category=cat,
                status=status,
                page_number=pno,
                highlight_text=quote,
                rects=make_rects(pno, quote),
                source=meta.get("source", "LEDGER" if status == "INFERRED" else "DETERMINISTIC"),
            ))

        # Line-item & discrepancy citations
        for l_idx, rec in enumerate(matching.get("lineReconciliation") or [], start=1):
            inv_no = rec.get("invoiceLineNo")
            inv_line = next((li for li in (extracted.get("lineItems") or []) if li.get("lineNo") == inv_no), {})
            pno = inv_line.get("pageNumber")
            quote = inv_line.get("highlightText", "")
            mstat = rec.get("matchStatus")
            c_status = (
                "VERIFIED" if mstat in ("EXACT_MATCH", "NO_PO_LINKED") else
                "WARNING" if (mstat in ("BUNDLED_TO_PO", "VARIANCE") or (mstat == "UNAPPROVED_EXTRA_LINE" and decision.get("status") == "APPROVED_WITH_TOLERANCE")) else
                "CONFLICT"
            )
            cat = "DISCREPANCY" if (mstat == "UNAPPROVED_EXTRA_LINE" and c_status == "CONFLICT") else "LINE_ITEM"
            citations.append(EvidenceCitation(
                id=f"cit_line_{l_idx}",
                field=f"line_{l_idx}",
                label=f"Line {inv_no}: {rec.get('invoiceDescription', '')[:42]}",
                value=format_usd(rec.get("invoiceAmount"), cur),
                category=cat,
                status=c_status,
                page_number=pno,
                highlight_text=quote,
                rects=make_rects(pno, quote),
                source=inv_line.get("source", "DETERMINISTIC"),
                note=rec.get("note") or mstat or "",
            ))

        return citations
