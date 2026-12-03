"""AP Policy Evaluation, Confidence Scoring, Coverage Report & Action Generator.

Adapted from `services/eligibility/confidence_validator.py`:
scores extraction evidence honestly, evaluates deterministic governance rules,
assigns an explainable decision, and builds ERP payloads or vendor drafts.
"""

from __future__ import annotations

from typing import Any, Dict, List

from app.models import NormalizedDocument, RuleEvaluation
from app.pipeline.pattern_engine import format_usd


class APPolicyEngine:
    """Evaluates extracted & matched invoice state against configurable AP policies."""

    def evaluate(
        self,
        doc: NormalizedDocument,
        extracted: Dict[str, Any],
        matching: Dict[str, Any],
        policy: Dict[str, Any],
    ) -> Dict[str, Any]:
        rules: List[RuleEvaluation] = []
        warnings: List[str] = list(doc.warnings) + list(extracted.get("warnings") or [])

        auto_pct = float(policy.get("auto_approve_max_pct", 2.0))
        auto_abs = float(policy.get("auto_approve_max_abs_usd", 500.0))
        esc_pct = float(policy.get("escalate_max_pct", 5.0))
        esc_abs = float(policy.get("escalate_max_abs_usd", 2500.0))
        min_ocr = float(policy.get("min_ocr_confidence_auto", 0.78))
        allow_implied = bool(policy.get("allow_implied_po_auto_approve", False))
        allow_bundled = bool(policy.get("allow_bundled_lines_auto_approve", False))

        # R-01: Document Readability & OCR Quality
        if doc.read_incomplete or doc.ocr_incomplete:
            rules.append(RuleEvaluation(
                rule_id="R-01",
                name="Document Readability & OCR Floor",
                category="INGESTION",
                status="FAIL",
                expected=f"Readable text, OCR >= {min_ocr:.0%}",
                actual=f"Read incomplete ({doc.ocr_confidence:.0%})",
                rationale="Pages could not be reliably read; manual document inspection required.",
            ))
        elif doc.is_scanned and doc.ocr_confidence < min_ocr:
            rules.append(RuleEvaluation(
                rule_id="R-01",
                name="Document Readability & OCR Floor",
                category="INGESTION",
                status="WARN",
                expected=f"OCR confidence >= {min_ocr:.0%}",
                actual=f"OCR confidence {doc.ocr_confidence:.0%}",
                rationale="Scanned invoice OCR confidence is below straight-through threshold.",
            ))
        else:
            src = f"OCR ({doc.ocr_confidence:.0%})" if doc.is_scanned else "Native PDF (98%)"
            rules.append(RuleEvaluation(
                rule_id="R-01",
                name="Document Readability & OCR Floor",
                category="INGESTION",
                status="PASS",
                expected=f"OCR >= {min_ocr:.0%}",
                actual=src,
                rationale="All invoice pages extracted and verified cleanly.",
            ))

        # R-02: Critical Audit Fields Completeness
        missing_fields: List[str] = []
        if not extracted.get("invoiceNumber"):
            missing_fields.append("Invoice Number")
        if not extracted.get("invoiceDate"):
            missing_fields.append("Invoice Date")
        if not extracted.get("vendorName"):
            missing_fields.append("Vendor Name")
        if extracted.get("totalConflict"):
            missing_fields.append("Unambiguous Total Amount (conflicting figures)")
        elif extracted.get("totalAmount") is None:
            missing_fields.append("Total Amount")

        if missing_fields:
            rules.append(RuleEvaluation(
                rule_id="R-02",
                name="Mandatory Audit Keys",
                category="COMPLETENESS",
                status="FAIL",
                expected="Invoice #, Date, Vendor, Unambiguous Total",
                actual="Missing: " + ", ".join(missing_fields),
                rationale="ERP audit compliance requires all four mandatory header keys before posting.",
            ))
        else:
            rules.append(RuleEvaluation(
                rule_id="R-02",
                name="Mandatory Audit Keys",
                category="COMPLETENESS",
                status="PASS",
                expected="All 4 keys grounded",
                actual=f"{extracted['invoiceNumber']} · {extracted['invoiceDate']}",
                rationale="Invoice #, Date, Vendor, and Total grounded in source text.",
            ))

        # R-03: Duplicate Invoice Detection
        dups = matching.get("duplicates") or []
        if dups:
            rules.append(RuleEvaluation(
                rule_id="R-03",
                name="Duplicate Invoice Gate",
                category="FRAUD_CONTROL",
                status="FAIL",
                expected="0 duplicate matches",
                actual=f"{len(dups)} match ({dups[0]['kind']})",
                rationale=dups[0]["reason"],
            ))
        else:
            rules.append(RuleEvaluation(
                rule_id="R-03",
                name="Duplicate Invoice Gate",
                category="FRAUD_CONTROL",
                status="PASS",
                expected="Unique SHA-256 & Inv#",
                actual="No prior match",
                rationale="Checked SHA-256 binary hash, (Vendor, Inv#), and 7-day fuzzy duplicates.",
            ))

        # R-04: Vendor Registry & Tax ID Verification
        v_status = matching.get("vendorStatus", "UNKNOWN")
        v_tax_mismatch = bool(matching.get("vendorTaxMismatch"))
        if not matching.get("vendorId"):
            rules.append(RuleEvaluation(
                rule_id="R-04",
                name="Approved Vendor Verification",
                category="VENDOR",
                status="FAIL",
                expected="ACTIVE vendor in ERP",
                actual=f"Unregistered ({extracted.get('vendorName') or 'Unknown'})",
                rationale="Vendor is not on the approved supplier list.",
            ))
        elif v_status != "ACTIVE":
            rules.append(RuleEvaluation(
                rule_id="R-04",
                name="Approved Vendor Verification",
                category="VENDOR",
                status="FAIL",
                expected="ACTIVE",
                actual=f"{matching['vendorId']} ({v_status})",
                rationale=f"Vendor {matching['vendorName']} has status {v_status}; payments blocked.",
            ))
        elif v_tax_mismatch:
            rules.append(RuleEvaluation(
                rule_id="R-04",
                name="Approved Vendor Verification",
                category="VENDOR",
                status="FAIL",
                expected="Matching Tax ID / EIN",
                actual="Tax ID mismatch",
                rationale="Tax ID printed on invoice differs from vendor master record.",
            ))
        else:
            rules.append(RuleEvaluation(
                rule_id="R-04",
                name="Approved Vendor Verification",
                category="VENDOR",
                status="PASS",
                expected="ACTIVE vendor",
                actual=f"{matching['vendorId']} · ACTIVE",
                rationale=f"Matched via {matching.get('vendorMatchMethod')}.",
            ))

        # R-05: Purchase Order Linkage
        po_kind = matching.get("poMatchKind", "NONE")
        po_status = matching.get("poStatus")
        po_rem = matching.get("poRemainingBefore")
        if po_kind in ("NONE", "NOT_FOUND"):
            rules.append(RuleEvaluation(
                rule_id="R-05",
                name="Purchase Order Resolution",
                category="PO_MATCH",
                status="FAIL",
                expected="Valid OPEN / PARTIAL PO",
                actual=f"Missing ({extracted.get('poNumber') or 'No PO cited'})",
                rationale="No matching open Purchase Order could be linked.",
            ))
        elif matching.get("poVendorMismatch"):
            rules.append(RuleEvaluation(
                rule_id="R-05",
                name="Purchase Order Resolution",
                category="PO_MATCH",
                status="FAIL",
                expected="PO belongs to invoice vendor",
                actual="Cross-vendor PO mismatch",
                rationale="Cited PO belongs to a different supplier in the procurement ledger.",
            ))
        elif po_status in ("CANCELLED", "CLOSED") or (po_rem is not None and po_rem <= 0.0):
            rules.append(RuleEvaluation(
                rule_id="R-05",
                name="Purchase Order Resolution",
                category="PO_MATCH",
                status="FAIL",
                expected="OPEN balance > $0.00",
                actual=f"{matching['poNumber']} ({po_status}, Rem: {format_usd(po_rem)})",
                rationale="Purchase Order is closed, cancelled, or has zero remaining balance.",
            ))
        elif po_kind == "IMPLIED":
            top_score = (matching.get("candidatePOs") or [{}])[0].get("score", 0)
            rules.append(RuleEvaluation(
                rule_id="R-05",
                name="Purchase Order Resolution",
                category="PO_MATCH",
                status="PASS" if allow_implied else "WARN",
                expected="Explicit PO# on invoice",
                actual=f"Implied {matching['poNumber']} ({top_score:.0%} match)",
                rationale="PO# was omitted from invoice; matched via Project Ref, amount, and scope.",
            ))
        else:
            rem_note = f" (Split-PO Remaining: {format_usd(po_rem)})" if (matching.get("poBilledBefore") or 0) > 0 else ""
            rules.append(RuleEvaluation(
                rule_id="R-05",
                name="Purchase Order Resolution",
                category="PO_MATCH",
                status="PASS",
                expected="Valid OPEN / PARTIAL PO",
                actual=f"{matching['poNumber']} · {po_status}{rem_note}",
                rationale="Explicit PO reference verified against procurement ledger.",
            ))

        # R-06: Arithmetic & Tax Mode Reconciliation
        math_audit = extracted.get("mathAudit") or {}
        if not math_audit.get("reconciled"):
            rules.append(RuleEvaluation(
                rule_id="R-06",
                name="Invoice Arithmetic & Tax Normalization",
                category="FINANCIAL",
                status="FAIL" if extracted.get("totalConflict") else "WARN",
                expected="Lines + Tax == Total",
                actual="Discrepancy / Conflict",
                rationale=" ".join(math_audit.get("notes") or ["Arithmetic mismatch detected."]),
            ))
        else:
            rules.append(RuleEvaluation(
                rule_id="R-06",
                name="Invoice Arithmetic & Tax Normalization",
                category="FINANCIAL",
                status="PASS",
                expected="Math & tax reconciled",
                actual=f"Tax Mode: {extracted.get('taxMode')}",
                rationale=matching.get("taxReconciliationNote") or "Invoice math verified.",
            ))

        # R-07: Line-Item Scope & Bundling
        unapproved = matching.get("unapprovedLines") or []
        line_mode = matching.get("lineMatchMode")
        incidental_surcharge_ok = False
        if unapproved:
            extra_amt = sum(float(u.get("invoiceAmount") or 0) for u in unapproved)
            names = ", ".join(u["invoiceDescription"] for u in unapproved[:2])
            all_incidental = all(
                any(kw in (u.get("invoiceDescription") or "").lower() for kw in ("surcharge", "fuel", "freight", "shipping", "handling"))
                for u in unapproved
            )
            var_amt_pre = matching.get("varianceAmount")
            var_pct_pre = matching.get("variancePct")
            if (
                all_incidental
                and var_amt_pre is not None
                and var_pct_pre is not None
                and var_pct_pre <= auto_pct
                and var_amt_pre <= auto_abs
                and extra_amt <= auto_abs
            ):
                incidental_surcharge_ok = True
                rules.append(RuleEvaluation(
                    rule_id="R-07",
                    name="Line-Item Authorization Check",
                    category="LINE_ITEMS",
                    status="PASS",
                    expected=f"PO lines (or incidental <= +{auto_pct:g}% / +{format_usd(auto_abs)})",
                    actual=f"Incidental pass-through ({names}: {format_usd(extra_amt)})",
                    delta=f"+{format_usd(extra_amt)}",
                    rationale="Small freight/fuel surcharge is within auto-approve incidental tolerance policy.",
                ))
            else:
                rules.append(RuleEvaluation(
                    rule_id="R-07",
                    name="Line-Item Authorization Check",
                    category="LINE_ITEMS",
                    status="FAIL",
                    expected="All invoice lines authorized on PO",
                    actual=f"{len(unapproved)} unapproved line(s) ({format_usd(extra_amt)})",
                    delta=f"+{format_usd(extra_amt)}",
                    rationale=f"Uncontracted charge(s) found: {names}.",
                ))
        elif line_mode == "BUNDLED_SUMMARY":
            rules.append(RuleEvaluation(
                rule_id="R-07",
                name="Line-Item Authorization Check",
                category="LINE_ITEMS",
                status="PASS" if allow_bundled else "WARN",
                expected="Itemized 1:1 PO line match",
                actual=f"1 bundled line -> {matching.get('poLineCount')} PO lines",
                rationale="Vendor consolidated multiple PO items into one lump-sum line.",
            ))
        elif matching.get("lineReconciliation"):
            rules.append(RuleEvaluation(
                rule_id="R-07",
                name="Line-Item Authorization Check",
                category="LINE_ITEMS",
                status="PASS",
                expected="Authorized PO lines",
                actual=f"{len(matching['lineReconciliation'])} line(s) mapped",
                rationale="Every billed line maps cleanly to an open PO line item.",
            ))
        else:
            rules.append(RuleEvaluation(
                rule_id="R-07",
                name="Line-Item Authorization Check",
                category="LINE_ITEMS",
                status="SKIP",
                expected="Line items matched",
                actual="No line match available",
                rationale="Skipped because no PO or line table was resolved.",
            ))

        # R-08: Tolerance & Balance Threshold
        var_amt = matching.get("varianceAmount")
        var_pct = matching.get("variancePct")
        if var_amt is None or var_pct is None or not matching.get("poNumber") or po_kind in ("NONE", "NOT_FOUND"):
            rules.append(RuleEvaluation(
                rule_id="R-08",
                name="PO Tolerance & Balance Ceiling",
                category="TOLERANCE",
                status="SKIP",
                expected=f"<= +{auto_pct:g}% & +{format_usd(auto_abs)}",
                actual="Not evaluated",
                rationale="Requires both unambiguous invoice total and matched PO balance.",
            ))
            tol_band = "SKIP"
        elif var_amt <= 0.50:
            tol_band = "EXACT_OR_UNDER"
            rules.append(RuleEvaluation(
                rule_id="R-08",
                name="PO Tolerance & Balance Ceiling",
                category="TOLERANCE",
                status="PASS",
                expected=f"<= {format_usd(po_rem)}",
                actual=format_usd(extracted.get("totalAmount")),
                delta=f"{format_usd(var_amt)} ({var_pct:+.2f}%)",
                rationale="Invoice amount is within or equal to remaining PO authorization.",
            ))
        elif var_pct <= auto_pct and var_amt <= auto_abs:
            tol_band = "WITHIN_AUTO_TOLERANCE"
            rules.append(RuleEvaluation(
                rule_id="R-08",
                name="PO Tolerance & Balance Ceiling",
                category="TOLERANCE",
                status="PASS",
                expected=f"Auto band: <= +{auto_pct:g}% & +{format_usd(auto_abs)}",
                actual=format_usd(extracted.get("totalAmount")),
                delta=f"+{format_usd(var_amt)} (+{var_pct:.2f}%)",
                rationale="Minor positive variance falls inside configured auto-approval tolerance.",
            ))
        elif var_pct <= esc_pct and var_amt <= esc_abs:
            tol_band = "ESCALATE_BAND"
            rules.append(RuleEvaluation(
                rule_id="R-08",
                name="PO Tolerance & Balance Ceiling",
                category="TOLERANCE",
                status="WARN",
                expected=f"Auto <= +{auto_pct:g}% (Escalate <= +{esc_pct:g}%)",
                actual=format_usd(extracted.get("totalAmount")),
                delta=f"+{format_usd(var_amt)} (+{var_pct:.2f}%)",
                rationale="Variance exceeds auto-approve cap and requires AP Controller review.",
            ))
        else:
            tol_band = "HARD_BREACH"
            rules.append(RuleEvaluation(
                rule_id="R-08",
                name="PO Tolerance & Balance Ceiling",
                category="TOLERANCE",
                status="FAIL",
                expected=f"Hard ceiling: <= +{esc_pct:g}% / +{format_usd(esc_abs)}",
                actual=format_usd(extracted.get("totalAmount")),
                delta=f"+{format_usd(var_amt)} (+{var_pct:.2f}%)",
                rationale="Invoice exceeds remaining PO balance beyond hard rejection ceiling.",
            ))

        # Final Decision Precedence Gate
        hard_reject = (
            bool(dups)
            or tol_band == "HARD_BREACH"
            or (matching.get("vendorId") and v_status != "ACTIVE")
            or v_tax_mismatch
            or bool(matching.get("poVendorMismatch"))
            or (po_status in ("CANCELLED", "CLOSED") and po_kind == "EXPLICIT")
            or (po_rem is not None and po_rem <= 0 and po_kind == "EXPLICIT")
            or (bool(unapproved) and (var_amt or 0) > auto_abs)
        )

        missing_hold = (
            doc.read_incomplete
            or doc.ocr_incomplete
            or bool(missing_fields)
            or po_kind in ("NONE", "NOT_FOUND")
        )

        escalate_needed = (
            any(r.status == "WARN" for r in rules)
            or (bool(unapproved) and not incidental_surcharge_ok)
            or tol_band == "ESCALATE_BAND"
            or not matching.get("vendorId")
        )

        if hard_reject:
            status = "REJECTED"
        elif missing_hold:
            status = "HOLD_MISSING_INFO"
        elif escalate_needed:
            status = "ESCALATE_REVIEW"
        elif tol_band == "WITHIN_AUTO_TOLERANCE" and abs(var_amt or 0) > 0.50:
            status = "APPROVED_WITH_TOLERANCE"
        else:
            status = "AUTO_APPROVED"

        # Honest Confidence Scoring (adapted from ConfidenceValidator)
        coverage = self._build_coverage(doc, extracted)
        evidence_pts = sum(
            1 for k in ("invoiceNumber", "invoiceDate", "vendorName", "totalAmount")
            if extracted.get(k) is not None
        ) / 4.0
        source_quality = 0.25 if doc.read_incomplete else doc.ocr_confidence
        rule_penalty = 0.14 * sum(1 for r in rules if r.status == "FAIL") + 0.06 * sum(1 for r in rules if r.status == "WARN")
        if status == "HOLD_MISSING_INFO":
            confidence_score = round(max(0.18, min(0.49, source_quality * 0.4 + evidence_pts * 0.3)), 3)
        else:
            raw_conf = source_quality * 0.38 + evidence_pts * 0.37 + max(0.25, 0.98 - rule_penalty) * 0.25
            confidence_score = round(max(0.20, min(0.99, raw_conf)), 3)

        confidence_grade = (
            "HIGH" if confidence_score >= 0.80 else
            "MEDIUM" if confidence_score >= 0.55 else
            "LOW"
        )

        summary, next_action, draft = self._build_explanations(status, extracted, matching, rules, missing_fields)

        return {
            "status": status,
            "confidenceScore": confidence_score,
            "confidenceGrade": confidence_grade,
            "summary": summary,
            "nextAction": next_action,
            "draftCommunication": draft,
            "rules": [r.to_dict() for r in rules],
            "coverage": coverage,
            "warnings": list(dict.fromkeys(warnings)),
        }

    @staticmethod
    def _build_coverage(doc: NormalizedDocument, extracted: Dict[str, Any]) -> Dict[str, Any]:
        fields = {
            "invoiceNumber": "EXTRACTED" if extracted.get("invoiceNumber") else "MISSING",
            "invoiceDate": "EXTRACTED" if extracted.get("invoiceDate") else "MISSING",
            "vendorName": "EXTRACTED" if extracted.get("vendorName") else "MISSING",
            "poNumber": "EXTRACTED" if extracted.get("poNumber") else ("INFERRED_REF" if extracted.get("projectRef") else "MISSING"),
            "subtotal": "EXTRACTED" if extracted.get("subtotal") is not None else "MISSING",
            "taxAmount": "EXTRACTED" if extracted.get("taxAmount") is not None else "MISSING",
            "totalAmount": "CONFLICT" if extracted.get("totalConflict") else ("EXTRACTED" if extracted.get("totalAmount") is not None else "MISSING"),
            "lineItems": f"EXTRACTED ({len(extracted.get('lineItems') or [])})" if extracted.get("lineItems") else "MISSING",
        }
        unread = sum(1 for p in doc.pages if p.is_scanned and not p.ocr_used)
        total = max(1, doc.total_pages)
        return {
            "pagesTotal": doc.total_pages,
            "pagesUnread": unread,
            "readableShare": round((total - unread) / total, 3),
            "fields": fields,
        }

    @staticmethod
    def _build_explanations(
        status: str,
        extracted: Dict[str, Any],
        matching: Dict[str, Any],
        rules: List[RuleEvaluation],
        missing_fields: List[str],
    ) -> tuple[str, str, Dict[str, Any]]:
        inv_no = extracted.get("invoiceNumber") or "UNNUMBERED_DOCUMENT"
        vendor = matching.get("vendorName") or extracted.get("vendorName") or "Unknown Vendor"
        po = matching.get("poNumber") or "No PO"
        cur = extracted.get("currency", "USD")
        tot = format_usd(extracted.get("totalAmount"), cur)
        rem = format_usd(matching.get("poRemainingBefore"), cur)
        var_amt = matching.get("varianceAmount")
        var_pct = matching.get("variancePct")

        if status == "AUTO_APPROVED":
            summary = (
                f"Invoice {inv_no} from {vendor} for {tot} matches {po} cleanly across all line items, "
                f"tax calculation, and active vendor checks. Ready for straight-through ERP posting."
            )
            action = "Auto-posted to AP Ledger & scheduled per vendor payment terms."
            draft = {
                "type": "ERP_POSTING_PAYLOAD",
                "title": "ERP Voucher Posting Payload",
                "body": {
                    "voucherType": "AP_VENDOR_INVOICE",
                    "vendorId": matching.get("vendorId"),
                    "invoiceNumber": inv_no,
                    "invoiceDate": extracted.get("invoiceDate"),
                    "poNumber": po,
                    "costCenter": matching.get("poCostCenter"),
                    "subtotal": extracted.get("subtotal"),
                    "taxAmount": extracted.get("taxAmount") or 0.0,
                    "totalAmount": extracted.get("totalAmount"),
                    "approvalMode": "STRAIGHT_THROUGH_AUTO",
                },
            }
            return summary, action, draft

        if status == "APPROVED_WITH_TOLERANCE":
            prior = format_usd(matching.get("poBilledBefore"))
            summary = (
                f"Scanned invoice {inv_no} from {vendor} ({tot}) matched against remaining split-PO balance "
                f"on {po} ({rem} remaining after {prior} prior settled). Variance of {format_usd(var_amt)} ({var_pct:+.2f}%) "
                f"is inside the ±2% / $500 tolerance policy; approved and booked."
            )
            action = "Posted to AP Ledger with Tolerance Variance Note; PO balance updated."
            draft = {
                "type": "ERP_POSTING_PAYLOAD",
                "title": "ERP Voucher Posting Payload (Tolerance Applied)",
                "body": {
                    "voucherType": "AP_VENDOR_INVOICE",
                    "vendorId": matching.get("vendorId"),
                    "invoiceNumber": inv_no,
                    "invoiceDate": extracted.get("invoiceDate"),
                    "poNumber": po,
                    "remainingBefore": matching.get("poRemainingBefore"),
                    "varianceApplied": var_amt,
                    "totalAmount": extracted.get("totalAmount"),
                    "approvalMode": "AUTO_WITH_TOLERANCE",
                },
            }
            return summary, action, draft

        if status == "ESCALATE_REVIEW":
            warns = [r.rationale for r in rules if r.status in ("WARN", "FAIL")]
            summary = (
                f"Invoice {inv_no} from {vendor} ({tot}) linked to {po} ({matching.get('poMatchKind')} match), "
                f"but requires AP Controller sign-off: {' '.join(warns[:2])}"
            )
            action = "Awaiting AP Controller confirmation to Approve & Book or Reject."
            draft = {
                "type": "REVIEWER_CHECKLIST",
                "title": "Controller Sign-Off Brief",
                "body": {
                    "poCandidate": po,
                    "matchMethod": matching.get("poMatchKind"),
                    "taxAnalysis": matching.get("taxReconciliationNote"),
                    "lineMode": matching.get("lineMatchMode"),
                    "reviewPrompts": [r.rationale for r in rules if r.status in ("WARN", "FAIL")],
                },
            }
            return summary, action, draft

        if status == "HOLD_MISSING_INFO":
            gaps = missing_fields or ["Valid Purchase Order reference"]
            summary = (
                f"Held document from {vendor}: missing or conflicting mandatory audit keys ({', '.join(gaps)}). "
                f"No values were fabricated; vendor clarification is required before matching or payment."
            )
            action = "Hold payment; send automated clarification request to vendor billing contact."
            email_text = (
                f"Subject: Action Required — Clarification Needed for Invoice Submission ({vendor})\n\n"
                f"Hello {vendor} Billing Team,\n\n"
                f"We received your billing document ({extracted.get('projectRef') or 'recent submission'}), "
                f"but cannot process it for payment due to missing/ambiguous audit fields:\n"
                + "\n".join(f"  • {g}" for g in gaps)
                + "\n\nPlease reply with a corrected PDF tax invoice stating a formal Invoice Number, "
                "Issue Date, Purchase Order reference, and confirmed payable total.\n\n"
                "Thank you,\nAccounts Payable Operations"
            )
            draft = {"type": "VENDOR_EMAIL_DRAFT", "title": "Vendor Clarification Request", "body": email_text}
            return summary, action, draft

        # REJECTED
        fail_reasons = [f"{r.name}: {r.rationale}" for r in rules if r.status == "FAIL"]
        summary = (
            f"Rejected invoice {inv_no} from {vendor} ({tot}): "
            + (" ".join(fail_reasons[:2]) if fail_reasons else "Failed AP compliance policy.")
        )
        action = "Blocked from ERP payment queue; formal dispute notice prepared for vendor."
        email_text = (
            f"Subject: Invoice Rejected / Dispute Notice — {inv_no} ({po})\n\n"
            f"Hello {vendor} Accounts Receivable,\n\n"
            f"Invoice {inv_no} totaling {tot} could not be approved under Purchase Order {po} "
            f"for the following reason(s):\n"
            + "\n".join(f"  • {reason}" for reason in fail_reasons)
            + "\n\nPlease issue a credit memo / revised invoice aligned with authorized PO terms.\n\n"
            "Regards,\nAccounts Payable Control"
        )
        draft = {"type": "VENDOR_DISPUTE_DRAFT", "title": "Formal Rejection / Dispute Notice", "body": email_text}
        return summary, action, draft
