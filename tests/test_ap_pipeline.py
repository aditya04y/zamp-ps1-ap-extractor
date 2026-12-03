"""End-to-end tests for the PS-1 AP Invoice Decision Pipeline & HTTP/SSE API."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from app.db import LedgerDB
from app.models import NormalizedDocument, NormalizedPage, WordBox
from app.pipeline.gemini_resolver import GeminiInvoiceResolver
from app.pipeline.orchestrator import APInvoiceOrchestrator
from app.pipeline.pattern_engine import DeterministicInvoiceEngine
from app.server import app as server_app

SAMPLES_DIR = Path(__file__).resolve().parents[1] / "sample_data" / "invoices"


class TestAPPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db = LedgerDB(self.tmp_path / "test_ledger.db")
        self.orch = APInvoiceOrchestrator(
            db=self.db,
            cache_root=self.tmp_path / "cache",
            use_llm=False,  # Deterministic + local OCR tests run fast and offline
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_happy_path_auto_approved_and_duplicate_on_resubmit(self) -> None:
        pdf = SAMPLES_DIR / "INV-2026-8841_Apex_Cloud_Clean.pdf"
        res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertEqual(res["decision"]["status"], "AUTO_APPROVED")
        self.assertEqual(res["decision"]["confidenceGrade"], "HIGH")
        self.assertEqual(res["matching"]["poNumber"], "PO-2026-0412")
        self.assertEqual(res["matching"]["varianceAmount"], 0.0)
        self.assertTrue(res["bookedToLedger"])
        self.assertTrue(any(c.get("rects") for c in res["citations"]))

        # Re-submitting identical invoice PDF triggers binary SHA-256 Duplicate Gate
        dup_res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertEqual(dup_res["decision"]["status"], "REJECTED")
        self.assertTrue(dup_res["matching"]["duplicates"])
        self.assertEqual(dup_res["matching"]["duplicates"][0]["kind"], "EXACT_FILE_HASH")

    def test_02_scanned_pdf_ocr_split_po_within_tolerance(self) -> None:
        pdf = SAMPLES_DIR / "INV-NF-9023_Northstar_Freight_Scan.pdf"
        res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertTrue(res["document"]["isScanned"])
        self.assertEqual(res["document"]["ocrPages"], [1])
        self.assertEqual(res["extraction"]["invoiceNumber"], "INV-NF-9023")
        self.assertEqual(res["extraction"]["totalAmount"], 10140.0)
        self.assertEqual(len(res["extraction"]["lineItems"]), 2)
        self.assertEqual(res["matching"]["poNumber"], "PO-2026-0389")
        self.assertEqual(res["matching"]["poBilledBefore"], 14000.0)
        self.assertEqual(res["matching"]["poRemainingBefore"], 10000.0)
        self.assertEqual(res["matching"]["varianceAmount"], 140.0)
        self.assertEqual(res["decision"]["status"], "APPROVED_WITH_TOLERANCE")

        # PO-2026-0389 should now be CLOSED in ledger
        po = next(p for p in self.db.list_purchase_orders() if p["po_number"] == "PO-2026-0389")
        self.assertEqual(po["status"], "CLOSED")
        self.assertEqual(po["remaining_total"], 0.0)

    def test_03_implied_po_bundled_embedded_tax_and_controller_override(self) -> None:
        pdf = SAMPLES_DIR / "INV-VGD-4410_Vanguard_Bundled_ImpliedPO.pdf"
        res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertEqual(res["extraction"]["taxMode"], "EMBEDDED")
        self.assertEqual(res["extraction"]["subtotal"], 12500.0)
        self.assertEqual(res["extraction"]["taxAmount"], 1250.0)
        self.assertEqual(res["matching"]["poMatchKind"], "IMPLIED")
        self.assertEqual(res["matching"]["poNumber"], "PO-2026-0501")
        self.assertEqual(res["matching"]["lineMatchMode"], "BUNDLED_SUMMARY")
        self.assertEqual(res["decision"]["status"], "ESCALATE_REVIEW")
        self.assertFalse(res["bookedToLedger"])

        # Human controller approves the escalated run -> updates ledger & closes PO
        updated = self.db.approve_escalated_run(res["runId"])
        self.assertIsNotNone(updated)
        self.assertEqual(updated["decision"]["status"], "MANUALLY_APPROVED")
        self.assertTrue(updated["bookedToLedger"])

    def test_04_missing_critical_info_never_fabricated(self) -> None:
        pdf = SAMPLES_DIR / "PROFORMA_Summit_Hardware_Missing_Fields.pdf"
        res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertIsNone(res["extraction"]["invoiceNumber"])
        self.assertIsNone(res["extraction"]["invoiceDate"])
        self.assertTrue(res["extraction"]["totalConflict"])
        self.assertIsNone(res["extraction"]["totalAmount"])
        self.assertEqual(res["decision"]["status"], "HOLD_MISSING_INFO")
        self.assertEqual(res["decision"]["confidenceGrade"], "LOW")
        self.assertEqual(res["decision"]["draftCommunication"]["type"], "VENDOR_EMAIL_DRAFT")

    def test_05_overbill_and_unapproved_line_rejected(self) -> None:
        pdf = SAMPLES_DIR / "INV-2026-7710_Meridian_Overbill.pdf"
        res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertEqual(res["decision"]["status"], "REJECTED")
        self.assertEqual(len(res["matching"]["unapprovedLines"]), 1)
        self.assertIn("Mobilization", res["matching"]["unapprovedLines"][0]["invoiceDescription"])
        self.assertGreater(res["matching"]["variancePct"], 15.0)
        self.assertEqual(res["decision"]["draftCommunication"]["type"], "VENDOR_DISPUTE_DRAFT")

    def test_06_duplicate_invoice_number_against_seeded_paid_invoice(self) -> None:
        pdf = SAMPLES_DIR / "INV-NF-8801_Northstar_Duplicate.pdf"
        res = self.orch.run_sync(str(pdf), book_if_approved=True)
        self.assertEqual(res["decision"]["status"], "REJECTED")
        dups = res["matching"]["duplicates"]
        self.assertTrue(any(d["kind"] == "DUPLICATE_INVOICE_NUMBER" for d in dups))

    def test_07_gemini_grounding_gate_rejects_hallucinations(self) -> None:
        resolver = GeminiInvoiceResolver()
        doc = NormalizedDocument(
            filename="mock.pdf",
            file_path="/tmp/mock.pdf",
            sha256="abc",
            file_size_bytes=100,
            total_pages=1,
            pages=[
                NormalizedPage(
                    page_no=1,
                    text="Proforma Invoice Number: TBD\nVendor: Summit Precision Hardware Co.\nSubtotal: $8,200.00",
                )
            ],
        )
        hallucinated_ai = {
            "invoiceNumber": {"value": "INV-HALLUCINATED-999", "pageNumber": 1, "highlightText": "Invoice Number: INV-HALLUCINATED-999"},
            "invoiceDate": {"value": "2026-11-30", "pageNumber": 1, "highlightText": "Date: 2026-11-30"},
            "vendorName": {"value": "Summit Precision Hardware Co.", "pageNumber": 1, "highlightText": "Vendor: Summit Precision Hardware Co."},
            "totalAmount": {"value": 99999.00, "pageNumber": 1, "highlightText": "Subtotal: $8,200.00"},
        }
        grounded = resolver._ground_result(hallucinated_ai, doc)
        self.assertNotIn("invoiceNumber", grounded)
        self.assertNotIn("invoiceDate", grounded)
        self.assertNotIn("totalAmount", grounded)
        self.assertEqual(grounded["vendorName"], "Summit Precision Hardware Co.")
        self.assertGreaterEqual(len(resolver.last_diagnostics["rejectedClaims"]), 3)

    def test_08_http_api_and_sse_stream(self) -> None:
        client = TestClient(server_app)
        # Ensure clean baseline via API reset
        r_reset = client.post("/api/ledger/reset", json={"clear_runs": True})
        self.assertEqual(r_reset.status_code, 200)

        r_health = client.get("/api/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertTrue(r_health.json()["ok"])

        r_samples = client.get("/api/samples")
        self.assertEqual(len(r_samples.json()["samples"]), 6)

        # Run Happy Path via SSE stream endpoint (deterministic mode for fast CI test)
        with client.stream(
            "POST",
            "/api/process/stream",
            json={"sample_filename": "INV-2026-8841_Apex_Cloud_Clean.pdf", "use_llm": False},
        ) as stream_resp:
            self.assertEqual(stream_resp.status_code, 200)
            body = "".join(stream_resp.iter_text())
            self.assertIn("pipeline_complete", body)
            self.assertIn("AUTO_APPROVED", body)

        # Verify run appears in dashboard and reset cleanly afterwards
        r_runs = client.get("/api/runs")
        self.assertEqual(r_runs.json()["kpis"]["totalRuns"], 1)

        # Multipart file upload test (simulating drag-and-drop PDF upload in UI)
        sample_bytes = (SAMPLES_DIR / "INV-2026-7710_Meridian_Overbill.pdf").read_bytes()
        r_up = client.post(
            "/api/process",
            files={"file": ("uploaded_overbill.pdf", sample_bytes, "application/pdf")},
            data={"use_llm": "false"},
        )
        self.assertEqual(r_up.status_code, 200)
        self.assertEqual(r_up.json()["decision"]["status"], "REJECTED")

        # Verify page render image URL works
        page_url = r_up.json()["document"]["pages"][0]["imageUrl"]
        r_img = client.get(page_url)
        self.assertEqual(r_img.status_code, 200)
        self.assertEqual(r_img.headers["content-type"], "image/png")

        client.post("/api/ledger/reset", json={"clear_runs": True})

    def test_09_deterministic_spatial_tally_gst_and_amount_in_words(self) -> None:
        words = [
            WordBox("Description", 0.285, 0.286, 0.054, 0.006, 0.92),
            WordBox("HSN/SAC", 0.549, 0.285, 0.051, 0.006, 0.90),
            WordBox("GST", 0.611, 0.285, 0.025, 0.006, 0.91),
            WordBox("Quantity", 0.645, 0.285, 0.045, 0.007, 0.85),
            WordBox("Rate", 0.710, 0.284, 0.025, 0.007, 0.92),
            WordBox("Amount", 0.790, 0.284, 0.043, 0.006, 0.96),
            WordBox("1\\/A1", 0.118, 0.312, 0.026, 0.007, 0.86),
            WordBox("SIZE", 0.151, 0.312, 0.030, 0.007, 0.95),
            WordBox("POSTER", 0.187, 0.312, 0.057, 0.007, 0.96),
            WordBox("4911", 0.553, 0.311, 0.026, 0.006, 0.92),
            WordBox("18", 0.611, 0.311, 0.013, 0.006, 0.91),
            WordBox("%", 0.629, 0.311, 0.009, 0.006, 0.91),
            WordBox("41", 0.665, 0.309, 0.007, 0.006, 0.75),  # Narrow border-corrupted "| 1"
            WordBox("450.00", 0.710, 0.310, 0.038, 0.006, 0.88),
            WordBox("NOS", 0.751, 0.308, 0.021, 0.006, 0.90),
            WordBox("450.00", 0.808, 0.310, 0.041, 0.007, 0.96),
            WordBox("DIGITAL", 0.140, 0.323, 0.049, 0.007, 0.96),
            WordBox("PRINTED", 0.193, 0.323, 0.055, 0.007, 0.96),
            WordBox("ON", 0.252, 0.323, 0.019, 0.007, 0.95),
            WordBox("BANNER", 0.274, 0.323, 0.051, 0.007, 0.95),
            WordBox("MEDIA", 0.329, 0.323, 0.038, 0.007, 0.95),
            WordBox("SGST", 0.451, 0.354, 0.038, 0.007, 0.91),
            WordBox("40.50", 0.815, 0.350, 0.036, 0.007, 0.97),
            WordBox("CGST", 0.451, 0.365, 0.038, 0.007, 0.93),
            WordBox("40.50", 0.817, 0.362, 0.034, 0.007, 0.94),
            WordBox("vee", 0.527, 0.764, 0.026, 0.006, 0.50),
            WordBox("[i", 0.790, 0.764, 0.013, 0.007, 0.51),
            WordBox("531.00", 0.809, 0.765, 0.052, 0.009, 0.82),
            WordBox("Amount", 0.276, 0.791, 0.043, 0.006, 0.93),
            WordBox("Chargeable", 0.323, 0.789, 0.064, 0.006, 0.93),
        ]
        text = (
            "GSTIN/UIN: 07AJEPB8070A1ZR\n"
            "Tax Invoice\n"
            "Invoice No. : 282 Dated : 27-Jul-26\n"
            "Buyer (Bill To)\n"
            "GSTIN: 07AAALI0123Q1Z4\n"
            "Description of Goods | HSN/SAC | GST Rate | Quantity | Rate | per | Amount\n"
            "1\\/A1 SIZE POSTER 4911 18 % 41 450.00 NOS 450.00\n"
            "DIGITAL PRINTED ON BANNER MEDIA\n"
            "SGST OUTPUT 40.50\n"
            "CGST OUTPUT 40.50\n"
            "vee aa [i 531.00\n"
            "Amount Chargeable (in words)\n"
            "INR Five Hundred Thirty One Only\n"
            "Alc Holder's Name : PRINT MEDIA\n"
        )
        doc = NormalizedDocument(
            filename="tally_gst.jpg",
            file_path="/tmp/tally_gst.jpg",
            sha256="tally_sha",
            file_size_bytes=512,
            total_pages=1,
            is_scanned=True,
            full_text=text,
            pages=[NormalizedPage(page_no=1, text=text, words=words, ocr_used=True)],
        )
        ext = DeterministicInvoiceEngine().extract(doc)
        self.assertEqual(ext["invoiceNumber"], "282")
        self.assertEqual(ext["invoiceDate"], "2026-07-27")
        self.assertEqual(ext["vendorName"], "PRINT MEDIA")
        self.assertEqual(ext["vendorTaxId"], "07AJEPB8070A1ZR")
        self.assertEqual(ext["currency"], "INR")
        self.assertEqual(ext["subtotal"], 450.0)
        self.assertEqual(ext["taxAmount"], 81.0)
        self.assertEqual(ext["taxRatePct"], 18.0)
        self.assertEqual(ext["totalAmount"], 531.0)
        self.assertEqual(len(ext["lineItems"]), 1)
        self.assertEqual(ext["lineItems"][0]["qty"], 1.0)
        self.assertEqual(ext["lineItems"][0]["description"], "A1 SIZE POSTER DIGITAL PRINTED ON BANNER MEDIA")
        self.assertTrue(ext["mathAudit"]["reconciled"])
        self.assertEqual(ext["provenance"]["totalAmount"]["highlightText"], "531.00")

    def test_10_deterministic_indian_receipt_schedule_and_pan_fallback(self) -> None:
        text = (
            "Tata AIG General Insurance Co. Ltd.\n"
            "TATA BUNDLED AUTO SECURE - PRIVATE CAR POLICY CUM RECEIPT\n"
            "PAN: AABCT3518Q IRDAI Reg No: 108 GSTIN: OPAABCT3S18012y\n"
            "Policy No & Policy Issued On ]0176802893 , 25 Oct 2025 5:30PM\n"
            "Sub Total (Basic Premium) 15,589\n"
            "Sub Total-Addition 21,475\n"
            "Total Premium (A+B) 53,181\n"
            "IGST(18.00%) 9573\n"
            "Gross Premium Paid 62,754\n"
        )
        doc = NormalizedDocument(
            filename="receipt.heic",
            file_path="/tmp/receipt.heic",
            sha256="receipt_sha",
            file_size_bytes=512,
            total_pages=1,
            is_scanned=True,
            full_text=text,
            pages=[NormalizedPage(page_no=1, text=text, words=[], ocr_used=True)],
        )
        ext = DeterministicInvoiceEngine().extract(doc)
        self.assertEqual(ext["invoiceNumber"], "0176802893")
        self.assertEqual(ext["invoiceDate"], "2025-10-25")
        self.assertEqual(ext["vendorName"], "Tata AIG General Insurance Co. Ltd.")
        self.assertEqual(ext["vendorTaxId"], "AABCT3518Q")
        self.assertEqual(ext["currency"], "INR")
        self.assertEqual(ext["subtotal"], 53181.0)
        self.assertEqual(ext["taxAmount"], 9573.0)
        self.assertEqual(ext["taxRatePct"], 18.0)
        self.assertEqual(ext["totalAmount"], 62754.0)
        self.assertTrue(ext["mathAudit"]["reconciled"])


if __name__ == "__main__":
    unittest.main()
