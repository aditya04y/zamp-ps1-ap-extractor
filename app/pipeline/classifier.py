"""Document & Billing-Region Classifier.

Adapted from `services/eligibility/document_classifier.py` and `section_filter.py`
for AP invoices: distinguishes machine-readable tax invoices, scanned invoices,
proforma/draft statements, and credit notes, and tags billing zones per page.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from app.models import NormalizedDocument

_ZONE_PATTERNS = [
    ("HEADER_METADATA", r"\b(?:invoice\s*(?:no|number|#)|bill\s*no|tax\s+invoice|proforma|credit\s+memo|invoice\s+date|due\s+date)\b"),
    ("VENDOR_BLOCK", r"\b(?:remit\s+to|from|billed\s+by|vendor|ein|tin|gstin|tax\s*id|routing|account)\b"),
    ("PO_REFERENCE", r"\b(?:p\.?\s*o\.?\s*(?:no|number|#)|purchase\s+order|project\s*(?:ref|code)|engagement|work\s+order)\b"),
    ("LINE_ITEMS_TABLE", r"\b(?:description|qty|quantity|unit\s+price|rate|line\s+total|amount|bundled|package|deliverables?)\b"),
    ("TAX_AND_TOTALS", r"\b(?:sub[\s-]*total|tax|gst|vat|sales\s+tax|inclusive|total\s+due|balance\s+due|amount\s+due|grand\s+total)\b"),
]


class InvoiceClassifier:
    """Classifies invoice document type, page table complexity, and billing regions."""

    @staticmethod
    def classify(doc: NormalizedDocument) -> Dict[str, Any]:
        if doc.read_incomplete or not doc.full_text.strip():
            doc.doc_kind = "UNKNOWN_UNREADABLE"
            return {
                "docKind": doc.doc_kind,
                "isScanned": doc.is_scanned,
                "pages": [p.to_dict() for p in doc.pages],
                "zonesFound": [],
                "ambiguitySignals": ["Document text unreadable or empty"],
            }

        full_lower = doc.full_text.lower()
        name_lower = doc.filename.lower()

        if "credit memo" in full_lower or "credit note" in full_lower or "credit" in name_lower:
            doc_kind = "CREDIT_MEMO"
        elif (
            "proforma" in full_lower
            or "pro forma" in full_lower
            or "draft" in full_lower
            or "statement reference" in full_lower
            or "proforma" in name_lower
        ):
            doc_kind = "PROFORMA_OR_STATEMENT"
        elif doc.is_scanned or bool(doc.ocr_pages):
            doc_kind = "SCANNED_INVOICE"
        else:
            doc_kind = "TAX_INVOICE"

        doc.doc_kind = doc_kind
        all_zones: List[str] = []
        for page in doc.pages:
            page_zones: List[str] = []
            for zone_name, pat in _ZONE_PATTERNS:
                if re.search(pat, page.text, re.I):
                    page_zones.append(zone_name)
                    if zone_name not in all_zones:
                        all_zones.append(zone_name)
            page.zones = page_zones
            if page.kind == "NATIVE_TEXT" and ("LINE_ITEMS_TABLE" in page_zones or page.text.count("$") >= 3):
                page.kind = "HYBRID_TABLE"

        ambiguity_signals: List[str] = []
        if doc_kind in {"SCANNED_INVOICE", "PROFORMA_OR_STATEMENT"}:
            ambiguity_signals.append(f"Document classified as {doc_kind}")
        if "PO_REFERENCE" not in all_zones:
            ambiguity_signals.append("No explicit PO reference zone header detected")
        if re.search(r"inclusive\s+of|embedded\s+tax|tax[\s-]*(?:incl|exempt)", full_lower):
            ambiguity_signals.append("Embedded or conditional tax phrasing detected")
        if re.search(r"\bbundl(?:ed|e)\b|\blump\s*sum\b|\bpackage\b", full_lower):
            ambiguity_signals.append("Potentially bundled line-item description detected")
        if re.search(r"\btbd\b|\bpending\b|\bor\s+\$[\d,]+", full_lower):
            ambiguity_signals.append("Placeholder or conflicting monetary statement detected")

        return {
            "docKind": doc_kind,
            "isScanned": doc.is_scanned,
            "zonesFound": all_zones,
            "ambiguitySignals": ambiguity_signals,
            "pages": [p.to_dict() for p in doc.pages],
        }
