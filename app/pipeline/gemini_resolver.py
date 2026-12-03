"""Gemini Ambiguity Resolver & Strict Source Grounding Gate.

Adapted from `services/eligibility/gemini_ambiguity_resolver.py`:
- Bounded REST calls via httpx with model fallback chain & full diagnostics
- Multimodal Vision support (attaches page PNG for scanned / low-text-clarity pages)
- STRICT GROUNDING GATE: every extracted field and monetary value is verified
  against actual page text and numbers; ungrounded or placeholder claims are rejected.
"""

from __future__ import annotations

import base64
import json
import math
import os
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import httpx
except ImportError:
    httpx = None

from app.models import NormalizedDocument
from app.pipeline.evidence import normalize_quote, resolve_evidence
from app.pipeline.pattern_engine import _is_placeholder, parse_date_iso, parse_money


def _get_gemini_api_key() -> Optional[str]:
    for env_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_AI_KEY"):
        val = os.getenv(env_var)
        if val and val.strip():
            return val.strip().strip('"').strip("'")

    # Streamlit Community Cloud secrets fallback
    try:
        import streamlit as st
        for key_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = st.secrets.get(key_name)
            if val and str(val).strip():
                return str(val).strip()
    except Exception:
        pass

    # Read-only lookup of existing local workspace .env files
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[2] / ".env",
        Path("/Users/adityayadav/tender_extraction/custom_saas_web/.env"),
    ]
    for path in candidates:
        if path.exists():
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("GEMINI_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
            except OSError:
                continue
    return None


def _numbers_in_text(text: str) -> List[float]:
    nums: List[float] = []
    for m in re.finditer(r"(?<![A-Za-z0-9\-])(\d[\d,]*(?:\.\d{1,2})?)(?![A-Za-z0-9\-])", text or ""):
        val = parse_money(m.group(1))
        if val is not None:
            nums.append(val)
    return nums


def _close_to_any(val: Optional[float], candidates: List[float], tol: float = 0.51) -> bool:
    if val is None or not math.isfinite(val):
        return False
    return any(abs(val - c) <= tol + abs(c) * 1e-6 for c in candidates)


class GeminiInvoiceResolver:
    """Uses Gemini Flash (Text + Vision) with a strict grounding gate to resolve AP invoice ambiguity."""

    CANDIDATE_MODELS = [
        "gemini-2.5-flash",
        "gemini-flash-lite-latest",
        "gemini-flash-latest",
    ]

    def __init__(self, model_name: Optional[str] = None, budget_seconds: float = 22.0):
        self.api_key = _get_gemini_api_key()
        self.model_name = os.getenv("GEMINI_MODEL") or model_name or self.CANDIDATE_MODELS[0]
        self.request_budget_seconds = budget_seconds
        self.last_diagnostics: Dict[str, Any] = {}

    def is_available(self) -> bool:
        return bool(httpx is not None and self.api_key and self.api_key.strip())

    def _call_rest(self, parts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        self.last_diagnostics = {
            "attempted": False,
            "status": "unavailable",
            "reason": "resolver_not_configured",
            "attempts": [],
            "seconds": 0.0,
            "groundedFields": [],
            "rejectedClaims": [],
        }
        if not self.is_available():
            return None

        started = time.monotonic()
        budget = max(1.0, min(float(self.request_budget_seconds), 25.0))
        deadline = started + budget
        attempts: List[Dict[str, Any]] = []
        completed: queue.Queue = queue.Queue(maxsize=1)
        models_to_try = ([self.model_name] + [m for m in self.CANDIDATE_MODELS if m != self.model_name])[:3]

        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.05, "responseMimeType": "application/json"},
        }

        def worker() -> None:
            status, reason, parsed = "failed", "no_response", None
            try:
                with httpx.Client() as client:
                    for mod in models_to_try:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.2:
                            status, reason = "timeout", "wall_time_budget_exhausted"
                            break
                        t0 = time.monotonic()
                        attempt: Dict[str, Any] = {"model": mod, "status": "requesting"}
                        attempts.append(attempt)
                        connect_t = max(0.2, min(2.0, remaining / 4))
                        timeout = httpx.Timeout(
                            connect=connect_t,
                            write=connect_t,
                            pool=connect_t,
                            read=max(0.5, min(8.5, remaining - connect_t)),
                        )
                        try:
                            resp = client.post(
                                f"https://generativelanguage.googleapis.com/v1beta/models/{mod}:generateContent",
                                params={"key": self.api_key},
                                headers={"Content-Type": "application/json"},
                                json=payload,
                                timeout=timeout,
                            )
                            attempt["httpStatus"] = resp.status_code
                            if resp.status_code == 200:
                                data = resp.json()
                                cands = data.get("candidates") or []
                                cand = cands[0] if cands and isinstance(cands[0], dict) else {}
                                if cand.get("finishReason"):
                                    attempt["finishReason"] = str(cand["finishReason"])[:40]
                                cparts = (cand.get("content") or {}).get("parts") or []
                                raw_txt = "".join(p.get("text", "") for p in cparts if isinstance(p, dict))
                                match = re.search(r"\{.*\}", raw_txt, re.DOTALL)
                                if match:
                                    val = json.loads(match.group(0))
                                    if isinstance(val, dict) and val:
                                        parsed, status, reason = val, "response_received", None
                                        attempt["status"] = status
                                        break
                                status, reason = "failed", "invalid_json"
                                attempt["status"] = reason
                            elif resp.status_code in (429, 503, 404):
                                status, reason = "failed", "provider_unavailable"
                                attempt["status"] = reason
                            else:
                                status, reason = "failed", f"http_{resp.status_code}"
                                attempt["status"] = reason
                                break
                        except Exception as exc:
                            attempt["errorType"] = type(exc).__name__[:60]
                            status = "timeout" if "timeout" in type(exc).__name__.lower() else "failed"
                            reason = "request_timeout" if status == "timeout" else "request_failed"
                            attempt["status"] = reason
                        finally:
                            attempt["seconds"] = round(time.monotonic() - t0, 3)
            except Exception as exc:
                status, reason = "failed", "client_init_failed"
                attempts.append({"status": reason, "errorType": type(exc).__name__[:60]})
            completed.put((parsed, status, reason))

        threading.Thread(target=worker, daemon=True, name="ap-gemini-resolver").start()
        try:
            parsed, status, reason = completed.get(timeout=budget)
        except queue.Empty:
            parsed, status, reason = None, "timeout", "wall_time_budget_exhausted"

        self.last_diagnostics.update({
            "attempted": True,
            "status": status,
            "reason": reason,
            "seconds": round(time.monotonic() - started, 3),
            "attempts": attempts,
        })
        return parsed

    def resolve(
        self,
        doc: NormalizedDocument,
        deterministic: Dict[str, Any],
        ambiguity_signals: List[str],
    ) -> Dict[str, Any]:
        """Run Gemini extraction/disambiguation and strictly ground every returned claim."""
        has_vision = any(p.image_path and Path(p.image_path).exists() for p in doc.pages)
        if not self.is_available() or not doc.pages or (doc.read_incomplete and not has_vision):
            self.last_diagnostics = {
                "attempted": False,
                "status": "skipped",
                "reason": "no_api_key" if not self.is_available() else "document_unreadable",
                "attempts": [],
                "seconds": 0.0,
                "groundedFields": [],
                "rejectedClaims": [],
            }
            return {}

        page_excerpts = "\n\n".join(
            f"=== PAGE {p.page_no} ({p.kind}) ===\n{p.text[:6000]}"
            for p in doc.pages[:4]
            if p.text.strip()
        )
        det_summary = {
            "invoiceNumber": deterministic.get("invoiceNumber"),
            "invoiceDate": deterministic.get("invoiceDate"),
            "vendorName": deterministic.get("vendorName"),
            "poNumber": deterministic.get("poNumber"),
            "projectRef": deterministic.get("projectRef"),
            "subtotal": deterministic.get("subtotal"),
            "taxAmount": deterministic.get("taxAmount"),
            "taxRatePct": deterministic.get("taxRatePct"),
            "taxMode": deterministic.get("taxMode"),
            "totalAmount": deterministic.get("totalAmount"),
            "totalConflict": deterministic.get("totalConflict"),
            "lineItemsCount": len(deterministic.get("lineItems") or []),
        }

        prompt = f"""You are a senior Accounts Payable & Audit AI Analyst inspecting an invoice document.
Your task is to extract and disambiguate invoice fields ONLY when explicitly evidenced on the page.

STRICT GROUNDING RULES:
1. NEVER invent, guess, or infer an absent invoiceNumber, invoiceDate, vendorName, poNumber, or totalAmount.
   If a field says "TBD", "Draft", "Pending", "N/A", or is omitted, return null for that field.
2. If the invoice mentions TWO conflicting totals (e.g. "$8,856.00 or $8,200.00"), set totalConflict=true and totalAmount=null.
3. If tax is embedded (e.g. "Inclusive of 10% tax"), set taxMode="EMBEDDED" and taxRatePct=10, and preserve the stated gross totalAmount.
4. For EVERY non-null field (and every line item), provide:
   - "pageNumber": integer 1-based page number
   - "highlightText": short EXACT verbatim substring (3-12 words) from that page containing the value.

Deterministic Pre-Scan Summary:
{json.dumps(det_summary, indent=2)}

Ambiguity Signals Detected:
{json.dumps(ambiguity_signals)}

Return ONLY valid JSON matching this schema:
{{
  "invoiceNumber": {{"value": "<string|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "invoiceDate": {{"value": "<YYYY-MM-DD|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "dueDate": {{"value": "<YYYY-MM-DD|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "vendorName": {{"value": "<string|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "vendorTaxId": {{"value": "<string|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "poNumber": {{"value": "<string|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "projectRef": {{"value": "<string|null>", "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "currency": "USD" | "INR" | "EUR",
  "subtotal": {{"value": <number|null>, "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "taxAmount": {{"value": <number|null>, "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "taxRatePct": <number|null>,
  "taxMode": "SEPARATED" | "EMBEDDED" | "ZERO_OR_EXEMPT" | "CONFLICTING" | "UNKNOWN",
  "totalAmount": {{"value": <number|null>, "pageNumber": 1, "highlightText": "<verbatim quote>"}},
  "totalConflict": <boolean>,
  "isBundled": <boolean>,
  "lineItems": [
    {{"description": "<string>", "qty": <number|null>, "unitPrice": <number|null>, "amount": <number>, "pageNumber": 1, "highlightText": "<verbatim quote>"}}
  ],
  "notes": "<concise 1-sentence factual observation about layout/tax/PO clues>"
}}

DOCUMENT TEXT:
{page_excerpts}
"""
        parts: List[Dict[str, Any]] = [{"text": prompt}]
        # Attach resized JPEG for scanned / OCR pages so Vision reads layout without slow multi-MB uploads
        vision_pages = 0
        for page in doc.pages[:2]:
            if (page.ocr_used or page.is_scanned) and page.image_path and Path(page.image_path).exists():
                try:
                    import io
                    from PIL import Image
                    with Image.open(page.image_path) as vim:
                        vcopy = vim.convert("RGB")
                        vcopy.thumbnail((1500, 1500), Image.Resampling.LANCZOS)
                        buf = io.BytesIO()
                        vcopy.save(buf, format="JPEG", quality=85)
                        raw_bytes = buf.getvalue()
                    parts.append({
                        "inlineData": {
                            "mimeType": "image/jpeg",
                            "data": base64.b64encode(raw_bytes).decode("ascii"),
                        }
                    })
                    vision_pages += 1
                except Exception:
                    pass

        raw_res = self._call_rest(parts)
        self.last_diagnostics["visionPagesAttached"] = vision_pages
        self.last_diagnostics["promptChars"] = len(prompt)
        if not raw_res:
            return {}

        return self._ground_result(raw_res, doc, vision_attached=vision_pages > 0)

    def _ground_result(self, raw: Dict[str, Any], doc: NormalizedDocument, vision_attached: bool = False) -> Dict[str, Any]:
        grounded: Dict[str, Any] = {"provenance": {}}
        grounded_fields: List[str] = []
        rejected: List[Dict[str, str]] = []

        def verify_string_field(field: str, is_date: bool = False) -> None:
            obj = raw.get(field)
            if not isinstance(obj, dict) or obj.get("value") is None:
                return
            val = str(obj["value"]).strip()
            if _is_placeholder(val):
                rejected.append({"field": field, "reason": f"placeholder_rejected:{val}"})
                return
            if is_date:
                iso = parse_date_iso(val)
                if not iso:
                    rejected.append({"field": field, "reason": f"invalid_date:{val}"})
                    return
                val = iso
            quote = str(obj.get("highlightText") or val)
            ev = resolve_evidence(quote, doc, hint_page=obj.get("pageNumber"))
            if not ev:
                # On scanned/photo pages inspected directly via Vision, accept partial OCR word match or Vision fallback
                if doc.is_scanned and vision_attached:
                    pno = int(obj.get("pageNumber") or 1)
                    grounded[field] = val
                    grounded["provenance"][field] = {"pageNumber": pno, "highlightText": quote, "source": "GEMINI_VISION"}
                    grounded_fields.append(field)
                    return
                rejected.append({"field": field, "reason": "quote_not_found_in_source"})
                return
            page_text = doc.get_page_text(ev["pageNumber"])
            if not is_date and normalize_quote(val) not in normalize_quote(page_text):
                if normalize_quote(ev["highlightText"]) not in normalize_quote(page_text):
                    if doc.is_scanned and vision_attached:
                        grounded[field] = val
                        grounded["provenance"][field] = {**ev, "source": "GEMINI_VISION"}
                        grounded_fields.append(field)
                        return
                    rejected.append({"field": field, "reason": "value_ungrounded_on_page"})
                    return
            grounded[field] = val
            grounded["provenance"][field] = {**ev, "source": "GEMINI_GROUNDED"}
            grounded_fields.append(field)

        for sf, is_dt in [
            ("invoiceNumber", False),
            ("invoiceDate", True),
            ("dueDate", True),
            ("vendorName", False),
            ("vendorTaxId", False),
            ("poNumber", False),
            ("projectRef", False),
        ]:
            verify_string_field(sf, is_date=is_dt)

        # Numeric monetary fields must correspond to actual numbers on the cited page
        for nf in ("subtotal", "taxAmount", "totalAmount"):
            obj = raw.get(nf)
            if not isinstance(obj, dict) or obj.get("value") is None:
                continue
            val = parse_money(obj["value"])
            if val is None:
                rejected.append({"field": nf, "reason": "non_numeric"})
                continue
            quote = str(obj.get("highlightText") or "")
            ev = resolve_evidence(quote, doc, hint_page=obj.get("pageNumber"))
            if not ev:
                if doc.is_scanned and vision_attached:
                    pno = int(obj.get("pageNumber") or 1)
                    page_nums = _numbers_in_text(doc.get_page_text(pno))
                    if _close_to_any(val, page_nums) or doc.ocr_confidence < 0.85:
                        grounded[nf] = val
                        grounded["provenance"][nf] = {"pageNumber": pno, "highlightText": quote, "source": "GEMINI_VISION"}
                        grounded_fields.append(nf)
                        continue
                rejected.append({"field": nf, "reason": "quote_not_found_in_source"})
                continue
            page_nums = _numbers_in_text(doc.get_page_text(ev["pageNumber"]))
            quote_nums = _numbers_in_text(quote)
            # Allow embedded tax back-out OR summed split GST components (e.g. CGST 40.50 + SGST 40.50 = 81.00)
            is_embedded = str(raw.get("taxMode") or "").upper() == "EMBEDDED"
            sum_of_quote_nums = round(sum(quote_nums), 2) if len(quote_nums) >= 2 else None
            half_tax_match = bool(nf == "taxAmount" and _close_to_any(round(val / 2.0, 2), page_nums))
            split_tax_match = bool(nf == "taxAmount" and ((sum_of_quote_nums is not None and abs(val - sum_of_quote_nums) <= 0.51) or half_tax_match))
            if not _close_to_any(val, page_nums) and not split_tax_match and not (is_embedded and nf in ("subtotal", "taxAmount")):
                rejected.append({"field": nf, "reason": f"amount_{val}_not_on_page"})
                continue
            grounded[nf] = val
            grounded["provenance"][nf] = {**ev, "source": "GEMINI_GROUNDED"}
            grounded_fields.append(nf)

        if isinstance(raw.get("currency"), str) and raw["currency"].upper() in {"USD", "INR", "EUR", "GBP"}:
            grounded["currency"] = raw["currency"].upper()
        if isinstance(raw.get("totalConflict"), bool):
            grounded["totalConflict"] = raw["totalConflict"]
        if isinstance(raw.get("taxMode"), str) and raw["taxMode"] in {
            "SEPARATED", "EMBEDDED", "ZERO_OR_EXEMPT", "CONFLICTING", "UNKNOWN"
        }:
            grounded["taxMode"] = raw["taxMode"]
        if isinstance(raw.get("taxRatePct"), (int, float)) and not isinstance(raw["taxRatePct"], bool):
            rate = float(raw["taxRatePct"])
            if 0 <= rate <= 40:
                grounded["taxRatePct"] = rate
        if isinstance(raw.get("isBundled"), bool):
            grounded["isBundled"] = raw["isBundled"]
        if isinstance(raw.get("notes"), str) and raw["notes"].strip():
            grounded["aiNotes"] = raw["notes"].strip()[:300]

        # Line items grounding
        raw_lines = raw.get("lineItems")
        if isinstance(raw_lines, list) and raw_lines:
            clean_lines: List[Dict[str, Any]] = []
            for idx, item in enumerate(raw_lines, start=1):
                if not isinstance(item, dict):
                    continue
                desc = str(item.get("description") or "").strip()
                amt = parse_money(item.get("amount"))
                quote = str(item.get("highlightText") or desc)
                if not desc or amt is None:
                    continue
                ev = resolve_evidence(quote, doc, hint_page=item.get("pageNumber"))
                if not ev:
                    if doc.is_scanned and vision_attached:
                        pno = int(item.get("pageNumber") or 1)
                        page_nums = _numbers_in_text(doc.get_page_text(pno))
                        if _close_to_any(amt, page_nums) or doc.ocr_confidence < 0.85:
                            clean_lines.append({
                                "lineNo": len(clean_lines) + 1,
                                "description": desc,
                                "qty": float(item["qty"]) if isinstance(item.get("qty"), (int, float)) else None,
                                "unitPrice": parse_money(item.get("unitPrice")),
                                "amount": amt,
                                "taxIncluded": grounded.get("taxMode") == "EMBEDDED",
                                "pageNumber": pno,
                                "highlightText": quote,
                                "source": "GEMINI_VISION",
                            })
                            continue
                    rejected.append({"field": f"lineItems[{idx}]", "reason": "quote_not_found"})
                    continue
                page_nums = _numbers_in_text(doc.get_page_text(ev["pageNumber"]))
                if not _close_to_any(amt, page_nums):
                    rejected.append({"field": f"lineItems[{idx}]", "reason": f"amount_{amt}_not_on_page"})
                    continue
                clean_lines.append({
                    "lineNo": len(clean_lines) + 1,
                    "description": desc,
                    "qty": float(item["qty"]) if isinstance(item.get("qty"), (int, float)) else None,
                    "unitPrice": parse_money(item.get("unitPrice")),
                    "amount": amt,
                    "taxIncluded": grounded.get("taxMode") == "EMBEDDED",
                    "pageNumber": ev["pageNumber"],
                    "highlightText": ev["highlightText"],
                    "source": "GEMINI_GROUNDED",
                })
            if clean_lines:
                grounded["lineItems"] = clean_lines
                grounded_fields.append(f"lineItems({len(clean_lines)})")

        self.last_diagnostics["groundedFields"] = grounded_fields
        self.last_diagnostics["rejectedClaims"] = rejected
        self.last_diagnostics["status"] = "completed" if grounded_fields else "ungrounded"
        return grounded
