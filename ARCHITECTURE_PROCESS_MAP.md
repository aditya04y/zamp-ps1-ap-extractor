# PS-1 Process Map & Design Decisions: Invoice Processing (PDF → Decision)

> **Architecture Heritage**: Adapted from our multi-stage grounded document intelligence pipeline (`services/eligibility/` in `tender_extraction`), preserving its strict **Source-Grounding Gate**, **SHA-256 Caching & OCR Confidence Scoring**, **Deterministic + LLM Hybrid Extraction**, and **Split-Viewer Citation Provenance**.

---

## 1. End-to-End 6-Stage Pipeline

```text
[Input PDF / Scanned Image]
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ STAGE 1 · Document Ingestion, Normalization & Local OCR                 │
│  • Compute SHA-256 hash (powering exact binary duplicate check & cache)  │
│  • Inspect native text & word bounding boxes via PDFKit / pypdf         │
│  • Detect image-only / sparse pages -> rasterize @ 180 DPI + Tesseract  │
│  • TSV word confidence filtering + NFKC normalization + noise redaction │
└─────────────────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ STAGE 2 · Document Classification & Region Targeting                    │
│  • Classify doc type (TAX_INVOICE, SCANNED_INVOICE, PROFORMA, CREDIT)   │
│  • Classify pages (NATIVE_TEXT, OCR_TEXT, HYBRID_TABLE, SCANNED_IMAGE)  │
│  • Score billing regions (header, PO block, line items, tax footer)     │
└─────────────────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ STAGE 3 · Deterministic Extraction & Arithmetic Audit                   │
│  • Regex / rule patterns for Invoice#, Dates, Vendor/EIN, PO Ref        │
│  • Line-item row parser + tax mode detector (SEPARATED vs EMBEDDED)     │
│  • Arithmetic cross-check: sum(lines) vs subtotal; subtotal+tax vs total│
└─────────────────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ STAGE 4 · Gemini Ambiguity Resolver + Strict Source Grounding Gate      │
│  • Runs when document has ambiguity, scans, bundled lines, or no PO#    │
│  • Attaches page text (+ page PNG for scanned/hybrid pages)             │
│  • STRICT GROUNDING GATE: Every quote & monetary number must match      │
│    source tokens/numbers on that page; ungrounded/hallucinated claims   │
│    are rejected (never invent missing Invoice#, Date, or Total)         │
└─────────────────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ STAGE 5 · Procurement Matching & AP Policy Rules Engine                 │
│  1. Duplicate Gate: SHA-256 binary match OR (vendor, invoice_no) OR     │
│     fuzzy same-vendor + same-PO + near-identical amount within 7 days   │
│  2. Vendor Registry Gate: Approved/Active status + Tax ID consistency    │
│  3. PO Resolution: Explicit PO# OR Implied PO Match (ranked score on    │
│     vendor + project/ref + description overlap + amount proximity)      │
│  4. Split-PO Ledger Drawdown: Prior billed invoices + current invoice   │
│     vs PO authorized balance                                            │
│  5. Tax & Line Reconciliation: Itemized vs Bundled; Embedded vs         │
│     Separated tax normalization to pre-tax & gross basis                │
│  6. Tolerance Thresholds: Auto-approve band vs Escalate band vs Reject  │
└─────────────────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ STAGE 6 · Confidence Scoring, Coverage Report & Reasoned Decision       │
│  • Outcomes: AUTO_APPROVED | APPROVED_WITH_TOLERANCE |                  │
│              ESCALATE_REVIEW | HOLD_MISSING_INFO | REJECTED             │
│  • Generates clickable page/bbox citations for the Split PDF Viewer     │
│  • Produces ERP Posting Payload OR Actionable Vendor Follow-Up Email    │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Explicit Operational Assumptions (Documented for Live Review)

1. **Currency & Tax Baseline**: Company procurement ledger stores Purchase Orders in **USD ($)** on a **pre-tax (`EXCLUSIVE`)** basis alongside expected tax rate (`8%` / `10%` depending on jurisdiction/category), while vendors may bill either tax-separated or tax-embedded (`INCLUSIVE`). Our matcher normalizes both sides to pre-tax and gross comparisons before testing tolerances.
2. **Tolerance Policy (Configurable in UI)**:
   - **Auto-Approve Band**: Variance within `±2.0%` **AND** `≤ $500.00` (provided vendor is `ACTIVE`, PO is explicit, critical fields are present, OCR confidence `≥ 0.78`, and no duplicate exists).
   - **Escalation Band**: Variance `> 2.0%` and `≤ 5.0%` (or `$500 < |delta| ≤ $2,500`), **OR** implied PO match, **OR** bundled invoice lines against itemized PO, **OR** medium OCR confidence (`0.60 – 0.78`).
   - **Hard Rejection Ceiling**: Variance `> 5.0%` over PO / remaining PO balance, **OR** duplicate invoice, **OR** unapproved/suspended/blacklisted vendor, **OR** cancelled PO.
3. **Missing Mandatory Audit Fields**: An invoice missing **Invoice Number**, **Invoice Date**, or unambiguous **Total Amount** can **never** be approved (even if amount matches a PO), because ERP/audit compliance requires those keys; it routes to `HOLD_MISSING_INFO` with a pre-drafted vendor clarification request.
4. **Split / Partial PO Billing**: One PO can legitimately receive multiple milestone invoices. Cumulative `prior_approved_invoices + current_invoice` is evaluated against `PO.total_amount` (using remaining balance as the denominator for variance checks). Note: only `AUTO_APPROVED` / `APPROVED_WITH_TOLERANCE` / `PAID` invoices consume PO balance; `REJECTED` or `HOLD` invoices do not lock PO funds.

---

## 3. Edge Cases Defined & Built (Non-Trivial Scenarios)

| Scenario | Document Type | Operational Challenge | Expected Decision | Why It Matters |
| :--- | :--- | :--- | :--- | :--- |
| **1. Happy Path** (`INV-2026-8841`) | Clean digital PDF | Explicit `PO-2026-0412`, 3 itemized lines match PO, separated 8% tax, exact total `$19,980.00` | `AUTO_APPROVED` | Zero-touch straight-through processing (`HIGH` confidence). |
| **2. Scanned Split-PO + Fuel Surcharge** (`INV-NF-9023`) | **Real tilted raster scan PDF** (0 native chars) | Needs local OCR + Vision; `PO-2026-0389` already has `$14,000` paid (`INV-NF-8801`), remaining `$10,000`; invoice bills `$10,140` (`+1.4%` surcharge) | `APPROVED_WITH_TOLERANCE` | Tests OCR reliability, cumulative multi-invoice PO balance drawdown, and `±2% / $500` tolerance logic. |
| **3. Implied PO + Bundled Lines + Embedded Tax** (`INV-VGD-4410`) | Clean PDF (omits PO#) | No `PO-` printed anywhere (only `Ref: PRJ-SEC-Q4`); bundles 3 itemized PO lines into 1 lump sum `$13,750` labeled *"Inclusive of 10% tax"* | `ESCALATE_REVIEW` | Tests implied PO ranking, tax back-out (`$13,750 / 1.10 = $12,500`), bundled-to-itemized reconciliation, and human-in-the-loop governance. |
| **4. Missing Critical Audit Fields** (`PROFORMA_Summit`) | Messy PDF | Missing Invoice Number (`TBD`), missing Invoice Date, and conflicting tax-exempt vs tax-inclusive totals (`$8,200` vs `$8,856`) | `HOLD_MISSING_INFO` | Proves the Grounding Gate **never hallucinates missing fields** and automatically drafts a clear vendor follow-up request. |
| **5. Over-Billing + Unapproved Line Item** (`INV-2026-7710`) | Clean PDF | Bills `$17,775` vs `$15,000` PO (`+18.5%` breach) by sneaking in an unapproved `$2,775` `"Emergency Mobilization Fee"` | `REJECTED` | Prevents unauthorized spend leakage; itemizes exact line-level variance and drafts a formal dispute notice. |
| **6. Duplicate Submission** (`INV-NF-8801_Dup` or live re-upload) | Duplicate PDF / Inv# | Re-submits an already `PAID` invoice (or re-uploads an already processed PDF with matching SHA-256) | `REJECTED` | Blocks double-payment fraud/accidents via binary hash + `(vendor_id, invoice_no)` + fuzzy near-duplicate rules. |
