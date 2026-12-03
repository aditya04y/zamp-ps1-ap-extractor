"""Source-grounding & PDF/OCR coordinate highlight mapper.

Adapted from `services/eligibility/evidence.py` and `eligibility-highlight.ts`:
never accepts an unverified quote or invents a page number, and maps verified
quotes onto normalized [0..1] bounding-box rectangles over PDF/OCR pages.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from app.models import NormalizedDocument, WordBox

_NON_ALNUM_RE = re.compile(r"[^\w]+", re.UNICODE)


def normalize_quote(value: Any) -> str:
    """Space-joined NFKC lowercase alphanumeric tokens for page-text containment checks."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(re.findall(r"\w+", text, re.UNICODE))


def compact_stream(value: Any) -> str:
    """Contiguous NFKC lowercase alphanumeric stream (bridges hyphen/space splits)."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(ch for ch in text if ch.isalnum())


def resolve_evidence(
    query: Any,
    doc: Optional[NormalizedDocument],
    hint_page: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Confirm a quote actually exists on a physical page of the document."""
    if not doc or not doc.pages:
        return None
    raw_query = str(query or "").strip()
    quote = normalize_quote(raw_query)
    compact_q = compact_stream(raw_query)
    if len(compact_q) < 3:
        return None

    pages = list(doc.pages)
    if hint_page is not None:
        pages.sort(key=lambda p: (0 if p.page_no == hint_page else 1, p.page_no))

    for page in pages:
        page_norm = normalize_quote(page.text)
        if quote and quote in page_norm:
            return {"pageNumber": page.page_no, "highlightText": raw_query}
        page_stream = compact_stream(page.text)
        if len(compact_q) >= 4 and compact_q in page_stream:
            return {"pageNumber": page.page_no, "highlightText": raw_query}
    return None


def _build_word_stream(words: List[WordBox]) -> Tuple[str, List[int]]:
    stream_chars: List[str] = []
    owners: List[int] = []
    for idx, wb in enumerate(words):
        norm = compact_stream(wb.text)
        for ch in norm:
            stream_chars.append(ch)
            owners.append(idx)
    return "".join(stream_chars), owners


def _extend(stream: str, start: int, target: str) -> int:
    length = 0
    while start + length < len(stream) and length < len(target) and stream[start + length] == target[length]:
        length += 1
    return length


def locate_quote_rects(
    query: str,
    words: List[WordBox],
    min_chars: int = 4,
) -> List[Dict[str, float]]:
    """Map a quote onto merged line-level highlight rectangles [x, y, w, h] in [0..1]."""
    if not query or not words:
        return []
    whole = compact_stream(query)
    if len(whole) < min_chars:
        return []

    stream, owners = _build_word_stream(words)
    if not stream:
        return []

    best_range: Optional[Tuple[int, int]] = None

    def consider(start: int, length: int) -> None:
        nonlocal best_range
        if length >= max(min_chars, 3):
            if best_range is None or length > (best_range[1] - best_range[0]):
                best_range = (start, start + length)

    exact = stream.find(whole)
    if exact >= 0:
        consider(exact, len(whole))
    else:
        # Seed-and-extend from normalized words (mirrors eligibility-highlight.ts locateQuote)
        raw_words = [compact_stream(tok) for tok in re.split(r"[^\w]+", unicodedata.normalize("NFKC", query)) if compact_stream(tok)]
        eff_min = max(min_chars, min(14, int(len(whole) * 0.55)))
        for skip in (0, 1, 2, 3):
            if skip >= len(raw_words):
                break
            seed = ""
            count = 0
            while skip + count < len(raw_words) and len(seed) < max(eff_min, 10):
                seed += raw_words[skip + count]
                count += 1
            if len(seed) < max(4, min(eff_min, len(whole))):
                continue
            rest = "".join(raw_words[skip:])
            required = eff_min if skip == 0 else max(eff_min, min(32, int(len(whole) * 0.5)))
            at = stream.find(seed)
            guard = 0
            while at >= 0 and guard < 25:
                matched_len = _extend(stream, at, rest)
                if matched_len >= required:
                    consider(at, matched_len)
                at = stream.find(seed, at + 1)
                guard += 1

    if not best_range:
        return []

    matched_word_indices = sorted({owners[pos] for pos in range(best_range[0], min(best_range[1], len(owners)))})
    selected = [words[i] for i in matched_word_indices]
    if not selected:
        return []

    # Group words sharing a baseline line, then merge contiguous segments on each line
    selected.sort(key=lambda w: (round(w.y + w.h * 0.5, 3), w.x))
    lines: List[List[WordBox]] = []
    for wb in selected:
        cy = wb.y + wb.h * 0.5
        if lines:
            ref = lines[-1][0]
            ref_cy = ref.y + ref.h * 0.5
            tol = max(wb.h, ref.h) * 0.7
            if abs(cy - ref_cy) <= max(tol, 0.012):
                lines[-1].append(wb)
                continue
        lines.append([wb])

    rects: List[Dict[str, float]] = []
    for line in lines:
        line.sort(key=lambda w: w.x)
        cur_x0 = line[0].x
        cur_y0 = line[0].y
        cur_x1 = line[0].x + line[0].w
        cur_y1 = line[0].y + line[0].h
        for wb in line[1:]:
            gap = wb.x - cur_x1
            # Bridge normal word spacing inside a line; split wide column gaps
            if gap <= max(0.035, wb.h * 2.5):
                cur_x0 = min(cur_x0, wb.x)
                cur_y0 = min(cur_y0, wb.y)
                cur_x1 = max(cur_x1, wb.x + wb.w)
                cur_y1 = max(cur_y1, wb.y + wb.h)
            else:
                rects.append({
                    "x": round(max(0.0, cur_x0 - 0.003), 4),
                    "y": round(max(0.0, cur_y0 - 0.002), 4),
                    "w": round(min(1.0, cur_x1 - cur_x0 + 0.006), 4),
                    "h": round(min(1.0, cur_y1 - cur_y0 + 0.004), 4),
                })
                cur_x0, cur_y0, cur_x1, cur_y1 = wb.x, wb.y, wb.x + wb.w, wb.y + wb.h
        rects.append({
            "x": round(max(0.0, cur_x0 - 0.003), 4),
            "y": round(max(0.0, cur_y0 - 0.002), 4),
            "w": round(min(1.0, cur_x1 - cur_x0 + 0.006), 4),
            "h": round(min(1.0, cur_y1 - cur_y0 + 0.004), 4),
        })
    return rects
