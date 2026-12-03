"""Procurement Ledger Matching & Line-Item / Tax Reconciliation Engine."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set

from app.db import LedgerDB
from app.models import NormalizedDocument
from app.pipeline.pattern_engine import format_usd

_STOPWORDS = {
    "the", "and", "for", "with", "from", "of", "in", "to", "a", "an", "on", "at",
    "by", "or", "is", "as", "per", "services", "service", "q1", "q2", "q3", "q4",
}


def _tokens(text: str) -> Set[str]:
    return {
        tok for tok in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(tok) >= 2 and tok not in _STOPWORDS
    }


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class ProcurementMatcher:
    """Matches extracted invoice data against Vendors, POs, Split-PO Balances, and Duplicate Rules."""

    def __init__(self, db: LedgerDB):
        self.db = db

    def match(
        self,
        doc: NormalizedDocument,
        extracted: Dict[str, Any],
        policy: Dict[str, Any],
    ) -> Dict[str, Any]:
        vendors = self.db.list_vendors()
        pos = self.db.list_purchase_orders()

        # 1. Vendor Resolution
        matched_vendor: Optional[Dict[str, Any]] = None
        vendor_match_method = "UNMATCHED"
        vendor_tax_mismatch = False

        ext_vendor_name = (extracted.get("vendorName") or "").strip()
        ext_ein = (extracted.get("vendorTaxId") or "").strip()

        if ext_ein:
            for v in vendors:
                if v["tax_id"].strip() == ext_ein:
                    matched_vendor = v
                    vendor_match_method = "TAX_ID_EXACT"
                    break

        if not matched_vendor and ext_vendor_name:
            ext_low = ext_vendor_name.lower()
            ext_toks = _tokens(ext_vendor_name)
            best_v_score = 0.0
            for v in vendors:
                names = [v["legal_name"]] + list(v.get("aliases") or [])
                for cand in names:
                    c_low = cand.lower()
                    if ext_low == c_low or ext_low in c_low or c_low in ext_low:
                        matched_vendor = v
                        vendor_match_method = "NAME_EXACT"
                        best_v_score = 1.0
                        break
                    score = _jaccard(ext_toks, _tokens(cand))
                    if score > best_v_score and score >= 0.50:
                        best_v_score = score
                        matched_vendor = v
                        vendor_match_method = "NAME_FUZZY"
                if best_v_score == 1.0:
                    break

        if matched_vendor and ext_ein and matched_vendor["tax_id"].strip() != ext_ein:
            vendor_tax_mismatch = True

        vendor_id = matched_vendor["vendor_id"] if matched_vendor else None
        vendor_status = matched_vendor["status"] if matched_vendor else "UNKNOWN"

        # 2. PO Resolution (Explicit vs Implied)
        matched_po: Optional[Dict[str, Any]] = None
        po_match_kind = "NONE"
        candidate_pos: List[Dict[str, Any]] = []
        ext_po = (extracted.get("poNumber") or "").strip().upper()
        ext_proj = (extracted.get("projectRef") or "").strip().upper()
        inv_total = extracted.get("totalAmount")
        inv_sub = extracted.get("subtotal")
        inv_lines = extracted.get("lineItems") or []
        doc_tokens = _tokens(doc.full_text)

        if ext_po:
            for po in pos:
                if po["po_number"].upper() == ext_po:
                    matched_po = po
                    po_match_kind = "EXPLICIT"
                    break
            if not matched_po:
                po_match_kind = "NOT_FOUND"
        else:
            # Implied PO scoring across open/partial POs (prefer matching vendor)
            pool = [p for p in pos if p["vendor_id"] == vendor_id] if vendor_id else pos
            for po in pool:
                if po["status"] == "CANCELLED":
                    continue
                score = 0.0
                reasons: List[str] = []
                if po["vendor_id"] == vendor_id:
                    score += 0.15
                    reasons.append("Vendor match")
                if ext_proj and po["project_code"].upper() == ext_proj:
                    score += 0.45
                    reasons.append(f"Project code {po['project_code']} matches Ref")
                elif po["project_code"].lower() in doc.full_text.lower():
                    score += 0.40
                    reasons.append(f"Project code {po['project_code']} cited in body")

                rem_tot = float(po["remaining_total"])
                if inv_total is not None and rem_tot > 0:
                    pct_diff = abs(inv_total - rem_tot) / rem_tot
                    if pct_diff <= 0.005:
                        score += 0.30
                        reasons.append(f"Exact amount match to remaining {format_usd(rem_tot)}")
                    elif pct_diff <= 0.05:
                        score += 0.22
                        reasons.append(f"Within 5% of remaining {format_usd(rem_tot)}")
                    elif pct_diff <= 0.15:
                        score += 0.10
                        reasons.append("Approximate amount proximity")

                po_desc_tokens = _tokens(" ".join(ln["description"] for ln in po["lines"]) + " " + po.get("notes", ""))
                overlap = _jaccard(doc_tokens & po_desc_tokens, po_desc_tokens)
                if overlap > 0.15:
                    pts = round(min(0.25, overlap * 0.45), 2)
                    score += pts
                    reasons.append(f"Line/scope overlap ({int(overlap * 100)}%)")

                candidate_pos.append({
                    "poNumber": po["po_number"],
                    "vendorId": po["vendor_id"],
                    "projectCode": po["project_code"],
                    "remainingTotal": rem_tot,
                    "score": round(min(0.99, score), 2),
                    "reasons": reasons,
                })

            candidate_pos.sort(key=lambda c: c["score"], reverse=True)
            if candidate_pos and candidate_pos[0]["score"] >= 0.55:
                top_po_num = candidate_pos[0]["poNumber"]
                matched_po = next((p for p in pos if p["po_number"] == top_po_num), None)
                po_match_kind = "IMPLIED"

        po_vendor_mismatch = bool(matched_po and vendor_id and matched_po["vendor_id"] != vendor_id)

        # 3. Duplicate Detection
        duplicates = self.db.find_duplicates(
            sha256=doc.sha256,
            vendor_id=vendor_id,
            invoice_number=extracted.get("invoiceNumber"),
            po_number=matched_po["po_number"] if matched_po else (ext_po or None),
            total_amount=inv_total,
            invoice_date=extracted.get("invoiceDate"),
            window_days=int(policy.get("fuzzy_duplicate_window_days", 7)),
        )

        # 4. Split-PO Remaining Balance & Variance Math
        po_total = float(matched_po["total_amount"]) if matched_po else None
        po_billed_before = float(matched_po["billed_total"]) if matched_po else None
        po_remaining_before = float(matched_po["remaining_total"]) if matched_po else None
        po_remaining_sub = float(matched_po["remaining_subtotal"]) if matched_po else None

        # Normalize tax basis for fair apples-to-apples comparison
        effective_inv_total = inv_total
        effective_inv_sub = inv_sub
        tax_note = "Standard tax alignment."
        if matched_po:
            if extracted.get("taxMode") == "EMBEDDED" and matched_po["tax_mode"] == "EXCLUSIVE":
                rate = extracted.get("taxRatePct") or matched_po.get("tax_rate") or 0.0
                if effective_inv_total is not None and rate > 0:
                    effective_inv_sub = round(effective_inv_total / (1.0 + rate / 100.0), 2)
                    tax_note = (
                        f"Invoice embeds {rate:g}% tax inside gross {format_usd(effective_inv_total)}; "
                        f"backed out pre-tax {format_usd(effective_inv_sub)} vs PO pre-tax {format_usd(po_remaining_sub)}."
                    )
            elif matched_po["tax_mode"] == "EXEMPT_FREIGHT" and (extracted.get("taxAmount") or 0) == 0:
                tax_note = "Freight PO is tax-exempt; $0.00 invoice tax matches PO policy."
            elif extracted.get("taxAmount") is not None and matched_po.get("tax_amount") is not None:
                tax_note = f"Separated tax {format_usd(extracted['taxAmount'])} vs PO expected tax {format_usd(matched_po['tax_amount'])}."

        variance_amount: Optional[float] = None
        variance_pct: Optional[float] = None
        if matched_po and effective_inv_total is not None and po_remaining_before is not None:
            variance_amount = round(effective_inv_total - po_remaining_before, 2)
            base = po_remaining_before if po_remaining_before > 0 else po_total
            variance_pct = round((variance_amount / base) * 100.0, 2) if base and base > 0 else 0.0

        # 5. Line-Item Reconciliation (Itemized vs Bundled vs Extra Unapproved Lines)
        line_match_mode = "UNMATCHED"
        line_reconciliation: List[Dict[str, Any]] = []
        unapproved_lines: List[Dict[str, Any]] = []

        if matched_po and inv_lines:
            po_lines = matched_po["lines"]
            is_bundled_text = any(
                re.search(r"\bbundl(?:ed|e)\b|\bpackage\b|\blump\s*sum\b|\bconsolidated\b", ln["description"], re.I)
                for ln in inv_lines
            )
            if len(inv_lines) == 1 and len(po_lines) > 1 and (is_bundled_text or abs((variance_pct or 0.0)) <= 5.0):
                line_match_mode = "BUNDLED_SUMMARY"
                bundled = inv_lines[0]
                line_reconciliation.append({
                    "invoiceLineNo": bundled["lineNo"],
                    "invoiceDescription": bundled["description"],
                    "invoiceAmount": bundled["amount"],
                    "matchStatus": "BUNDLED_TO_PO",
                    "matchedPoLines": [
                        {"lineNo": pl["line_no"], "sku": pl["sku"], "description": pl["description"], "poTotal": pl["line_total"]}
                        for pl in po_lines
                    ],
                    "delta": variance_amount,
                    "note": f"1 bundled invoice line covers all {len(po_lines)} itemized PO lines.",
                })
            else:
                line_match_mode = "ITEMIZED"
                used_po_lines: Set[int] = set()
                for il in inv_lines:
                    il_toks = _tokens(il["description"])
                    best_pl = None
                    best_sim = 0.0
                    for pl in po_lines:
                        if pl["line_no"] in used_po_lines:
                            continue
                        sim = _jaccard(il_toks, _tokens(pl["description"]))
                        # Boost if exact amount match
                        if il.get("amount") is not None and abs(float(il["amount"]) - float(pl["line_total"])) <= 0.5:
                            sim += 0.25
                        if sim > best_sim:
                            best_sim = sim
                            best_pl = pl

                    if best_pl and best_sim >= 0.25:
                        used_po_lines.add(best_pl["line_no"])
                        inv_amt = float(il["amount"]) if il.get("amount") is not None else 0.0
                        po_amt = float(best_pl["line_total"])
                        delta = round(inv_amt - po_amt, 2)
                        status = "EXACT_MATCH" if abs(delta) <= 0.05 else "VARIANCE"
                        line_reconciliation.append({
                            "invoiceLineNo": il["lineNo"],
                            "invoiceDescription": il["description"],
                            "invoiceAmount": inv_amt,
                            "poLineNo": best_pl["line_no"],
                            "poSku": best_pl["sku"],
                            "poDescription": best_pl["description"],
                            "poAmount": po_amt,
                            "delta": delta,
                            "matchStatus": status,
                            "similarity": round(min(1.0, best_sim), 2),
                        })
                    else:
                        inv_amt = float(il["amount"]) if il.get("amount") is not None else 0.0
                        unapproved_item = {
                            "invoiceLineNo": il["lineNo"],
                            "invoiceDescription": il["description"],
                            "invoiceAmount": inv_amt,
                            "matchStatus": "UNAPPROVED_EXTRA_LINE",
                            "delta": inv_amt,
                            "note": "Line item does not exist on the authorized Purchase Order.",
                        }
                        line_reconciliation.append(unapproved_item)
                        unapproved_lines.append(unapproved_item)
        elif inv_lines:
            # Preserve extracted invoice lines in UI even when no PO exists in ledger
            for il in inv_lines:
                line_reconciliation.append({
                    "invoiceLineNo": il["lineNo"],
                    "invoiceDescription": il["description"],
                    "invoiceAmount": il.get("amount"),
                    "matchStatus": "NO_PO_LINKED",
                    "note": "Extracted from invoice (no matching PO in ledger).",
                })

        return {
            "vendorId": vendor_id,
            "vendorName": matched_vendor["legal_name"] if matched_vendor else ext_vendor_name,
            "vendorStatus": vendor_status,
            "vendorMatchMethod": vendor_match_method,
            "vendorTaxMismatch": vendor_tax_mismatch,
            "poNumber": matched_po["po_number"] if matched_po else (ext_po or None),
            "poMatchKind": po_match_kind,
            "poStatus": matched_po["status"] if matched_po else None,
            "poProjectCode": matched_po["project_code"] if matched_po else None,
            "poCostCenter": matched_po["cost_center"] if matched_po else None,
            "poTaxMode": matched_po["tax_mode"] if matched_po else None,
            "poTaxRate": matched_po["tax_rate"] if matched_po else None,
            "poTotalAmount": po_total,
            "poBilledBefore": po_billed_before,
            "poRemainingBefore": po_remaining_before,
            "poRemainingSubtotal": po_remaining_sub,
            "poLineCount": len(matched_po["lines"]) if matched_po else 0,
            "poSettledHistory": matched_po["settled_invoices"] if matched_po else [],
            "poVendorMismatch": po_vendor_mismatch,
            "candidatePOs": candidate_pos[:3],
            "duplicates": duplicates,
            "normalizedInvoiceSubtotal": effective_inv_sub,
            "taxReconciliationNote": tax_note,
            "varianceAmount": variance_amount,
            "variancePct": variance_pct,
            "lineMatchMode": line_match_mode,
            "lineReconciliation": line_reconciliation,
            "unapprovedLines": unapproved_lines,
        }
