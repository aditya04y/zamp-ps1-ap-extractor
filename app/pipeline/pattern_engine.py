"""Deterministic Invoice Extraction & Arithmetic Audit Engine.

Adapted from `services/eligibility/pattern_engine.py`:
extracts structured AP fields with verbatim page-grounded quotes, normalizes
dates and multi-currency amounts, parses English amount-in-words, reconstructs
2D spatial WordBox tables (with border-aware cell re-OCR when table rules hide a
summary number), detects embedded vs separated tax, flags conflicting totals,
and audits line-item math before any LLM step runs.
"""

from __future__ import annotations

from collections import deque
import datetime
import math
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from app.models import ExtractedLineItem, NormalizedDocument, NormalizedPage, WordBox
from app.pipeline.evidence import resolve_evidence

_PLACEHOLDER_RE = re.compile(
    r"^(?:tbd|n/?a|none|pending|draft|unassigned|missing|to\s+be\s+(?:assigned|confirmed)|x{3,}|-{2,}|_{2,})$",
    re.I,
)

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_CURR_REQ = r"(?:\$|USD\s*\$?|INR\s*|Rs\.?\s*|₹|€|£)"
_CURR_OPT = r"(?:(?:\$|USD\s*\$?|INR\s*|Rs\.?\s*|₹|€|£)\s*)?"
_MONEY_RE = re.compile(rf"{_CURR_REQ}\s*(\d[\d,]*(?:\.\d{{1,2}})?)", re.I)

_WORDS_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_WORDS_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_WORDS_SCALES = {
    "hundred": 100, "thousand": 1000, "lakh": 100000, "lac": 100000,
    "million": 1000000, "crore": 10000000,
}


def format_usd(amount: Optional[float], currency: str = "USD") -> str:
    if amount is None or not isinstance(amount, (int, float)) or not math.isfinite(float(amount)):
        return "Not Specified"
    sign = "-" if amount < 0 else ""
    sym = {"INR": "₹", "EUR": "€", "GBP": "£"}.get((currency or "USD").upper(), "$")
    return f"{sign}{sym}{abs(float(amount)):,.2f}"


