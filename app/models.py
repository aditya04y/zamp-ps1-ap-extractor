"""Typed models for the AP invoice extraction, grounding, and decision pipeline."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class WordBox:
    text: str
    x: float
    y: float
    w: float
    h: float
    confidence: float = 0.99

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class NormalizedPage:
    page_no: int
    text: str
    raw_text: str = ""
    kind: str = "NATIVE_TEXT"
    confidence: float = 0.98
    is_scanned: bool = False
    ocr_used: bool = False
    char_count: int = 0
    width_px: int = 0
    height_px: int = 0
    image_path: str = ""
    image_url: str = ""
    words: List[WordBox] = field(default_factory=list)
    zones: List[str] = field(default_factory=list)

    def to_dict(self, include_words: bool = False) -> Dict[str, Any]:
        data = {
            "pageNo": self.page_no,
            "kind": self.kind,
            "confidence": round(self.confidence, 3),
            "isScanned": self.is_scanned,
            "ocrUsed": self.ocr_used,
            "charCount": self.char_count,
            "widthPx": self.width_px,
            "heightPx": self.height_px,
            "imageUrl": self.image_url,
            "zones": self.zones,
            "textPreview": self.text[:500],
        }
        if include_words:
            data["words"] = [w.to_dict() for w in self.words]
        return data


@dataclass
class NormalizedDocument:
    filename: str
    file_path: str
    sha256: str
    file_size_bytes: int
    doc_kind: str = "TAX_INVOICE"
    total_pages: int = 0
    pages: List[NormalizedPage] = field(default_factory=list)
    full_text: str = ""
    is_scanned: bool = False
    ocr_confidence: float = 0.98
    ocr_incomplete: bool = False
    read_incomplete: bool = False
    warnings: List[str] = field(default_factory=list)
    ocr_pages: List[int] = field(default_factory=list)

    def get_page(self, page_no: int) -> Optional[NormalizedPage]:
        for p in self.pages:
            if p.page_no == page_no:
                return p
        return None

    def get_page_text(self, page_no: int) -> str:
        page = self.get_page(page_no)
        return page.text if page else ""


@dataclass
class EvidenceCitation:
    id: str
    field: str
    label: str
    value: str
    category: str  # IDENTITY | VENDOR | PO_REF | FINANCIAL | LINE_ITEM | DISCREPANCY
    status: str = "VERIFIED"  # VERIFIED | INFERRED | WARNING | MISSING | CONFLICT
    page_number: Optional[int] = None
    highlight_text: str = ""
    rects: List[Dict[str, float]] = field(default_factory=list)
    source: str = "DETERMINISTIC"  # DETERMINISTIC | OCR | GEMINI_GROUNDED | LEDGER
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "field": self.field,
            "label": self.label,
            "value": self.value,
            "category": self.category,
            "status": self.status,
            "pageNumber": self.page_number,
            "highlightText": self.highlight_text,
            "rects": self.rects,
            "source": self.source,
            "note": self.note,
        }


@dataclass
class ExtractedLineItem:
    line_no: int
    description: str
    qty: Optional[float] = None
    unit_price: Optional[float] = None
    amount: Optional[float] = None
    tax_included: bool = False
    page_number: Optional[int] = None
    highlight_text: str = ""
    source: str = "DETERMINISTIC"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lineNo": self.line_no,
            "description": self.description,
            "qty": self.qty,
            "unitPrice": self.unit_price,
            "amount": self.amount,
            "taxIncluded": self.tax_included,
            "pageNumber": self.page_number,
            "highlightText": self.highlight_text,
            "source": self.source,
        }


@dataclass
class RuleEvaluation:
    rule_id: str
    name: str
    category: str
    status: str  # PASS | WARN | FAIL | SKIP
    expected: str
    actual: str
    delta: str = ""
    rationale: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
