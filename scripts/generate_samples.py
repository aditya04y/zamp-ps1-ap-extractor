"""Generate realistic native & scanned invoice PDFs for PS-1 live demo & test suite."""

from __future__ import annotations

import random
from pathlib import Path
from typing import List, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT_DIR = Path(__file__).resolve().parents[1] / "sample_data" / "invoices"


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class VectorPdfInvoice:
    """Minimal, crisp PDF 1.4 invoice generator with selectable Helvetica & Courier text."""

    def __init__(self, width: int = 612, height: int = 792):
        self.width = width
        self.height = height
        self.ops: List[str] = []

    def rect(self, x: float, y_top: float, w: float, h: float, fill_rgb: Tuple[float, float, float] | None = None, stroke_rgb: Tuple[float, float, float] | None = None, lw: float = 0.75) -> None:
        y = self.height - y_top - h
        if fill_rgb:
            self.ops.append(f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg {x:.2f} {y:.2f} {w:.2f} {h:.2f} re f")
        if stroke_rgb:
            self.ops.append(f"{lw:.2f} w {stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG {x:.2f} {y:.2f} {w:.2f} {h:.2f} re S")

    def line(self, x1: float, y_top1: float, x2: float, y_top2: float, rgb: Tuple[float, float, float] = (0.82, 0.85, 0.90), lw: float = 0.75) -> None:
        y1 = self.height - y_top1
        y2 = self.height - y_top2
        self.ops.append(f"{lw:.2f} w {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG {x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S")

    def text(self, x: float, y_top: float, s: str, font: str = "F1", size: float = 10.0, rgb: Tuple[float, float, float] = (0.07, 0.09, 0.14)) -> None:
        y = self.height - y_top
        self.ops.append(f"BT /{font} {size:.1f} Tf {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg 1 0 0 1 {x:.2f} {y:.2f} Tm ({_pdf_escape(s)}) Tj ET")

    def save(self, out_path: Path) -> None:
        stream_data = "\n".join(self.ops).encode("latin-1", errors="replace")
        objects: List[bytes] = []

        objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
        objects.append(b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n")
        objects.append(
            f"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.width} {self.height}] "
            f"/Resources << /Font << /F1 4 0 R /F2 5 0 R /F3 6 0 R >> >> /Contents 7 0 R >>\nendobj\n".encode("ascii")
        )
        objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
        objects.append(b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n")
        objects.append(b"6 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>\nendobj\n")
        objects.append(
            f"7 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream\nendobj\n"
        )

        pdf = bytearray(b"%PDF-1.4\n")
        offsets: List[int] = [0]
        for obj in objects:
            offsets.append(len(pdf))
            pdf.extend(obj)
        xref_pos = len(pdf)
        pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets[1:]:
            pdf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        pdf.extend(
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        out_path.write_bytes(bytes(pdf))


def _draw_standard_shell(
    pdf: VectorPdfInvoice,
    vendor: str,
    vendor_addr: str,
    ein: str,
    banner: str,
    accent: Tuple[float, float, float],
    meta_rows: List[Tuple[str, str]],
) -> None:
    # Header bar
    pdf.rect(0, 0, 612, 8, fill_rgb=accent)
    pdf.text(44, 50, vendor, font="F2", size=16, rgb=(0.06, 0.09, 0.16))
    pdf.text(44, 67, vendor_addr, font="F1", size=9.5, rgb=(0.35, 0.40, 0.48))
    pdf.text(44, 82, f"EIN: {ein}", font="F1", size=9.5, rgb=(0.35, 0.40, 0.48))

    pdf.text(410, 50, banner, font="F2", size=18, rgb=accent)
    y = 74
    for k, v in meta_rows:
        pdf.text(365, y, f"{k}: {v}", font="F2" if "Invoice" in k or "PO" in k else "F1", size=9.5)
        y += 15

    pdf.line(44, 140, 568, 140, rgb=(0.86, 0.88, 0.92), lw=1.0)
    pdf.text(44, 162, "BILL TO:", font="F2", size=8.5, rgb=(0.45, 0.50, 0.58))
    pdf.text(44, 177, "Zamp Enterprise Operations Inc. (AP Department)", font="F2", size=10)
    pdf.text(44, 192, "548 Market Street, Suite 41200, San Francisco, CA 94104", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.text(44, 206, "ap-invoices@zamp-ops.example.com", font="F1", size=9, rgb=(0.35, 0.40, 0.48))


def build_clean_happy_path() -> None:
    pdf = VectorPdfInvoice()
    _draw_standard_shell(
        pdf,
        vendor="Apex Cloud Infrastructure Inc.",
        vendor_addr="1200 Cloudways Blvd, Austin, TX 78701",
        ein="84-2910442",
        banner="TAX INVOICE",
        accent=(0.145, 0.388, 0.922),
        meta_rows=[
            ("Invoice Number", "INV-2026-8841"),
            ("Invoice Date", "2026-11-28"),
            ("Due Date", "2026-12-28"),
            ("PO Number", "PO-2026-0412"),
        ],
    )
    pdf.rect(44, 234, 524, 24, fill_rgb=(0.94, 0.96, 0.99), stroke_rgb=(0.84, 0.88, 0.94))
    pdf.text(54, 250, "Description                                       Qty      Unit Price      Line Total", font="F2", size=9.5)

    rows = [
        ("1. GPU Compute Cluster (A100 Node Reservation)", "10", "$1,200.00", "$12,000.00"),
        ("2. Managed PostgreSQL HA Cluster", "2", "$2,250.00", "$4,500.00"),
        ("3. S3 Object Storage & Egress Tier (25 TB)", "1", "$2,000.00", "$2,000.00"),
    ]
    y = 280
    for desc, qty, unit_p, tot in rows:
        line_str = f"{desc:<50} {qty:>3}   {unit_p:>11}   {tot:>11}"
        pdf.text(54, y, line_str, font="F3", size=9.2)
        pdf.line(44, y + 10, 568, y + 10, rgb=(0.92, 0.93, 0.96))
        y += 28

    pdf.text(360, 400, "Subtotal: $18,500.00", font="F1", size=10.5)
    pdf.text(360, 420, "Sales Tax (8.0%): $1,480.00", font="F1", size=10.5)
    pdf.rect(348, 434, 220, 30, fill_rgb=(0.94, 0.96, 0.99), stroke_rgb=(0.145, 0.388, 0.922))
    pdf.text(360, 453, "Total Due: $19,980.00", font="F2", size=11.5, rgb=(0.08, 0.22, 0.56))

    pdf.text(44, 520, "Payment Terms: Net 30 | ACH Routing: 111000614 | Account Ending: 4821", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.text(44, 536, "Reference Project: PRJ-INFRA-GPU | Cost Center: CC-ENG-400", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.save(OUT_DIR / "INV-2026-8841_Apex_Cloud_Clean.pdf")


def build_scanned_split_po_tolerance() -> None:
    """Create a real raster-only tilted scanned image PDF (0 embedded text) for OCR testing."""
    w, h = 1650, 2135
    img = Image.new("RGB", (w, h), (249, 247, 242))
    draw = ImageDraw.Draw(img)

    try:
        f_bold_lg = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 44)
        f_bold_md = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 30)
        f_reg = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 27)
        f_mono = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", 25)
    except OSError:
        f_bold_lg = f_bold_md = f_reg = f_mono = ImageFont.load_default()

    # Header & vendor details
    draw.rectangle([0, 0, w, 24], fill=(32, 64, 96))
    draw.text((110, 95), "Northstar Logistics & Freight LLC", fill=(20, 26, 36), font=f_bold_lg)
    draw.text((110, 155), "890 Distribution Pkwy, Dallas, TX 75212", fill=(70, 78, 92), font=f_reg)
    draw.text((110, 195), "EIN: 52-7741908 | MC-884920", fill=(70, 78, 92), font=f_reg)

    draw.text((1040, 95), "FREIGHT INVOICE", fill=(32, 64, 96), font=f_bold_lg)
    draw.text((990, 170), "Invoice Number: INV-NF-9023", fill=(18, 22, 30), font=f_bold_md)
    draw.text((990, 215), "Invoice Date: 2026-11-29", fill=(25, 30, 38), font=f_reg)
    draw.text((990, 255), "Due Date: 2026-12-14", fill=(25, 30, 38), font=f_reg)
    draw.text((990, 295), "PO Number: PO-2026-0389", fill=(18, 22, 30), font=f_bold_md)

    draw.line([110, 360, 1540, 360], fill=(170, 175, 185), width=3)
    draw.text((110, 395), "BILL TO: Zamp Enterprise Operations Inc. (Accounts Payable)", fill=(30, 35, 45), font=f_reg)
    draw.text((110, 435), "Project Ref: PRJ-DC-WEST | Milestone 2 Final Delivery", fill=(55, 62, 74), font=f_reg)

    # Table
    draw.rectangle([110, 520, 1540, 585], fill=(228, 233, 240), outline=(140, 150, 165), width=2)
    draw.text((135, 538), "Line Item Description", fill=(20, 25, 35), font=f_bold_md)
    draw.text((1000, 538), "Qty", fill=(20, 25, 35), font=f_bold_md)
    draw.text((1140, 538), "Unit Price", fill=(20, 25, 35), font=f_bold_md)
    draw.text((1360, 538), "Amount", fill=(20, 25, 35), font=f_bold_md)

    draw.text((135, 625), "Dedicated Linehaul Freight Phase 2 (Reno Rack Delivery)", fill=(20, 25, 35), font=f_reg)
    draw.text((1015, 625), "1", fill=(20, 25, 35), font=f_mono)
    draw.text((1140, 625), "$10,000.00", fill=(20, 25, 35), font=f_mono)
    draw.text((1355, 625), "$10,000.00", fill=(20, 25, 35), font=f_mono)

    draw.text((135, 695), "Winter Corridor Diesel Fuel Surcharge (1.4% Pass-Through)", fill=(20, 25, 35), font=f_reg)
    draw.text((1015, 695), "1", fill=(20, 25, 35), font=f_mono)
    draw.text((1140, 695), "$140.00", fill=(20, 25, 35), font=f_mono)
    draw.text((1355, 695), "$140.00", fill=(20, 25, 35), font=f_mono)

    draw.line([110, 770, 1540, 770], fill=(180, 185, 195), width=2)

    draw.text((1020, 820), "Subtotal: $10,140.00", fill=(20, 25, 35), font=f_reg)
    draw.text((1020, 868), "Tax (0.0% Freight Exempt): $0.00", fill=(20, 25, 35), font=f_reg)
    draw.rectangle([1000, 920, 1540, 995], fill=(235, 240, 248), outline=(32, 64, 96), width=3)
    draw.text((1020, 942), "Total Due: $10,140.00", fill=(18, 42, 82), font=f_bold_md)

    draw.text((110, 1100), "Note: Prior Milestone 1 (INV-NF-8801 for $14,000.00) billed separately under PO-2026-0389.", fill=(55, 62, 74), font=f_reg)
    draw.text((110, 1150), "Payment Terms: Net 15 | ACH Account Ending: 9034", fill=(55, 62, 74), font=f_reg)

    # Rubber scan stamp
    stamp = Image.new("RGBA", (420, 110), (255, 255, 255, 0))
    sd = ImageDraw.Draw(stamp)
    sd.rectangle([4, 4, 412, 102], outline=(165, 38, 42, 190), width=5)
    sd.text((28, 32), "SCANNED COPY · AP MAILROOM", fill=(165, 38, 42, 190), font=f_bold_md)
    rot_stamp = stamp.rotate(7, expand=True)
    img.paste(rot_stamp, (140, 1280), rot_stamp)

    # Subtle scan tilt + light paper grain (realistic scan without hurting OCR legibility)
    rng = random.Random(42)
    px = img.load()
    for _ in range(18000):
        rx = rng.randint(0, w - 1)
        ry = rng.randint(0, h - 1)
        px[rx, ry] = (210, 208, 202)
    tilted = img.rotate(-0.65, resample=Image.Resampling.BICUBIC, fillcolor=(244, 242, 236))
    tilted = tilted.filter(ImageFilter.GaussianBlur(radius=0.35))
    tilted.save(OUT_DIR / "INV-NF-9023_Northstar_Freight_Scan.pdf", "PDF", resolution=180.0)


def build_bundled_implied_po_embedded_tax() -> None:
    pdf = VectorPdfInvoice()
    _draw_standard_shell(
        pdf,
        vendor="Vanguard CyberSec Partners",
        vendor_addr="450 Lexington Ave, Floor 14, New York, NY 10017",
        ein="91-3308415",
        banner="INVOICE",
        accent=(0.059, 0.463, 0.431),
        meta_rows=[
            ("Invoice Number", "INV-VGD-4410"),
            ("Invoice Date", "2026-11-30"),
            ("Due Date", "2026-12-30"),
            ("Ref", "PRJ-SEC-Q4"),
        ],
    )
    pdf.text(44, 224, "Engagement: Q4 Security Readiness & Zero-Trust Red-Team Delivery", font="F1", size=9.5, rgb=(0.25, 0.30, 0.38))

    pdf.rect(44, 248, 524, 24, fill_rgb=(0.94, 0.97, 0.96), stroke_rgb=(0.82, 0.90, 0.88))
    pdf.text(54, 264, "Description                                       Qty      Unit Price      Line Total", font="F2", size=9.5)

    bundled_row = "Enterprise Security Audit & PenTest Package (Bundled Q4 Delivery)   1   $13,750.00   $13,750.00"
    pdf.text(54, 294, bundled_row, font="F3", size=8.5)
    pdf.text(54, 314, "Covers Zero-Trust Architecture Audit, External Penetration Testing, and SOC Playbook Workshop.", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.line(44, 330, 568, 330, rgb=(0.90, 0.93, 0.92))

    pdf.text(280, 385, "Tax Treatment: Inclusive of 10% applicable tax (embedded)", font="F2", size=10, rgb=(0.06, 0.38, 0.34))
    pdf.rect(348, 405, 220, 30, fill_rgb=(0.94, 0.97, 0.96), stroke_rgb=(0.059, 0.463, 0.431))
    pdf.text(360, 424, "Total Due: $13,750.00", font="F2", size=11.5, rgb=(0.04, 0.30, 0.28))

    pdf.text(44, 500, "Note: All three security workstreams delivered and signed off by CISO office.", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.text(44, 516, "Payment Terms: Net 30 | Wire/ACH Account Ending: 1176", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.save(OUT_DIR / "INV-VGD-4410_Vanguard_Bundled_ImpliedPO.pdf")


def build_missing_critical_info() -> None:
    pdf = VectorPdfInvoice()
    _draw_standard_shell(
        pdf,
        vendor="Summit Precision Hardware Co.",
        vendor_addr="710 Industrial Way, San Jose, CA 95112",
        ein="36-4190224",
        banner="PROFORMA DRAFT",
        accent=(0.76, 0.34, 0.08),
        meta_rows=[
            ("Invoice Number", "TBD"),
            ("Invoice Date", "Pending"),
            ("PO Number", "PO-2026-0477"),
            ("Project Ref", "PRJ-LAB-HW"),
        ],
    )
    pdf.rect(44, 234, 524, 24, fill_rgb=(0.99, 0.96, 0.93), stroke_rgb=(0.92, 0.85, 0.78))
    pdf.text(54, 250, "Description                                       Qty      Unit Price      Line Total", font="F2", size=9.5)

    rows = [
        ("1. Rackmount Test Oscilloscope Rig", "2", "$3,200.00", "$6,400.00"),
        ("2. Precision Calibration Probe Kit", "6", "$300.00", "$1,800.00"),
    ]
    y = 280
    for desc, qty, unit_p, tot in rows:
        line_str = f"{desc:<50} {qty:>3}   {unit_p:>11}   {tot:>11}"
        pdf.text(54, y, line_str, font="F3", size=9.2)
        y += 26

    pdf.line(44, 345, 568, 345, rgb=(0.92, 0.86, 0.80))
    pdf.text(350, 378, "Equipment Subtotal: $8,200.00", font="F1", size=10.5)
    pdf.text(120, 412, "Amount Due: Please remit $8,856.00 or $8,200.00 if tax-exempt certificate is attached", font="F2", size=10, rgb=(0.68, 0.24, 0.05))
    pdf.text(44, 480, "Draft Statement Reference: TBD — Formal tax invoice number and issue date to follow upon shipment.", font="F1", size=9, rgb=(0.42, 0.45, 0.50))
    pdf.save(OUT_DIR / "PROFORMA_Summit_Hardware_Missing_Fields.pdf")


def build_overbill_unapproved_line() -> None:
    pdf = VectorPdfInvoice()
    _draw_standard_shell(
        pdf,
        vendor="Meridian Facilities Group",
        vendor_addr="2100 Commerce St, Chicago, IL 60607",
        ein="74-8820193",
        banner="TAX INVOICE",
        accent=(0.78, 0.14, 0.22),
        meta_rows=[
            ("Invoice Number", "INV-2026-7710"),
            ("Invoice Date", "2026-11-29"),
            ("Due Date", "2026-12-29"),
            ("PO Number", "PO-2026-0395"),
        ],
    )
    pdf.rect(44, 234, 524, 24, fill_rgb=(0.99, 0.94, 0.95), stroke_rgb=(0.93, 0.83, 0.85))
    pdf.text(54, 250, "Description                                       Qty      Unit Price      Line Total", font="F2", size=9.5)

    rows = [
        ("1. Server Room HVAC Retrofitting & Ductwork", "1", "$10,500.00", "$10,500.00"),
        ("2. Cleanroom Acoustic Baffle Installation", "1", "$4,500.00", "$4,500.00"),
        ("3. Expedited Emergency Weekend Mobilization Fee", "1", "$2,775.00", "$2,775.00"),
    ]
    y = 280
    for desc, qty, unit_p, tot in rows:
        line_str = f"{desc:<50} {qty:>3}   {unit_p:>11}   {tot:>11}"
        pdf.text(54, y, line_str, font="F3", size=8.8)
        pdf.line(44, y + 10, 568, y + 10, rgb=(0.94, 0.90, 0.91))
        y += 28

    pdf.text(360, 398, "Subtotal: $17,775.00", font="F1", size=10.5)
    pdf.text(360, 418, "Sales Tax (8.0%): $1,422.00", font="F1", size=10.5)
    pdf.rect(348, 434, 220, 30, fill_rgb=(0.99, 0.94, 0.95), stroke_rgb=(0.78, 0.14, 0.22))
    pdf.text(360, 453, "Total Due: $19,197.00", font="F2", size=11.5, rgb=(0.65, 0.10, 0.18))

    pdf.text(44, 520, "Project Ref: PRJ-HQ-FITOUT | Cost Center: CC-FAC-301", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.save(OUT_DIR / "INV-2026-7710_Meridian_Overbill.pdf")


def build_duplicate_invoice() -> None:
    pdf = VectorPdfInvoice()
    _draw_standard_shell(
        pdf,
        vendor="Northstar Logistics & Freight LLC",
        vendor_addr="890 Distribution Pkwy, Dallas, TX 75212",
        ein="52-7741908",
        banner="TAX INVOICE",
        accent=(0.45, 0.25, 0.65),
        meta_rows=[
            ("Invoice Number", "INV-NF-8801"),
            ("Invoice Date", "2026-10-18"),
            ("Due Date", "2026-11-02"),
            ("PO Number", "PO-2026-0389"),
        ],
    )
    pdf.rect(44, 234, 524, 24, fill_rgb=(0.95, 0.95, 0.98), stroke_rgb=(0.86, 0.86, 0.92))
    pdf.text(54, 250, "Description                                       Qty      Unit Price      Line Total", font="F2", size=9.5)

    line_str = f"{'1. Dedicated Linehaul Freight Phase 1 (Dallas to Reno)':<50} {'1':>3}   {'$14,000.00':>11}   {'$14,000.00':>11}"
    pdf.text(54, 280, line_str, font="F3", size=8.8)

    pdf.text(360, 380, "Subtotal: $14,000.00", font="F1", size=10.5)
    pdf.text(360, 400, "Tax (0.0% Exempt): $0.00", font="F1", size=10.5)
    pdf.rect(348, 416, 220, 30, fill_rgb=(0.95, 0.95, 0.98), stroke_rgb=(0.45, 0.25, 0.65))
    pdf.text(360, 435, "Total Due: $14,000.00", font="F2", size=11.5)
    pdf.text(44, 500, "Project Ref: PRJ-DC-WEST | Remit to ACH Ending 9034", font="F1", size=9, rgb=(0.35, 0.40, 0.48))
    pdf.save(OUT_DIR / "INV-NF-8801_Northstar_Duplicate.pdf")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    build_clean_happy_path()
    build_scanned_split_po_tolerance()
    build_bundled_implied_po_embedded_tax()
    build_missing_critical_info()
    build_overbill_unapproved_line()
    build_duplicate_invoice()
    print(f"Generated 6 realistic invoice PDFs in {OUT_DIR}")


if __name__ == "__main__":
    main()