def parse_money(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if math.isfinite(val) and val >= 0 else None
    cleaned = re.sub(r"[^\d.]", "", str(raw))
    if not cleaned:
        return None
    # Reject malformed multi-dot tokens like "1.2.3"
    if cleaned.count(".") > 1:
        return None
    try:
        val = float(cleaned)
        return round(val, 2) if math.isfinite(val) and val >= 0 else None
    except ValueError:
        return None


def parse_date_iso(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if not s or _PLACEHOLDER_RE.match(s):
        return None
    # ISO YYYY-MM-DD
    m = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            pass
    # MM/DD/YYYY or DD/MM/YYYY
    m = re.search(r"\b(\d{1,2})[-/](\d{1,2})[-/](20\d{2})\b", s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        mo, d = (a, b) if a <= 12 else (b, a)
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            pass
    # Month DD, YYYY
    m = re.search(r"\b([A-Za-z]+)\s+(\d{1,2}),?\s+(20\d{2})\b", s)
    if m and m.group(1).lower() in _MONTHS:
        try:
            return datetime.date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()
        except ValueError:
            pass
    # DD Month YYYY / DD-Mon-YY
    m = re.search(r"\b(\d{1,2})[-/\s]+([A-Za-z]{3,9})[-/\s]+(\d{2,4})\b", s)
    if m and m.group(2).lower() in _MONTHS:
        yr = int(m.group(3))
        if yr < 100:
            yr += 2000
        try:
            return datetime.date(yr, _MONTHS[m.group(2).lower()], int(m.group(1))).isoformat()
        except ValueError:
            pass
    return None


def _parse_words_number(words_chunk: str) -> Optional[int]:
    """Convert English number words like 'Five Hundred Thirty One' into an integer."""
    tokens = re.findall(r"[a-z]+", words_chunk.lower())
    total = 0
    current = 0
    seen = False
    for tok in tokens:
        if tok in ("and", "only", "inr", "rupees", "rs", "usd", "dollars"):
            continue
        if tok in _WORDS_UNITS:
            current += _WORDS_UNITS[tok]
            seen = True
        elif tok in _WORDS_TENS:
            current += _WORDS_TENS[tok]
            seen = True
        elif tok == "hundred":
            current = max(1, current) * 100
            seen = True
        elif tok in _WORDS_SCALES:
            scale = _WORDS_SCALES[tok]
            total += max(1, current) * scale
            current = 0
            seen = True
        else:
            break
    if not seen:
        return None
    return total + current


def parse_amount_words_doc(doc: NormalizedDocument) -> Optional[Tuple[float, int, str]]:
    """Scan pages for explicit amount-in-words lines (Tally/ERP GST & Indian receipts)."""
    cue_next_re = re.compile(r"amount\s+(?:chargeable|payable|in\s+words)|rupees\s+in\s+words|total\s+(?:amount\s+)?in\s+words", re.I)
    curr_only_re = re.compile(r"^\s*(?:INR|Rs\.?|Rupees|USD|Dollars)\s+([A-Za-z\s\-]{4,90}?)(?:\s+only)?\s*$", re.I)

    for page in doc.pages:
        lines = [ln.strip() for ln in page.text.splitlines() if ln.strip()]
        for idx, line in enumerate(lines):
            # Case 1: Inline "... only" after cue or currency word
            if cue_next_re.search(line) and idx + 1 < len(lines):
                cand_line = lines[idx + 1]
                m = curr_only_re.match(cand_line)
                raw_phrase = cand_line if m else None
                if not raw_phrase and re.search(r"\bonly\b", cand_line, re.I):
                    raw_phrase = cand_line
                if raw_phrase:
                    whole_part, _, dec_part = re.split(r"\band\b\s+(?=[a-z\s]+(?:paise|cents)\b)", raw_phrase, maxsplit=1, flags=re.I) if re.search(r"\b(?:paise|cents)\b", raw_phrase, re.I) else (raw_phrase, "", "")
                    whole_val = _parse_words_number(re.sub(r"^(?:INR|Rs\.?|Rupees|USD|Dollars)\b", "", whole_part, flags=re.I))
                    if whole_val is not None and whole_val > 0:
                        frac = (_parse_words_number(dec_part) or 0) / 100.0 if dec_part else 0.0
                        return round(whole_val + frac, 2), page.page_no, cand_line
            m = curr_only_re.match(line)
            if m and re.search(r"\bonly\b", line, re.I):
                whole_val = _parse_words_number(m.group(1))
                if whole_val is not None and whole_val > 0:
                    return float(whole_val), page.page_no, line
    return None


def _is_placeholder(val: str) -> bool:
    s = re.sub(r"\s+", " ", (val or "").strip(" :;#-"))
    if not s or len(s) < 2:
        return True
    if _PLACEHOLDER_RE.match(s):
        return True
    if re.search(r"\b(?:tbd|to\s+be\s+assigned|pending|not\s+assigned)\b", s, re.I):
        return True
    return False


def _cluster_words_into_rows(words: List[WordBox]) -> List[List[WordBox]]:
    """Group WordBox tokens with similar vertical baselines into reading-order visual rows."""
    if not words:
        return []
    heights = sorted(w.h for w in words if 0.002 <= w.h <= 0.06)
    med_h = heights[len(heights) // 2] if heights else 0.01
    y_tol = max(0.0085, min(0.022, med_h * 0.72))

    ordered = sorted(words, key=lambda wb: (wb.y + wb.h * 0.5, wb.x))
    rows: List[List[WordBox]] = []
    cur_row: List[WordBox] = []
    cur_mid_y: Optional[float] = None

    for wb in ordered:
        mid_y = wb.y + wb.h * 0.5
        if cur_mid_y is None or abs(mid_y - cur_mid_y) <= y_tol:
            cur_row.append(wb)
            # Running mean keeps skewed rows chained gently without jumping across lines
            cur_mid_y = sum(w.y + w.h * 0.5 for w in cur_row) / len(cur_row)
        else:
            cur_row.sort(key=lambda w: w.x)
            rows.append(cur_row)
            cur_row = [wb]
            cur_mid_y = mid_y
    if cur_row:
        cur_row.sort(key=lambda w: w.x)
        rows.append(cur_row)
    return rows


def _clean_ocr_numeric_cell(image_path: str, box: Tuple[float, float, float, float]) -> Optional[Tuple[str, float]]:
    """Read a tight table cell using adaptive paper flattening + BFS border-frame removal."""
    tesseract_bin = shutil.which("tesseract")
    path = Path(image_path) if image_path else None
    if not tesseract_bin or not path or not path.exists():
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None

    try:
        img = Image.open(path).convert("L")
        W, H = img.size
        x0, y0, x1, y1 = box
        crop = img.crop((
            max(0, int(W * x0)),
            max(0, int(H * y0)),
            min(W, int(W * x1)),
            min(H, int(H * y1)),
        ))
        if crop.width < 12 or crop.height < 6:
            return None
        crop = crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS)
        cw, ch = crop.size
        pix = crop.load()

        vals = sorted(pix[x, y] for y in range(ch) for x in range(cw))
        bg = vals[int(len(vals) * 0.70)] if vals else 220
        thresh = max(80, bg - 35)
        dark = [[pix[x, y] < thresh for x in range(cw)] for y in range(ch)]
        visited = [[False] * cw for _ in range(ch)]

        # Erase table borders & long framing rules (connected components touching edges or wide/tall strokes)
        for sy in range(ch):
            for sx in range(cw):
                if dark[sy][sx] and not visited[sy][sx]:
                    q = deque([(sx, sy)])
                    visited[sy][sx] = True
                    comp = []
                    minx = maxx = sx
                    miny = maxy = sy
                    touches = False
                    while q:
                        x, y = q.popleft()
                        comp.append((x, y))
                        if x < minx:
                            minx = x
                        if x > maxx:
                            maxx = x
                        if y < miny:
                            miny = y
                        if y > maxy:
                            maxy = y
                        if x <= 1 or x >= cw - 2 or y <= 1 or y >= ch - 2:
                            touches = True
                        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
                            nx, ny = x + dx, y + dy
                            if 0 <= nx < cw and 0 <= ny < ch and dark[ny][nx] and not visited[ny][nx]:
                                visited[ny][nx] = True
                                q.append((nx, ny))
                    if touches or (maxx - minx + 1) > cw * 0.35 or (maxy - miny + 1) > ch * 0.72:
                        for x, y in comp:
                            pix[x, y] = 255

        for y in range(ch):
            for x in range(cw):
                if pix[x, y] >= thresh:
                    pix[x, y] = 255
                else:
                    pix[x, y] = max(0, int((pix[x, y] / max(thresh, 1)) * 120))

        cleaned = ImageOps.expand(crop, border=20, fill=255)
        tmp_path = path.parent / f"_cell_ocr_{int(x0 * 1000)}_{int(y0 * 1000)}.png"
        cleaned.save(tmp_path)
        try:
            for psm in ("7", "6"):
                res = subprocess.run(
                    [tesseract_bin, str(tmp_path), "stdout", "-l", "eng", "--psm", psm, "-c", "tessedit_char_whitelist=0123456789.,"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                )
                cand = (res.stdout or "").strip()
                m = re.search(r"\b(\d[\d,]*(?:\.\d{1,2})?)\b", cand)
                if m:
                    val = parse_money(m.group(1))
                    if val is not None and val > 0:
                        return m.group(1), val
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    except Exception:
        return None
    return None


def _is_money_token(tok: str) -> bool:
    s = tok.strip("[](){}|")
    return bool(re.match(r"^(?:\$|₹|Rs\.?|INR|€|£)?\d[\d,]*(?:\.\d{1,2})?$", s, re.I))


def _strip_ocr_noise(tok: str) -> str:
    return re.sub(r"^[\|\[\]\\/]+|[\|\[\]\\/]+$", "", tok or "").strip()


class DeterministicInvoiceEngine:
    """Extracts structured invoice fields with page-grounded quotes and math validation."""

    def extract(self, doc: NormalizedDocument) -> Dict[str, Any]:
        if not doc.pages or not doc.full_text.strip():
            return {
                "invoiceNumber": None,
                "invoiceDate": None,
                "dueDate": None,
                "vendorName": None,
                "vendorTaxId": None,
                "poNumber": None,
                "poMatchHint": None,
                "projectRef": None,
                "currency": "USD",
                "subtotal": None,
                "taxAmount": None,
                "taxRatePct": None,
                "taxMode": "UNKNOWN",
                "totalAmount": None,
                "totalConflict": False,
                "totalAlternatives": [],
                "lineItems": [],
                "mathAudit": {"reconciled": False, "notes": ["Document unreadable"]},
                "provenance": {},
                "warnings": ["No readable text available for deterministic extraction."],
            }

        provenance: Dict[str, Dict[str, Any]] = {}
        warnings: List[str] = []

        # Detect currency early so warnings and summaries format properly
        currency = "INR" if re.search(r"₹|\bINR\b|\bRs\.?\b|\bIGST\b|\bCGST\b|\bSGST\b|\bGSTIN\b|\bIRDAI\b", doc.full_text, re.I) else "USD"

        # 1. Invoice / Receipt / Policy Number (exclude PO# lines, Previous Policy, and TBD placeholders)
        inv_no: Optional[str] = None
        inv_patterns = [
            re.compile(r"(?:tax\s+)?invoice\s*(?:no\.?|number|#)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-/]{2,28})", re.I),
            re.compile(r"\binv\s*(?:no\.?|#)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-/]{2,28})", re.I),
            re.compile(r"\b(?:receipt|policy)\s*(?:no\.?|number|#)\b(?:\s*&\s*policy\s+issued\s+on)?\s*[:\-\]\|\[]*\s*([0-9][A-Z0-9\-/]{5,24})\b", re.I),
            re.compile(r"\bept\s*no\.?\s*[:\-]?\s*([0-9][A-Z0-9\-/]{5,24})\b", re.I),
        ]
        for page in doc.pages:
            for line in page.text.splitlines():
                if re.search(r"\bstatement\s+reference\b|\bdraft\b|\bprevious\s+policy\b", line, re.I):
                    if "tbd" in line.lower() or "previous" in line.lower():
                        continue
                for pat in inv_patterns:
                    m = pat.search(line)
                    if m:
                        cand = m.group(1).strip(" .,:;])")
                        if not _is_placeholder(cand) and not cand.upper().startswith("PO-") and not cand.upper().startswith("DATE"):
                            inv_no = cand
                            provenance["invoiceNumber"] = {
                                "pageNumber": page.page_no,
                                "highlightText": m.group(0).strip(),
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }
                            break
                if inv_no:
                    break
            if inv_no:
                break

        # 2. Invoice Date & Due Date
        inv_date: Optional[str] = None
        due_date: Optional[str] = None
        date_pat = re.compile(
            r"(?:invoice\s+date|issue\s+date|policy\s+issued\s+on|issued\s+on|receipt\s+date|billed\s+on|date\s+of\s+issue|\bdated)\s*[:\-]?\s*(.+)$",
            re.I,
        )
        due_pat = re.compile(r"(?:due\s+date|payment\s+due)\s*[:\-]?\s*(.+)$", re.I)
        for page in doc.pages:
            for line in page.text.splitlines():
                if not inv_date:
                    m = date_pat.search(line)
                    if m:
                        parsed_d = parse_date_iso(m.group(1))
                        if parsed_d:
                            inv_date = parsed_d
                            provenance["invoiceDate"] = {
                                "pageNumber": page.page_no,
                                "highlightText": line.strip()[:90],
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }
                if not due_date:
                    m = due_pat.search(line)
                    if m:
                        parsed_d = parse_date_iso(m.group(1))
                        if parsed_d:
                            due_date = parsed_d
                            provenance["dueDate"] = {
                                "pageNumber": page.page_no,
                                "highlightText": line.strip()[:90],
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }

        # 3. Vendor Name & Tax ID (EIN / GSTIN / PAN fallback)
        vendor_name: Optional[str] = None
        vendor_tax_id: Optional[str] = None
        pan_fallback: Optional[Tuple[str, int, str, bool]] = None
        header_vendor_fallback: Optional[Tuple[str, int, bool]] = None
        vendor_label_pat = re.compile(r"^(?:from|vendor|supplier|billed\s+by|remit\s+to)\s*[:\-]\s*(.+)$", re.I)
        entity_suffix_pat = re.compile(
            r"\b(?:inc\.?|llc|ltd\.?|corp\.?|corporation|partners|co\.?|group|services|logistics|solutions|motors|printers)\b",
            re.I,
        )
        ein_pat = re.compile(r"\b(?:EIN|Tax\s*ID|TIN|Federal\s*ID)\s*[:#\-]?\s*(\d{2}-\d{7})\b", re.I)
        gstin_pat = re.compile(r"\bGSTIN(?:/UIN)?\s*[:#\-]?\s*([0-9O]{2}\s*[A-Z]{5}[0-9O]{4}[A-Z][0-9A-Z]{3})\b", re.I)
        bare_gstin_pat = re.compile(r"\b([0-9]{2}\s*[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]{3})\b")
        pan_pat = re.compile(r"\bPAN\s*[:#\-]?\s*([A-Z]{5}\d{4}[A-Z])\b", re.I)
        bank_holder_pat = re.compile(
            r"(?:A/c|Alc|A['’]?c|Account)\s*Holder(?:'s)?\s*Name\s*[:>\-]+\s*([A-Z0-9][A-Za-z0-9\s.&\-]{2,50})",
            re.I,
        )
        for_sig_pat = re.compile(r"\bFor\s+([A-Z][A-Z0-9\s.&]{2,42})(?:\s+Authorised|\s*$)")

        for page in doc.pages:
            lines = [ln.strip() for ln in page.text.splitlines() if ln.strip()]
            in_buyer_block = False
            in_table_block = False
            for idx, line in enumerate(lines):
                if re.search(r"\b(?:buyer|bill\s+to|ship\s+to|consignee|insured\s+name)\b", line, re.I):
                    in_buyer_block = True
                elif re.search(r"\b(?:description\s+of\s+goods|particulars|hsn/sac)\b", line, re.I):
                    in_buyer_block = False
                    in_table_block = True
                elif re.search(r"\b(?:bank\s+details|schedule\s+of\s+premium)\b", line, re.I):
                    in_buyer_block = False

                if not vendor_tax_id and not in_buyer_block and not re.search(r"\b(?:buyer|bill\s+to|ship\s+to|consignee)\b", line, re.I):
                    em = ein_pat.search(line) or gstin_pat.search(line) or (bare_gstin_pat.search(line) if idx < 8 else None)
                    if em:
                        vendor_tax_id = re.sub(r"\s+", "", em.group(1))
                        provenance["vendorTaxId"] = {
                            "pageNumber": page.page_no,
                            "highlightText": em.group(0).strip(),
                            "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                        }
                    elif not pan_fallback and idx < 12:
                        pm = pan_pat.search(line)
                        if pm:
                            pan_fallback = (pm.group(1).upper(), page.page_no, pm.group(0).strip(), page.ocr_used)

                if not vendor_name:
                    vm = vendor_label_pat.match(line) or bank_holder_pat.search(line)
                    if vm and not _is_placeholder(vm.group(1)):
                        cand = vm.group(1).strip()
                        if len(cand) > 3 and "bill to" not in cand.lower():
                            vendor_name = cand
                            provenance["vendorName"] = {
                                "pageNumber": page.page_no,
                                "highlightText": cand,
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }
                    elif (
                        not header_vendor_fallback
                        and idx < 8
                        and not in_buyer_block
                        and not in_table_block
                        and entity_suffix_pat.search(line)
                        and not re.search(r"\b(?:bill\s+to|zamp|acmecorp|email:|ph:|govindpuri)\b", line, re.I)
                    ):
                        cand = re.split(r"\s{3,}|\s*\|\s*|\b(?:tax\s+)?invoice\b|\b(?:freight\s+)?invoice\b|\bproforma\b", line, flags=re.I)[0].strip()
                        # Ignore partial graphic-logo fragments like "int media--~-" or "You think, we print"
                        if len(cand) >= 5 and "~" not in cand and not cand.islower():
                            header_vendor_fallback = (cand, page.page_no, page.ocr_used)

        if not vendor_name and header_vendor_fallback:
            cand, pno, ocr_used = header_vendor_fallback
            vendor_name = cand
            provenance["vendorName"] = {
                "pageNumber": pno,
                "highlightText": cand,
                "source": "OCR" if ocr_used else "DETERMINISTIC",
            }
        if not vendor_tax_id and pan_fallback:
            vendor_tax_id, pno, hl, ocr_used = pan_fallback
            provenance["vendorTaxId"] = {
                "pageNumber": pno,
                "highlightText": hl,
                "source": "OCR" if ocr_used else "DETERMINISTIC",
            }
        if not vendor_name:
            for page in doc.pages:
                for line in page.text.splitlines():
                    fm = for_sig_pat.search(line.strip())
                    if fm and len(fm.group(1).strip()) >= 4 and not _is_placeholder(fm.group(1)):
                        cand = fm.group(1).strip()
                        vendor_name = cand
                        provenance["vendorName"] = {
                            "pageNumber": page.page_no,
                            "highlightText": cand,
                            "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                        }
                        break
                if vendor_name:
                    break

        # 4. Explicit PO Number vs Implied Project/Engagement Reference
        po_number: Optional[str] = None
        project_ref: Optional[str] = None
        po_explicit_pat = re.compile(
            r"(?:p\.?\s*o\.?\s*(?:no\.?|number|#)?|purchase\s+order\s*(?:no\.?|number|#)?)\s*[:\-]?\s*(PO[-\s]?\d{4}[-\s]?\d{3,6}|PO[-\s]?\d{4,8})\b",
            re.I,
        )
        po_bare_pat = re.compile(r"\b(PO-\d{4}-\d{3,6})\b", re.I)
        proj_pat = re.compile(
            r"(?:project\s*(?:ref|code|id)?|engagement\s*(?:ref|code)?|ref(?:erence)?)\s*[:\-]\s*([A-Z0-9][A-Z0-9\-/]{3,32})",
            re.I,
        )
        proj_bare_pat = re.compile(r"\b(PRJ-[A-Z0-9\-]{2,20}|WO-\d{4}-\d{2,6})\b", re.I)

        for page in doc.pages:
            for line in page.text.splitlines():
                if not po_number:
                    pm = po_explicit_pat.search(line) or po_bare_pat.search(line)
                    if pm:
                        po_norm = re.sub(r"\s+", "-", pm.group(1).upper())
                        if not _is_placeholder(po_norm):
                            po_number = po_norm
                            provenance["poNumber"] = {
                                "pageNumber": page.page_no,
                                "highlightText": pm.group(0).strip(),
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }
                if not project_ref:
                    rm = proj_pat.search(line) or proj_bare_pat.search(line)
                    if rm and not _is_placeholder(rm.group(1)):
                        project_ref = rm.group(1).strip(" .,:;")
                        provenance["projectRef"] = {
                            "pageNumber": page.page_no,
                            "highlightText": rm.group(0).strip(),
                            "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                        }

        # 5. Tax Mode & Financial Totals (multi-currency, split GST, & conflicting totals)
        subtotal: Optional[float] = None
        tax_amount: Optional[float] = None
        tax_rate_pct: Optional[float] = None
        tax_mode = "UNKNOWN"
        total_amount: Optional[float] = None
        total_conflict = False
        total_alternatives: List[Dict[str, Any]] = []

        # Detect embedded / inclusive tax phrases
        for page in doc.pages:
            for line in page.text.splitlines():
                inc_m = re.search(
                    r"(?:inclusive\s+of|includes?|tax\s+embedded|incl\.?\s+of)\s+(?:all\s+taxes|(\d+(?:\.\d+)?)\s*%\s*(?:applicable\s+)?(?:tax|gst|vat)|(?:tax|gst|vat)\s*@?\s*(\d+(?:\.\d+)?)\s*%)",
                    line,
                    re.I,
                )
                if inc_m:
                    tax_mode = "EMBEDDED"
                    rate_str = inc_m.group(1) or inc_m.group(2)
                    if rate_str:
                        tax_rate_pct = float(rate_str)
                    provenance["taxMode"] = {
                        "pageNumber": page.page_no,
                        "highlightText": line.strip()[:100],
                        "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                    }

        sub_pat = re.compile(
            rf"(?:\btotal\s+premium\s*\(\s*A\s*\+\s*B\s*\)|\btaxable\s+(?:value|amount)\b|\bnet\s+premium\b|\bsub[\s\-]*total\b(?![\s\-]*(?:basic|addition|deductible|\(basic|\(deductible)))"
            rf"[^0-9\n]{{0,24}}{_CURR_OPT}(\d[\d,]*(?:\.\d{{1,2}})?)\s*(?!%)",
            re.I,
        )
        tax_pat = re.compile(
            rf"\b(?:sales\s+tax|igst|cgst|sgst|ugst|tax|gst|vat)\b(?:\s*\(\s*(\d+(?:\.\d+)?)\s*%\s*\)|\s*@\s*(\d+(?:\.\d+)?)\s*%)?"
            rf"(?!\s*(?:id|rate|invoice|exempt|included|embedded))"
            rf"[^0-9\n]{{0,22}}{_CURR_OPT}(\d[\d,]*(?:\.\d{{1,2}})?)\s*(?!%)(?:\s|$)",
            re.I,
        )
        tot_pat = re.compile(
            rf"\b(?:grand\s+total|gross\s+premium\s+paid|total\s+payable|net\s+payable|total\s+due|amount\s+due|balance\s+due|invoice\s+total|receipt\s+total|total)\b"
            rf"(?!\s+(?:idv|addons?|basic|deductible|weight|hours|qty|quantity|premium\s*\())"
            rf"[^0-9\n]{{0,30}}{_CURR_OPT}(\d[\d,]*(?:\.\d{{1,2}})?)\s*(?!%)",
            re.I,
        )
        conflict_tot_pat = re.compile(
            rf"{_CURR_REQ}\s*(\d[\d,]*(?:\.\d{{1,2}})?)\s+(?:or|vs\.?|/)\s+{_CURR_REQ}\s*(\d[\d,]*(?:\.\d{{1,2}})?)",
            re.I,
        )
        gst_split_pat = re.compile(
            rf"\b(?:SGST|CGST|IGST|UGST)(?:\s+OUTPUT|\s+INPUT)?\b(?:\s*\(\s*(\d+(?:\.\d+)?)\s*%\s*\))?[^0-9\n]{{0,20}}{_CURR_OPT}(\d[\d,]*(?:\.\d{{1,2}})?)\b",
            re.I,
        )
        gst_split_parts: List[float] = []
        gst_split_quote = ""
        gst_split_page: Optional[int] = None

        for page in doc.pages:
            for line in page.text.splitlines():
                if subtotal is None:
                    sm = sub_pat.search(line)
                    if sm:
                        val = parse_money(sm.group(1))
                        if val is not None:
                            subtotal = val
                            provenance["subtotal"] = {
                                "pageNumber": page.page_no,
                                "highlightText": sm.group(0).strip(),
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }

                # Check split CGST/SGST rows before generic single tax_pat so both halves accumulate
                if tax_amount is None and not re.search(r"inclusive\s+of|includes|tax[\s\-]*exempt", line, re.I):
                    split_hits = list(gst_split_pat.finditer(line))
                    if split_hits and re.search(r"\b(?:SGST|CGST)\b", line, re.I):
                        for gm_gst in split_hits:
                            val = parse_money(gm_gst.group(2))
                            if val is not None and val > 0:
                                gst_split_parts.append(val)
                                gst_split_quote = gm_gst.group(0).strip()
                                gst_split_page = page.page_no
                                if gm_gst.group(1):
                                    tax_rate_pct = (tax_rate_pct or 0.0) + float(gm_gst.group(1))
                    else:
                        tm = tax_pat.search(line)
                        if tm and not re.search(r"\bGSTIN\b|\bTax\s*ID\b|\bTax\s+Invoice\b|\bTaxable\b", line, re.I):
                            val = parse_money(tm.group(3))
                            if val is not None:
                                tax_amount = val
                                rate_s = tm.group(1) or tm.group(2)
                                if rate_s:
                                    tax_rate_pct = float(rate_s)
                                if tax_mode == "UNKNOWN":
                                    tax_mode = "SEPARATED" if val > 0 else "ZERO_OR_EXEMPT"
                                provenance["taxAmount"] = {
                                    "pageNumber": page.page_no,
                                    "highlightText": tm.group(0).strip(),
                                    "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                                }

                cm = conflict_tot_pat.search(line)
                if cm and re.search(r"amount\s+due|total|remit|payable", line, re.I):
                    a1 = parse_money(cm.group(1))
                    a2 = parse_money(cm.group(2))
                    if a1 is not None and a2 is not None and abs(a1 - a2) > 0.01:
                        total_conflict = True
                        total_alternatives = [
                            {"amount": a1, "context": line.strip(), "pageNumber": page.page_no},
                            {"amount": a2, "context": line.strip(), "pageNumber": page.page_no},
                        ]
                        provenance["totalAmount"] = {
                            "pageNumber": page.page_no,
                            "highlightText": line.strip()[:100],
                            "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                        }
                        warnings.append(
                            f"Conflicting payable totals stated on page {page.page_no}: "
                            f"{format_usd(a1, currency)} vs {format_usd(a2, currency)}."
                        )

                if not total_conflict:
                    if re.search(r"\bline\s+total\b|\bunit\s+price\b|\bsub[\s\-]*total\b|\btotal\s+premium\s*\(\s*A\s*\+\s*B\s*\)", line, re.I):
                        continue
                    gm = tot_pat.search(line)
                    if gm:
                        val = parse_money(gm.group(1))
                        if val is not None:
                            total_amount = val
                            provenance["totalAmount"] = {
                                "pageNumber": page.page_no,
                                "highlightText": gm.group(0).strip(),
                                "source": "OCR" if page.ocr_used else "DETERMINISTIC",
                            }

        # 5b. Amount-in-Words Deterministic Reader (e.g. Tally "INR Five Hundred Thirty One Only")
        words_total = parse_amount_words_doc(doc)
        if words_total and total_amount is None and not total_conflict:
            w_val, w_page, w_quote = words_total
            total_amount = w_val
            provenance["totalAmount"] = {
                "pageNumber": w_page,
                "highlightText": w_quote,
                "source": "OCR" if doc.is_scanned else "DETERMINISTIC",
            }

        # 5c. Border-Free Targeted Cell Re-OCR (when an explicit total label has no parsed number on its right)
        if total_amount is None and not total_conflict:
            self._recover_missing_summary_cells(doc, provenance)
            if "totalAmount" in provenance:
                recovered_val = parse_money(provenance["totalAmount"].get("_recoveredValue"))
                if recovered_val is not None:
                    total_amount = recovered_val
                provenance["totalAmount"].pop("_recoveredValue", None)

        # 6. Line Items Parser: 2D Spatial WordBox Table first, then regex text lines
        line_items: List[ExtractedLineItem] = []
        spatial_tax_rate, spatial_total = self._extract_spatial_tables(doc, tax_mode, line_items, words_total)
        if spatial_tax_rate is not None and tax_rate_pct is None:
            tax_rate_pct = spatial_tax_rate
        if spatial_total and not total_conflict:
            s_val, s_page, s_quote = spatial_total
            if total_amount is None:
                total_amount = s_val
                provenance["totalAmount"] = {
                    "pageNumber": s_page,
                    "highlightText": s_quote,
                    "source": "OCR" if doc.is_scanned else "DETERMINISTIC",
                }
            elif abs(total_amount - s_val) <= 0.02 and words_total and provenance.get("totalAmount", {}).get("highlightText") == words_total[2]:
                # Upgrade words-only highlight to exact table-total numeric token when they match
                provenance["totalAmount"] = {
                    "pageNumber": s_page,
                    "highlightText": s_quote,
                    "source": "OCR" if doc.is_scanned else "DETERMINISTIC",
                }

        # Fallback text regex parser (preserves bundled & non-WordBox synthetic lines)
        if not line_items:
            line_items.extend(self._extract_text_line_items(doc, tax_mode))

        # Finalize split GST tax total if collected
        if tax_amount is None and gst_split_parts:
            tax_amount = round(sum(gst_split_parts), 2)
            if tax_mode == "UNKNOWN":
                tax_mode = "SEPARATED"
            if gst_split_page and gst_split_quote:
                provenance["taxAmount"] = {
                    "pageNumber": gst_split_page,
                    "highlightText": gst_split_quote,
                    "source": "OCR" if doc.is_scanned else "DETERMINISTIC",
                }

        # Derive net subtotal from verified item lines when invoice omits explicit "Subtotal" header (e.g. Tally GST)
        lines_sum = round(sum(li.amount for li in line_items if li.amount is not None), 2) if line_items else None
        if subtotal is None and not total_conflict and tax_mode != "EMBEDDED" and lines_sum and lines_sum > 0:
            if total_amount is None or abs((lines_sum + (tax_amount or 0.0)) - total_amount) <= 0.05:
                subtotal = lines_sum
                first_li = line_items[0]
                provenance["subtotal"] = {
                    "pageNumber": first_li.page_number or 1,
                    "highlightText": f"{first_li.amount:.2f}" if first_li.amount is not None else first_li.highlight_text,
                    "source": first_li.source,
                }

        # Infer GST/Tax Rate (%) deterministically when subtotal & taxAmount reconcile cleanly to a standard slab or exact %.
        if tax_rate_pct is None and subtotal and subtotal > 0 and tax_amount and tax_amount > 0 and tax_mode == "SEPARATED":
            pct = round((tax_amount / subtotal) * 100.0, 2)
            if 0 < pct <= 35:
                tax_rate_pct = pct

        # Insurance/utility schedule single-bundle line fallback when explicit Total Premium (A+B) exists with no item table
        if not line_items and subtotal is not None and "subtotal" in provenance and re.search(r"total\s+premium\s*\(\s*A\s*\+\s*B\s*\)", doc.full_text, re.I):
            sub_meta = provenance["subtotal"]
            policy_title = "Bundled Policy Premium (A+B)"
            for ln in doc.pages[0].text.splitlines():
                if re.search(r"BUNDLED|POLICY", ln, re.I) and not re.search(r"Policy\s+No|Previous", ln, re.I):
                    policy_title = re.sub(r"\s+", " ", ln).strip(" :-|")[:75]
                    break
            line_items.append(ExtractedLineItem(
                line_no=1,
                description=policy_title,
                qty=1.0,
                unit_price=subtotal,
                amount=subtotal,
                tax_included=False,
                page_number=sub_meta.get("pageNumber", 1),
                highlight_text=sub_meta.get("highlightText", ""),
                source=sub_meta.get("source", "DETERMINISTIC"),
            ))

        # Back out pre-tax subtotal & tax if tax is embedded in total
        if tax_mode == "EMBEDDED" and total_amount is not None and tax_rate_pct and tax_rate_pct > 0:
            implied_sub = round(total_amount / (1.0 + tax_rate_pct / 100.0), 2)
            implied_tax = round(total_amount - implied_sub, 2)
            if subtotal is None:
                subtotal = implied_sub
            if tax_amount is None:
                tax_amount = implied_tax

        if total_conflict:
            total_amount = None

        math_audit = self._audit_math(line_items, subtotal, tax_amount, total_amount, tax_mode, total_conflict, currency=currency)

        # Ensure every provenance quote actually resolves in the document (grounded discipline)
        verified_prov: Dict[str, Dict[str, Any]] = {}
        for field_name, meta in provenance.items():
            ev = resolve_evidence(meta.get("highlightText"), doc, hint_page=meta.get("pageNumber"))
            if ev:
                verified_prov[field_name] = {**meta, **ev}

        return {
            "invoiceNumber": inv_no,
            "invoiceDate": inv_date,
            "dueDate": due_date,
            "vendorName": vendor_name,
            "vendorTaxId": vendor_tax_id,
            "poNumber": po_number,
            "projectRef": project_ref,
            "currency": currency,
            "subtotal": subtotal,
            "taxAmount": tax_amount,
            "taxRatePct": tax_rate_pct,
            "taxMode": tax_mode,
            "totalAmount": total_amount,
            "totalConflict": total_conflict,
            "totalAlternatives": total_alternatives,
            "lineItems": [li.to_dict() for li in line_items],
            "mathAudit": math_audit,
            "provenance": verified_prov,
            "warnings": warnings,
        }

    def _recover_missing_summary_cells(
        self,
        doc: NormalizedDocument,
        provenance: Dict[str, Dict[str, Any]],
    ) -> None:
        """If an OCR page prints a payable total label with a blank/garbled cell to its right, run border-free cell OCR."""
        target_label_re = re.compile(r"\b(?:gross\s+premium\s+paid|grand\s+total|total\s+payable|net\s+payable|invoice\s+total|amount\s+due|total\s+due)\b", re.I)
        for page in doc.pages:
            if not page.ocr_used or not page.image_path or not page.words:
                continue
            rows = _cluster_words_into_rows(page.words)
            # Locate right-column numeric anchor x-range from existing large summary values on right half
            right_num_words = [
                wb for wb in page.words
                if wb.x >= 0.68 and _is_money_token(wb.text) and (parse_money(wb.text) or 0) >= 10
            ]
            col_x0 = max(0.68, min((wb.x for wb in right_num_words), default=0.80) - 0.05)
            col_x1 = min(0.97, max((wb.x + wb.w for wb in right_num_words), default=0.92) + 0.03)

            for row in rows:
                row_text = " ".join(wb.text for wb in row)
                m = target_label_re.search(row_text)
                if not m:
                    continue
                label_words = [wb for wb in row if wb.text.lower() in m.group(0).lower().split() or wb.x < col_x0]
                if not label_words:
                    continue
                # Skip if row already has a clean numeric value on the right side
                has_right_val = any(wb.x >= col_x0 - 0.04 and _is_money_token(wb.text) for wb in row)
                if has_right_val:
                    continue

                lx = max((wb.x + wb.w for wb in row if wb.x < col_x0), default=0.55)
                ry0 = min(wb.y for wb in label_words)
                ry1 = max(wb.y + wb.h for wb in label_words)
                crop_box = (
                    max(lx + 0.02, col_x0),
                    max(0.0, ry0 - 0.008),
                    col_x1,
                    min(1.0, ry1 + 0.012),
                )
                recovered = _clean_ocr_numeric_cell(page.image_path, crop_box)
                if recovered:
                    raw_tok, num_val = recovered
                    # Inject WordBox so UI highlights the exact cell coordinates cleanly
                    page.words.append(WordBox(
                        text=raw_tok,
                        x=round(crop_box[0], 4),
                        y=round(crop_box[1] + 0.005, 4),
                        w=round(max(0.025, crop_box[2] - crop_box[0] - 0.01), 4),
                        h=round(max(0.008, ry1 - ry0), 4),
                        confidence=0.85,
                    ))
                    page.text = f"{page.text.rstrip()}\n{m.group(0)}: {raw_tok}"
                    doc.full_text = "\n\n".join(f"--- PAGE {p.page_no} ---\n{p.text}" for p in doc.pages)
                    provenance["totalAmount"] = {
                        "pageNumber": page.page_no,
                        "highlightText": raw_tok,
                        "source": "OCR",
                        "_recoveredValue": num_val,
                    }
                    return

    def _extract_spatial_tables(
        self,
        doc: NormalizedDocument,
        tax_mode: str,
        line_items: List[ExtractedLineItem],
        words_total: Optional[Tuple[float, int, str]],
    ) -> Tuple[Optional[float], Optional[Tuple[float, int, str]]]:
        """Reconstruct 2D visual tables from WordBox coordinates (Tally/GST, ERP, & multi-column PDFs)."""
        detected_gst_rate: Optional[float] = None
        detected_total: Optional[Tuple[float, int, str]] = None
        stop_row_re = re.compile(
            r"\b(?:sgst|cgst|igst|ugst|sub[\s\-]*total|total\s+due|grand\s+total|amount\s+due|balance\s+due|invoice\s+total|sales\s+tax|tax\s+treatment|gross\s+premium|total\s+premium|bill\s+details|amount\s+chargeable|company'?s\s+bank|declaration|payment\s+terms|remit\s+to)\b|^note\s*:",
            re.I,
        )
        words_val = words_total[0] if words_total else None

        for page in doc.pages:
            if not page.words:
                continue
            rows = _cluster_words_into_rows(page.words)
            header_idx: Optional[int] = None
            cols: Dict[str, float] = {}

            for r_i, row in enumerate(rows):
                joined = " ".join(_strip_ocr_noise(w.text) for w in row).lower()
                has_desc = bool(re.search(r"desc|dasciption|particulars|goods|item|service", joined))
                has_amt = bool(re.search(r"amount|line\s+total|total", joined))
                has_rate = bool(re.search(r"rate|unit\s+price|price", joined))
                if has_desc and (has_amt or has_rate):
                    header_idx = r_i
                    for w in row:
                        wt = _strip_ocr_noise(w.text).lower()
                        if re.search(r"amount|total", wt) and "amt" not in cols:
                            cols["amt"] = w.x
                        elif re.search(r"rate|price", wt) and not re.search(r"gst", joined[:max(0, joined.find(wt))][-8:]) and "rate" not in cols:
                            cols["rate"] = w.x
                        elif re.search(r"qty|quant", wt) and "qty" not in cols:
                            cols["qty"] = w.x
                        elif re.search(r"gst", wt) and "gst" not in cols:
                            cols["gst"] = w.x
                        elif re.search(r"hsn|sac", wt) and "hsn" not in cols:
                            cols["hsn"] = w.x
                    break

            if header_idx is None or "amt" not in cols:
                continue

            amt_x = cols["amt"]
            rate_x = cols.get("rate")
            qty_x = cols.get("qty")
            gst_x = cols.get("gst")
            hsn_x = cols.get("hsn")
            desc_end_x = min([x for x in (hsn_x, gst_x, qty_x, rate_x, amt_x) if x is not None])

            in_items = True
            current_item: Optional[ExtractedLineItem] = None

            for r_i in range(header_idx + 1, len(rows)):
                row = rows[r_i]
                row_text = " ".join(w.text for w in row)
                # Ignore stray second header line like "No. Rate"
                if r_i == header_idx + 1 and re.search(r"^(?:no\.?|ne|rate|\|)+$", re.sub(r"\s+", " ", row_text).strip(), re.I):
                    continue

                if stop_row_re.search(row_text):
                    in_items = False

                # Check column-aligned Total row near bottom of table (even when "Total" was OCR-garbled!)
                if not in_items:
                    amt_tokens = [w for w in row if abs(w.x - amt_x) <= 0.06 and _is_money_token(w.text)]
                    if amt_tokens:
                        tok_w = amt_tokens[-1]
                        val = parse_money(tok_w.text)
                        next_text = " ".join(w.text for w in rows[r_i + 1]) if r_i + 1 < len(rows) else ""
                        is_total_cue = (
                            bool(re.search(r"\btotal\b", row_text, re.I))
                            or (words_val is not None and val is not None and abs(val - words_val) <= 0.02)
                            or bool(re.search(r"amount\s+chargeable|reference\s*:", next_text, re.I))
                        )
                        if val is not None and val > 0 and is_total_cue and not re.search(r"SGST|CGST|IGST|Ags|Ref\s+\d+", row_text, re.I):
                            detected_total = (val, page.page_no, _strip_ocr_noise(tok_w.text))
                    continue

                # Parse data row inside items region
                amt_cands = [w for w in row if w.x >= amt_x - 0.04 and _is_money_token(w.text)]
                rate_cands = [w for w in row if rate_x is not None and abs(w.x - rate_x) <= 0.04 and _is_money_token(w.text)]
                # Exclude GST% tokens (tokens in gst_x column or immediately followed by '%') from qty candidates
                qty_cands = []
                if qty_x is not None:
                    for idx_w, w in enumerate(row):
                        tok_c = _strip_ocr_noise(w.text)
                        if not re.match(r"^\d+(?:\.\d+)?$", tok_c):
                            continue
                        if abs(w.x - qty_x) > 0.045:
                            continue
                        next_tok = _strip_ocr_noise(row[idx_w + 1].text) if idx_w + 1 < len(row) else ""
                        closer_to_gst = gst_x is not None and abs(w.x - gst_x) < abs(w.x - qty_x)
                        if next_tok == "%" or closer_to_gst:
                            continue
                        qty_cands.append(w)

                if amt_cands:
                    # Extract GST % if column exists
                    if gst_x is not None and detected_gst_rate is None:
                        gst_toks = [w for w in row if abs(w.x - gst_x) <= 0.04 and re.match(r"^\d{1,2}(?:\.\d+)?$", _strip_ocr_noise(w.text))]
                        if gst_toks and "%" in row_text:
                            g_pct = parse_money(gst_toks[0].text)
                            if g_pct and 0 < g_pct <= 40:
                                detected_gst_rate = g_pct

                    # Skip standalone tax/total rows inside table
                    if re.search(r"\b(?:SGST|CGST|IGST|Sub[\s\-]*Total|Grand\s+Total|Total\s+Due|Amount\s+Due|Balance\s+Due|Sales\s+Tax)\b", row_text, re.I):
                        in_items = False
                        continue

                    amt_val = parse_money(amt_cands[-1].text)
                    rate_val = parse_money(rate_cands[0].text) if rate_cands else amt_val
                    qty_val = float(_strip_ocr_noise(qty_cands[0].text)) if qty_cands else 1.0

                    # Guarded vertical-border OCR digit repair on Qty (e.g. "| 1" read as narrow "41" while 1 * Rate == Amount)
                    if qty_cands and rate_val and rate_val > 0 and amt_val is not None and abs(qty_val * rate_val - amt_val) > 0.05:
                        q_exact = amt_val / rate_val
                        q_round = round(q_exact)
                        raw_q_tok = _strip_ocr_noise(qty_cands[0].text)
                        if (
                            1 <= q_round <= 999
                            and abs(q_exact - q_round) <= 0.01
                            and raw_q_tok.endswith(str(q_round))
                            and len(raw_q_tok) == len(str(q_round)) + 1
                            and qty_cands[0].w < 0.013 * len(raw_q_tok)
                        ):
                            qty_val = float(q_round)

                    first_num_x = min(w.x for w in (qty_cands + rate_cands + amt_cands))
                    desc_words = []
                    for w in row:
                        if w.x < 0.035 or w.x >= first_num_x - 0.004:
                            continue
                        cleaned_tok = _strip_ocr_noise(w.text)
                        in_meta_col = (
                            (hsn_x is not None and abs(w.x - hsn_x) <= 0.03)
                            or (gst_x is not None and abs(w.x - gst_x) <= 0.035)
                        )
                        if in_meta_col and re.match(r"^(?:\d[\d.%]*|%)$", cleaned_tok):
                            continue
                        desc_words.append(w)

                    raw_desc = " ".join(_strip_ocr_noise(w.text) for w in desc_words).strip()
                    raw_desc = re.sub(r"^\d+\s*[\\/|.)]*\s*", "", raw_desc).strip(" -|")

                    if raw_desc and amt_val is not None:
                        hl = " ".join(w.text for w in row if w.x >= 0.04)[:110]
                        item = ExtractedLineItem(
                            line_no=len(line_items) + 1,
                            description=re.sub(r"\s+", " ", raw_desc),
                            qty=qty_val,
                            unit_price=rate_val,
                            amount=amt_val,
                            tax_included=(tax_mode == "EMBEDDED" or "inclusive" in row_text.lower()),
                            page_number=page.page_no,
                            highlight_text=hl,
                            source="OCR" if page.ocr_used else "DETERMINISTIC",
                        )
                        line_items.append(item)
                        current_item = item
                elif current_item is not None and not any(_is_money_token(w.text) for w in row if w.x >= (rate_x or amt_x) - 0.05):
                    # Wrapped continuation description directly inside description column
                    cont_words = [w for w in row if w.x < desc_end_x and len(_strip_ocr_noise(w.text)) > 0]
                    cont = re.sub(r"\s+", " ", " ".join(_strip_ocr_noise(w.text) for w in cont_words)).strip(" -|")
                    if len(cont) >= 3 and re.search(r"[A-Za-z]{2,}", cont):
                        current_item.description = f"{current_item.description} {cont}".strip()

        return detected_gst_rate, detected_total

    @staticmethod
    def _extract_text_line_items(doc: NormalizedDocument, tax_mode: str) -> List[ExtractedLineItem]:
        """Fallback regex text-line parser (supports bundled rows and multi-currency lines)."""
        items: List[ExtractedLineItem] = []
        row_full_pat = re.compile(
            rf"^(?:\d+[.)]\s+)?(.{{4,85}}?)\s+(\d+(?:\.\d+)?)\s+(?:x\s+)?{_CURR_OPT}(\d[\d,]*(?:\.\d{{1,2}})?)\s+{_CURR_OPT}(\d[\d,]*(?:\.\d{{1,2}})?)\s*$",
            re.I,
        )
        row_lump_pat = re.compile(
            rf"^(?:\d+[.)]\s+)?([A-Za-z][A-Za-z0-9\s,&/\-()]{{5,95}}?)\s+{_CURR_REQ}\s*(\d[\d,]*(?:\.\d{{1,2}})?)(?:\s*\(.*\))?\s*$",
            re.I,
        )
        summary_skip_pat = re.compile(
            r"\b(?:sub[\s\-]*total|sales\s+tax|igst|cgst|sgst|ugst|total\s+due|grand\s+total|amount\s+due|balance\s+due|invoice\s+total|gross\s+premium|total\s+premium|prior\s+paid|remaining|tax\s*\()\b",
            re.I,
        )

        for page in doc.pages:
            for line in page.text.splitlines():
                clean_line = line.strip()
                if not clean_line or summary_skip_pat.search(clean_line):
                    continue
                m_full = row_full_pat.match(clean_line)
                if m_full:
                    desc = re.sub(r"\s+", " ", m_full.group(1)).strip(" -|")
                    qty = float(m_full.group(2))
                    unit_p = parse_money(m_full.group(3))
                    amt = parse_money(m_full.group(4))
                    if desc and amt is not None:
                        items.append(ExtractedLineItem(
                            line_no=len(items) + 1,
                            description=desc,
                            qty=qty,
                            unit_price=unit_p,
                            amount=amt,
                            tax_included=(tax_mode == "EMBEDDED"),
                            page_number=page.page_no,
                            highlight_text=clean_line[:110],
                            source="OCR" if page.ocr_used else "DETERMINISTIC",
                        ))
                        continue
                m_lump = row_lump_pat.match(clean_line)
                if m_lump:
                    desc = re.sub(r"\s+", " ", m_lump.group(1)).strip(" -|")
                    amt = parse_money(m_lump.group(2))
                    if desc and amt is not None and len(desc) >= 6 and not re.search(r"^(?:tax|vat|gst)\b", desc, re.I):
                        items.append(ExtractedLineItem(
                            line_no=len(items) + 1,
                            description=desc,
                            qty=1.0,
                            unit_price=amt,
                            amount=amt,
                            tax_included=(tax_mode == "EMBEDDED" or "inclusive" in clean_line.lower()),
                            page_number=page.page_no,
                            highlight_text=clean_line[:110],
                            source="OCR" if page.ocr_used else "DETERMINISTIC",
                        ))
        return items

    @staticmethod
    def _audit_math(
        line_items: List[ExtractedLineItem],
        subtotal: Optional[float],
        tax_amount: Optional[float],
        total_amount: Optional[float],
        tax_mode: str,
        total_conflict: bool,
        currency: str = "USD",
    ) -> Dict[str, Any]:
        notes: List[str] = []
        lines_sum = round(sum(li.amount for li in line_items if li.amount is not None), 2) if line_items else None
        reconciled = True

        if total_conflict:
            return {
                "linesSum": lines_sum,
                "expectedTotal": None,
                "delta": None,
                "reconciled": False,
                "notes": ["Conflicting payable totals printed on invoice; arithmetic reconciliation blocked."],
            }

        if lines_sum is not None and subtotal is not None and tax_mode != "EMBEDDED":
            diff_lines = round(lines_sum - subtotal, 2)
            if abs(diff_lines) > 0.05:
                reconciled = False
                notes.append(f"Line items sum ({format_usd(lines_sum, currency)}) differs from stated subtotal ({format_usd(subtotal, currency)}) by {format_usd(diff_lines, currency)}.")
            else:
                notes.append(f"Line items sum reconciles cleanly to subtotal ({format_usd(subtotal, currency)}).")

        expected_total = None
        if subtotal is not None and total_amount is not None:
            expected_total = round(subtotal + (tax_amount or 0.0), 2)
            diff_tot = round(total_amount - expected_total, 2)
            if abs(diff_tot) > 0.05:
                reconciled = False
                notes.append(f"Subtotal + Tax ({format_usd(expected_total, currency)}) differs from Total ({format_usd(total_amount, currency)}) by {format_usd(diff_tot, currency)}.")
            else:
                notes.append(f"Subtotal + Tax reconciles cleanly to Total ({format_usd(total_amount, currency)}).")
        elif total_amount is None:
            reconciled = False
            notes.append("No unambiguous total amount found to reconcile.")

        return {
            "linesSum": lines_sum,
            "expectedTotal": expected_total,
            "delta": round(total_amount - expected_total, 2) if (total_amount is not None and expected_total is not None) else None,
            "reconciled": reconciled,
            "notes": notes,
        }
