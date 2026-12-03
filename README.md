# Zamp AI Solutions Analyst Case Study — PS-1: AP Invoice Processing (PDF → Decision)

An end-to-end Accounts Payable automation workbench that ingests PDFs and photographed/scanned invoices (PNG, JPG, HEIC), runs a 6-stage grounded extraction and procurement matching pipeline, streams stage execution live, and produces auditable decisions with clickable page-coordinate highlights.

---

## Option A — Run Locally (Fast HTML/SSE Split-Viewer)

```bash
chmod +x run.sh
./run.sh
```
Open **http://127.0.0.1:8088**.

---

## Option B — Deploy on Streamlit Community Cloud (Shareable Live Link)

1. **Push this folder to a GitHub repository** (e.g. `zamp-ps1-ap-extractor`).
   Included deployment files:
   - `streamlit_app.py` — Streamlit entrypoint reusing the exact 6-stage pipeline & yellow highlight Split-Viewer
   - `requirements.txt` — Python dependencies (`streamlit`, `pymupdf`, `pypdf`, `pillow`, `pillow-heif`, `httpx`)
   - `packages.txt` — Linux system packages (`tesseract-ocr`, `tesseract-ocr-eng`, `poppler-utils`) for scanned OCR
   - `.streamlit/config.toml` — Theme & 25 MB upload configuration
2. Go to **[share.streamlit.io](https://share.streamlit.io)** → **New app** → select your repo, branch, and main file **`streamlit_app.py`**.
3. Open **Advanced settings → Secrets** and add your Gemini API key:
   ```toml
   GEMINI_API_KEY = "your-gemini-api-key"
   ```
4. Click **Deploy** — Streamlit Cloud installs `packages.txt` + `requirements.txt`, boots `streamlit_app.py`, and gives you a live public URL to submit and demo in your interview.

To test Streamlit locally:
```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

---

## Automated Tests

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

---

## Live Demo Scenarios (Happy Path + 5 Edge Cases)

1. **Happy Path** (`INV-2026-8841_Apex_Cloud_Clean.pdf`) → `AUTO_APPROVED`
2. **Tilted Scanned PDF + Split-PO Tolerance** (`INV-NF-9023_Northstar_Freight_Scan.pdf`) → `APPROVED_WITH_TOLERANCE` (`+1.40%` within `±2% / $500`)
3. **Implied PO + Bundled Line + Embedded Tax** (`INV-VGD-4410_Vanguard_Bundled_ImpliedPO.pdf`) → `ESCALATE_REVIEW` (with 1-click controller approval)
4. **Missing Critical Keys & Conflicting Totals** (`PROFORMA_Summit_Hardware_Missing_Fields.pdf`) → `HOLD_MISSING_INFO` + drafted vendor email
5. **Over-Billing + Unapproved Line Item** (`INV-2026-7710_Meridian_Overbill.pdf`) → `REJECTED` + dispute notice
6. **Duplicate Invoice Submission** (`INV-NF-8801_Northstar_Duplicate.pdf` or re-running Happy Path) → `REJECTED`
