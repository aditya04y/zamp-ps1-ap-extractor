"""SQLite WAL Procurement Ledger, Run History, and Policy Store."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

BASE_DIR = Path(__file__).resolve().parents[1]
SEED_PATH = BASE_DIR / "sample_data" / "seed_ledger.json"
DEFAULT_DB_PATH = BASE_DIR / "data" / "ap_ledger.db"


class LedgerDB:
    """Thread-safe SQLite WAL repository for vendors, POs, settled invoices, policy, and run history."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH, seed_path: str | Path = SEED_PATH):
        self.db_path = Path(db_path)
        self.seed_path = Path(seed_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.ensure_initialized()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def ensure_initialized(self) -> None:
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS vendors (
                    vendor_id TEXT PRIMARY KEY,
                    legal_name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL,
                    tax_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payment_terms TEXT NOT NULL,
                    bank_last4 TEXT NOT NULL,
                    country TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS purchase_orders (
                    po_number TEXT PRIMARY KEY,
                    vendor_id TEXT NOT NULL,
                    project_code TEXT NOT NULL,
                    cost_center TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    subtotal REAL NOT NULL,
                    tax_rate REAL NOT NULL,
                    tax_amount REAL NOT NULL,
                    total_amount REAL NOT NULL,
                    tax_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (vendor_id) REFERENCES vendors(vendor_id)
                );
                CREATE TABLE IF NOT EXISTS po_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    po_number TEXT NOT NULL,
                    line_no INTEGER NOT NULL,
                    sku TEXT NOT NULL,
                    description TEXT NOT NULL,
                    qty REAL NOT NULL,
                    unit_price REAL NOT NULL,
                    line_total REAL NOT NULL,
                    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS settled_invoices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_number TEXT NOT NULL,
                    vendor_id TEXT NOT NULL,
                    po_number TEXT,
                    invoice_date TEXT,
                    subtotal REAL NOT NULL,
                    tax_amount REAL NOT NULL,
                    total_amount REAL NOT NULL,
                    status TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    booked_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    vendor_id TEXT,
                    vendor_name TEXT,
                    invoice_number TEXT,
                    invoice_date TEXT,
                    po_number TEXT,
                    po_match_kind TEXT,
                    extracted_total REAL,
                    po_remaining_before REAL,
                    variance_amount REAL,
                    variance_pct REAL,
                    decision TEXT NOT NULL,
                    confidence_score REAL NOT NULL,
                    confidence_grade TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    booked_to_ledger INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS policy_config (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );
            """)
            count = conn.execute("SELECT COUNT(*) FROM vendors").fetchone()[0]
            if count == 0:
                self._seed_locked(conn, clear_runs=False)

    def _seed_locked(self, conn: sqlite3.Connection, clear_runs: bool) -> None:
        seed = json.loads(self.seed_path.read_text(encoding="utf-8"))
        conn.execute("DELETE FROM settled_invoices")
        conn.execute("DELETE FROM po_lines")
        conn.execute("DELETE FROM purchase_orders")
        conn.execute("DELETE FROM vendors")
        conn.execute("DELETE FROM policy_config")
        if clear_runs:
            conn.execute("DELETE FROM runs")

        for k, v in (seed.get("policy_config") or {}).items():
            conn.execute("INSERT INTO policy_config (key, value_json) VALUES (?, ?)", (k, json.dumps(v)))

        for v in seed.get("vendors") or []:
            conn.execute(
                """INSERT INTO vendors (vendor_id, legal_name, aliases_json, tax_id, status, payment_terms, bank_last4, country)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    v["vendor_id"],
                    v["legal_name"],
                    json.dumps(v.get("aliases") or []),
                    v["tax_id"],
                    v["status"],
                    v["payment_terms"],
                    v["bank_last4"],
                    v["country"],
                ),
            )

        for po in seed.get("purchase_orders") or []:
            conn.execute(
                """INSERT INTO purchase_orders (
                       po_number, vendor_id, project_code, cost_center, currency,
                       subtotal, tax_rate, tax_amount, total_amount, tax_mode, status, notes, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    po["po_number"], po["vendor_id"], po["project_code"], po["cost_center"],
                    po["currency"], po["subtotal"], po["tax_rate"], po["tax_amount"],
                    po["total_amount"], po["tax_mode"], po["status"], po["notes"], po["created_at"],
                ),
            )
            for ln in po.get("lines") or []:
                conn.execute(
                    """INSERT INTO po_lines (po_number, line_no, sku, description, qty, unit_price, line_total)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (po["po_number"], ln["line_no"], ln["sku"], ln["description"], ln["qty"], ln["unit_price"], ln["line_total"]),
                )

        now_iso = datetime.now(timezone.utc).isoformat()
        for si in seed.get("settled_invoices") or []:
            conn.execute(
                """INSERT INTO settled_invoices (
                       invoice_number, vendor_id, po_number, invoice_date,
                       subtotal, tax_amount, total_amount, status, sha256, notes, booked_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    si["invoice_number"], si["vendor_id"], si.get("po_number"), si.get("invoice_date"),
                    si["subtotal"], si["tax_amount"], si["total_amount"], si["status"],
                    si["sha256"], si.get("notes", ""), now_iso,
                ),
            )

    def reset_demo_ledger(self, clear_runs: bool = True) -> None:
        with self._conn() as conn:
            self._seed_locked(conn, clear_runs=clear_runs)

    def get_policy(self) -> Dict[str, Any]:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value_json FROM policy_config").fetchall()
            return {r["key"]: json.loads(r["value_json"]) for r in rows}

    def update_policy(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        current = self.get_policy()
        with self._conn() as conn:
            for key, val in updates.items():
                if key in current:
                    conn.execute(
                        "INSERT OR REPLACE INTO policy_config (key, value_json) VALUES (?, ?)",
                        (key, json.dumps(val)),
                    )
        return self.get_policy()

    def list_vendors(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM vendors ORDER BY vendor_id").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["aliases"] = json.loads(d.pop("aliases_json"))
                out.append(d)
            return out

    def list_purchase_orders(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            pos = conn.execute(
                """SELECT p.*, v.legal_name AS vendor_name, v.status AS vendor_status
                   FROM purchase_orders p
                   JOIN vendors v ON v.vendor_id = p.vendor_id
                   ORDER BY p.po_number"""
            ).fetchall()
            lines_rows = conn.execute("SELECT * FROM po_lines ORDER BY po_number, line_no").fetchall()
            settled_rows = conn.execute("SELECT * FROM settled_invoices ORDER BY id").fetchall()

            lines_by_po: Dict[str, List[Dict[str, Any]]] = {}
            for lr in lines_rows:
                lines_by_po.setdefault(lr["po_number"], []).append(dict(lr))

            settled_by_po: Dict[str, List[Dict[str, Any]]] = {}
            for sr in settled_rows:
                if sr["po_number"]:
                    settled_by_po.setdefault(sr["po_number"], []).append(dict(sr))

            out = []
            for p in pos:
                d = dict(p)
                po_num = d["po_number"]
                settled = settled_by_po.get(po_num, [])
                billed_total = round(sum(s["total_amount"] for s in settled), 2)
                billed_sub = round(sum(s["subtotal"] for s in settled), 2)
                d["billed_total"] = billed_total
                d["billed_subtotal"] = billed_sub
                d["remaining_total"] = round(max(0.0, d["total_amount"] - billed_total), 2)
                d["remaining_subtotal"] = round(max(0.0, d["subtotal"] - billed_sub), 2)
                d["settled_invoices"] = settled
                d["lines"] = lines_by_po.get(po_num, [])
                out.append(d)
            return out

    def list_settled_invoices(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT s.*, v.legal_name AS vendor_name
                   FROM settled_invoices s
                   LEFT JOIN vendors v ON v.vendor_id = s.vendor_id
                   ORDER BY s.id DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def find_duplicates(
        self,
        sha256: str,
        vendor_id: Optional[str],
        invoice_number: Optional[str],
        po_number: Optional[str],
        total_amount: Optional[float],
        invoice_date: Optional[str],
        window_days: int = 7,
    ) -> List[Dict[str, Any]]:
        matches: List[Dict[str, Any]] = []
        with self._conn() as conn:
            settled = conn.execute("SELECT * FROM settled_invoices").fetchall()
            for row in settled:
                r = dict(row)
                if sha256 and r["sha256"] == sha256:
                    matches.append({"kind": "EXACT_FILE_HASH", "existing": r, "reason": f"Identical PDF file (SHA-256) already settled as {r['invoice_number']}."})
                    continue
                if vendor_id and invoice_number and r["vendor_id"] == vendor_id and r["invoice_number"].strip().upper() == invoice_number.strip().upper():
                    matches.append({"kind": "DUPLICATE_INVOICE_NUMBER", "existing": r, "reason": f"Invoice {r['invoice_number']} from {vendor_id} is already {r['status']} in ledger (booked {r['booked_at'][:10]})."})
                    continue
                if (
                    vendor_id
                    and po_number
                    and total_amount is not None
                    and r["vendor_id"] == vendor_id
                    and r["po_number"] == po_number
                    and abs(float(r["total_amount"]) - float(total_amount)) <= 0.05
                    and invoice_date
                    and r["invoice_date"]
                ):
                    try:
                        d1 = datetime.fromisoformat(invoice_date).date()
                        d2 = datetime.fromisoformat(r["invoice_date"]).date()
                        if abs((d1 - d2).days) <= window_days:
                            matches.append({"kind": "FUZZY_NEAR_DUPLICATE", "existing": r, "reason": f"Same vendor, PO {po_number}, and amount (${total_amount:,.2f}) billed within {window_days} days of {r['invoice_number']}."})
                    except ValueError:
                        pass
        return matches

    def book_settled_invoice(
        self,
        invoice_number: str,
        vendor_id: str,
        po_number: Optional[str],
        invoice_date: Optional[str],
        subtotal: float,
        tax_amount: float,
        total_amount: float,
        sha256: str,
        status: str = "APPROVED_POSTED",
        notes: str = "",
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO settled_invoices (
                       invoice_number, vendor_id, po_number, invoice_date,
                       subtotal, tax_amount, total_amount, status, sha256, notes, booked_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (invoice_number, vendor_id, po_number, invoice_date, subtotal, tax_amount, total_amount, status, sha256, notes, now_iso),
            )
            if po_number:
                po = conn.execute("SELECT total_amount FROM purchase_orders WHERE po_number = ?", (po_number,)).fetchone()
                if po:
                    billed = conn.execute(
                        "SELECT COALESCE(SUM(total_amount), 0) FROM settled_invoices WHERE po_number = ?",
                        (po_number,),
                    ).fetchone()[0]
                    new_status = "CLOSED" if billed >= float(po["total_amount"]) - 0.01 else "PARTIALLY_INVOICED"
                    conn.execute("UPDATE purchase_orders SET status = ? WHERE po_number = ?", (new_status, po_number))

    def save_run(self, result: Dict[str, Any], booked_to_ledger: bool = False) -> None:
        ext = result.get("extraction") or {}
        match = result.get("matching") or {}
        dec = result.get("decision") or {}
        doc = result.get("document") or {}
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO runs (
                       run_id, created_at, filename, file_path, sha256, vendor_id, vendor_name,
                       invoice_number, invoice_date, po_number, po_match_kind, extracted_total,
                       po_remaining_before, variance_amount, variance_pct, decision,
                       confidence_score, confidence_grade, duration_ms, booked_to_ledger, result_json
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    result["runId"],
                    result["createdAt"],
                    doc.get("filename", ""),
                    doc.get("filePath", ""),
                    doc.get("sha256", ""),
                    match.get("vendorId"),
                    match.get("vendorName") or ext.get("vendorName"),
                    ext.get("invoiceNumber"),
                    ext.get("invoiceDate"),
                    match.get("poNumber") or ext.get("poNumber"),
                    match.get("poMatchKind"),
                    ext.get("totalAmount"),
                    match.get("poRemainingBefore"),
                    match.get("varianceAmount"),
                    match.get("variancePct"),
                    dec.get("status", "UNKNOWN"),
                    dec.get("confidenceScore", 0.0),
                    dec.get("confidenceGrade", "LOW"),
                    result.get("durationMs", 0),
                    1 if booked_to_ledger else 0,
                    json.dumps(result),
                ),
            )

    def list_runs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT run_id, created_at, filename, sha256, vendor_id, vendor_name,
                          invoice_number, invoice_date, po_number, po_match_kind,
                          extracted_total, po_remaining_before, variance_amount, variance_pct,
                          decision, confidence_score, confidence_grade, duration_ms, booked_to_ledger
                   FROM runs ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT result_json, booked_to_ledger FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            data = json.loads(row["result_json"])
            data["bookedToLedger"] = bool(row["booked_to_ledger"])
            return data

    def approve_escalated_run(self, run_id: str, reviewer_note: str = "Approved by AP Controller during review") -> Optional[Dict[str, Any]]:
        run = self.get_run(run_id)
        if not run:
            return None
        if run.get("bookedToLedger"):
            return run
        ext = run.get("extraction") or {}
        match = run.get("matching") or {}
        doc = run.get("document") or {}
        dec = run.get("decision") or {}
        inv_no = ext.get("invoiceNumber")
        vendor_id = match.get("vendorId")
        total = ext.get("totalAmount")
        if not (inv_no and vendor_id and total is not None):
            return run
        sub = ext.get("subtotal") if ext.get("subtotal") is not None else total
        tax = ext.get("taxAmount") if ext.get("taxAmount") is not None else 0.0
        self.book_settled_invoice(
            invoice_number=inv_no,
            vendor_id=vendor_id,
            po_number=match.get("poNumber"),
            invoice_date=ext.get("invoiceDate"),
            subtotal=float(sub),
            tax_amount=float(tax),
            total_amount=float(total),
            sha256=doc.get("sha256", run_id),
            status="MANUAL_APPROVED_POSTED",
            notes=reviewer_note,
        )
        dec["status"] = "MANUALLY_APPROVED"
        dec["reviewerNote"] = reviewer_note
        dec["nextAction"] = f"Controller approved & booked to AP ledger ({match.get('poNumber') or 'PO'} updated)."
        dec["summary"] = dec.get("summary", "") + f" Manually approved & posted to AP ledger ({reviewer_note})."
        run["bookedToLedger"] = True
        self.save_run(run, booked_to_ledger=True)
        return run
