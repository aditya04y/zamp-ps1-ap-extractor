"""Document Ingestion, Normalization & Local OCR Engine.

Adapted from `services/eligibility/document_normalizer.py`:
- SHA-256 deduplication and persistent OCR/render caching
- Native PDF rendering & word coordinate extraction via macOS PDFKit helper
- Local Tesseract TSV OCR with word-confidence filtering & bounding boxes
- Unicode NFKC normalization & numeric OCR noise redaction
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageFilter, ImageOps

try:
    import fitz  # PyMuPDF — cross-platform PDF render + word boxes (Streamlit Cloud & macOS)
    PYMUPDF_AVAILABLE = True
except ImportError:
    PYMUPDF_AVAILABLE = False

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pass

try:
    from pypdf import PdfReader
    PYPDF_AVAILABLE = True
except ImportError:
    PYPDF_AVAILABLE = False

from app.models import NormalizedDocument, NormalizedPage, WordBox

BASE_DIR = Path(__file__).resolve().parents[2]
PDF_HELPER_BIN = BASE_DIR / "bin" / "pdf_helper"
OCR_CACHE_VERSION = "ap-ocr-v3"


def compute_sha256(file_path: str) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def redact_noise(text: str) -> str:
    """Replace OCR letter 'O'/'o' with digit '0' and heal OCR comma-spaces inside numerical runs.

    Derived from `services/eligibility/document_normalizer.py`.
    """
    text = unicodedata.normalize("NFKC", text or "").replace("\u00ad", "").replace("\u200b", "")
    # Heal OCR space after thousands-separator comma inside amounts (e.g. "$10, 000.00" -> "$10,000.00")
    text = re.sub(r"(?<=\d),(?=\s+\d{3}(?:\b|\.))(\s+)", ",", text)

    def fix_block(m: re.Match) -> str:
        block = m.group(1)
        if not re.search(r"[Oo]", block):
            return block
        if re.search(r"[^\d,$₹€£.Oo]", block):
            return block
        tail = m.end()
        if tail < len(text):
            nxt = text[tail]
            if nxt in "-/\\" or (nxt.isascii() and nxt.isalpha()):
                return block
        return block.replace("O", "0").replace("o", "0")

    return re.sub(
        r"(?<=[\d,$₹€£.])([Oo\d,$₹€£.]+)(?=[^\d,$₹€£.Oo]|$)",
        fix_block,
        text,
    )


class DocumentNormalizer:
    """Normalizes PDF and image invoices into structured pages with text, PNGs, and word boxes."""

    def __init__(self, cache_root: str | Path, max_pages: int = 25):
        self.cache_root = Path(cache_root)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.max_pages = max_pages
        self.tesseract_bin = shutil.which("tesseract")

    def _run_tesseract_tsv(self, png_path: Path, width_px: int, height_px: int) -> Tuple[str, float, List[WordBox], Optional[str]]:
        if not self.tesseract_bin:
            return "", 0.0, [], "Local OCR unavailable: tesseract binary not found."
        try:
            env = dict(os.environ)
            env["OMP_THREAD_LIMIT"] = "1"
            res = subprocess.run(
                [
                    self.tesseract_bin,
                    str(png_path),
                    "stdout",
                    "-l",
                    "eng",
                    "--psm",
                    "3",
                    "-c",
                    "tessedit_create_tsv=1",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30.0,
                env=env,
            )
            rows = list(csv.DictReader(io.StringIO(res.stdout), delimiter="\t", quoting=csv.QUOTE_NONE))
            lines: Dict[Tuple[Any, ...], List[str]] = {}
            confidences: List[Tuple[float, int]] = []
            words: List[WordBox] = []
            w_den = max(1, width_px)
            h_den = max(1, height_px)

            for row in rows:
                word = (row.get("text") or "").strip()
                try:
                    conf = float(row.get("conf", "-1"))
                    left = float(row.get("left", "0"))
                    top = float(row.get("top", "0"))
                    width = float(row.get("width", "0"))
                    height = float(row.get("height", "0"))
                except (ValueError, TypeError):
                    continue
                if not word or not math.isfinite(conf) or not (0 <= conf <= 100):
                    continue
                # Filter out solitary noisy punctuation marks with very low OCR confidence
                if conf < 25 and not re.search(r"[A-Za-z0-9$]", word):
                    continue
                key = (row.get("block_num"), row.get("par_num"), row.get("line_num"))
                lines.setdefault(key, []).append(word)
                confidences.append((conf, max(1, len(word))))
                words.append(WordBox(
                    text=redact_noise(word),
                    x=round(max(0.0, min(1.0, left / w_den)), 4),
                    y=round(max(0.0, min(1.0, top / h_den)), 4),
                    w=round(max(0.001, min(1.0, width / w_den)), 4),
                    h=round(max(0.001, min(1.0, height / h_den)), 4),
                    confidence=round(conf / 100.0, 3),
                ))

            text = redact_noise("\n".join(" ".join(wlist) for wlist in lines.values()).strip())
            weighted_conf = (
                sum(c * wt for c, wt in confidences) / max(1, sum(wt for _, wt in confidences))
                if confidences else 0.0
            )
            if len(re.sub(r"\W", "", text)) < 12 or weighted_conf < 30:
                return "", 0.0, [], "OCR yielded insufficient reliable text; scan quality may be unreadable."
            norm_conf = round(min(0.93, max(0.40, weighted_conf / 100.0)), 3)
            return text, norm_conf, words, None
        except Exception as exc:
            return "", 0.0, [], f"Tesseract OCR failed: {type(exc).__name__}"

    def _read_ocr_cache(self, sha256: str) -> Dict[int, Dict[str, Any]]:
        cache_file = self.cache_root / f"{sha256}-{OCR_CACHE_VERSION}.json"
        if not cache_file.exists():
            return {}
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if data.get("sha256") != sha256 or data.get("version") != OCR_CACHE_VERSION:
                return {}
            return {int(k): v for k, v in (data.get("pages") or {}).items() if str(k).isdigit()}
        except Exception:
            return {}

    def _write_ocr_cache(self, sha256: str, payload: Dict[int, Dict[str, Any]]) -> None:
        if not payload:
            return
        cache_file = self.cache_root / f"{sha256}-{OCR_CACHE_VERSION}.json"
        serializable = {
            "version": OCR_CACHE_VERSION,
            "sha256": sha256,
            "pages": {str(k): v for k, v in payload.items()},
        }
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.cache_root, delete=False) as tf:
                tmp = tf.name
                json.dump(serializable, tf, ensure_ascii=False)
            os.replace(tmp, cache_file)
        except Exception:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def normalize(self, file_path: str, asset_prefix: str = "") -> NormalizedDocument:
        path = Path(file_path)
        filename = path.name
        file_size = path.stat().st_size if path.exists() else 0
        sha256 = compute_sha256(str(path))
        render_dir = self.cache_root / "renders" / sha256
        render_dir.mkdir(parents=True, exist_ok=True)
        warnings: List[str] = []

        ext = path.suffix.lower()
        if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".heic", ".heif"}:
            return self._normalize_image(path, filename, sha256, file_size, render_dir, asset_prefix)

        if ext != ".pdf":
            return NormalizedDocument(
                filename=filename,
                file_path=str(path),
                sha256=sha256,
                file_size_bytes=file_size,
                doc_kind="UNKNOWN_UNREADABLE",
                warnings=[f"Unsupported file format '{ext}'. Upload a PDF or image invoice."],
                read_incomplete=True,
            )

        pages_meta: List[Dict[str, Any]] = []
        if PYMUPDF_AVAILABLE:
            try:
                pages_meta = self._inspect_pdf_fitz(path, render_dir, dpi=165)
            except Exception as exc:
                warnings.append(f"PyMuPDF inspection fallback ({type(exc).__name__}).")

        if not pages_meta and PDF_HELPER_BIN.exists():
            try:
                proc = subprocess.run(
                    [str(PDF_HELPER_BIN), str(path), str(render_dir), "165"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30.0,
                )
                parsed = json.loads(proc.stdout)
                pages_meta = parsed.get("pages") or []
            except Exception as exc:
                warnings.append(f"PDFKit inspection fell back to pypdf ({type(exc).__name__}).")

        # Fallback to pypdf (+ pdftoppm if installed on Linux) when neither fitz nor PDFKit ran
        if not pages_meta and PYPDF_AVAILABLE:
            try:
                reader = PdfReader(str(path))
                pdftoppm = shutil.which("pdftoppm")
                for idx, page in enumerate(reader.pages[: self.max_pages]):
                    pno = idx + 1
                    txt = page.extract_text() or ""
                    out_png = render_dir / f"page_{pno}.png"
                    w_px, h_px = 1275, 1650
                    if pdftoppm and not out_png.exists():
                        prefix = str(render_dir / f"page_{pno}")
                        subprocess.run(
                            [pdftoppm, "-f", str(pno), "-l", str(pno), "-singlefile", "-r", "165", "-png", str(path), prefix],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15.0,
                        )
                    if out_png.exists():
                        with Image.open(out_png) as pim:
                            w_px, h_px = pim.size
                    pages_meta.append({
                        "pageNo": pno,
                        "widthPx": w_px,
                        "heightPx": h_px,
                        "text": txt,
                        "hasEmbeddedText": bool(txt.strip()),
                        "words": [],
                    })
            except Exception:
                return NormalizedDocument(
                    filename=filename,
                    file_path=str(path),
                    sha256=sha256,
                    file_size_bytes=file_size,
                    doc_kind="UNKNOWN_UNREADABLE",
                    warnings=["PDF parsing failed; file may be encrypted or damaged."],
                    read_incomplete=True,
                )

        if not pages_meta:
            return NormalizedDocument(
                filename=filename,
                file_path=str(path),
                sha256=sha256,
                file_size_bytes=file_size,
                doc_kind="UNKNOWN_UNREADABLE",
                warnings=["No readable pages were discovered in the PDF."],
                read_incomplete=True,
            )

        ocr_cache = self._read_ocr_cache(sha256)
        new_ocr_cache: Dict[int, Dict[str, Any]] = dict(ocr_cache)
        normalized_pages: List[NormalizedPage] = []
        ocr_pages: List[int] = []
        ocr_incomplete = False

        for pinfo in pages_meta[: self.max_pages]:
            pno = int(pinfo.get("pageNo", 1))
            raw_text = str(pinfo.get("text") or "")
            cleaned = redact_noise(raw_text.strip())
            width_px = int(pinfo.get("widthPx") or 1275)
            height_px = int(pinfo.get("heightPx") or 1650)
            png_path = render_dir / f"page_{pno}.png"
            image_url = f"{asset_prefix}/renders/{sha256}/page_{pno}.png" if asset_prefix else f"/api/renders/{sha256}/page_{pno}.png"

            raw_words = [
                WordBox(
                    text=redact_noise(str(w.get("text") or "")),
                    x=float(w.get("x", 0.0)),
                    y=float(w.get("y", 0.0)),
                    w=float(w.get("w", 0.0)),
                    h=float(w.get("h", 0.0)),
                    confidence=0.98,
                )
                for w in (pinfo.get("words") or [])
                if str(w.get("text") or "").strip()
            ]

            char_count = len(re.sub(r"\s+", "", cleaned))
            is_scanned_page = char_count < 40

            if not is_scanned_page:
                normalized_pages.append(NormalizedPage(
                    page_no=pno,
                    text=cleaned,
                    raw_text=raw_text,
                    kind="NATIVE_TEXT",
                    confidence=0.98,
                    is_scanned=False,
                    ocr_used=False,
                    char_count=len(cleaned),
                    width_px=width_px,
                    height_px=height_px,
                    image_path=str(png_path) if png_path.exists() else "",
                    image_url=image_url if png_path.exists() else "",
                    words=raw_words,
                ))
                continue

            # Image-only / scanned PDF page -> check OCR cache or run local Tesseract TSV
            cached = ocr_cache.get(pno)
            if cached and cached.get("text"):
                ocr_text = cached["text"]
                ocr_conf = float(cached.get("confidence", 0.80))
                ocr_words = [WordBox(**w) for w in (cached.get("words") or [])]
                ocr_err = None
            elif png_path.exists():
                ocr_text, ocr_conf, ocr_words, ocr_err = self._run_tesseract_tsv(png_path, width_px, height_px)
                if ocr_text:
                    new_ocr_cache[pno] = {
                        "text": ocr_text,
                        "confidence": ocr_conf,
                        "words": [w.to_dict() for w in ocr_words],
                    }
            else:
                ocr_text, ocr_conf, ocr_words, ocr_err = "", 0.0, [], "Page raster image unavailable for OCR."

            if ocr_err:
                warnings.append(f"Page {pno}: {ocr_err}")

            if ocr_text:
                merged_text = (cleaned + "\n\n" + ocr_text).strip() if cleaned and cleaned.lower() not in ocr_text.lower() else ocr_text
                ocr_pages.append(pno)
                if ocr_conf < 0.72:
                    warnings.append(f"Page {pno} OCR confidence is moderate ({ocr_conf:.0%}); verify scanned figures.")
                normalized_pages.append(NormalizedPage(
                    page_no=pno,
                    text=merged_text,
                    raw_text=raw_text,
                    kind="OCR_TEXT",
                    confidence=ocr_conf,
                    is_scanned=False,
                    ocr_used=True,
                    char_count=len(merged_text),
                    width_px=width_px,
                    height_px=height_px,
                    image_path=str(png_path) if png_path.exists() else "",
                    image_url=image_url if png_path.exists() else "",
                    words=ocr_words,
                ))
            else:
                ocr_incomplete = True
                normalized_pages.append(NormalizedPage(
                    page_no=pno,
                    text=cleaned,
                    raw_text=raw_text,
                    kind="SCANNED_IMAGE",
                    confidence=0.35,
                    is_scanned=True,
                    ocr_used=False,
                    char_count=len(cleaned),
                    width_px=width_px,
                    height_px=height_px,
                    image_path=str(png_path) if png_path.exists() else "",
                    image_url=image_url if png_path.exists() else "",
                    words=raw_words,
                ))

        if new_ocr_cache != ocr_cache:
            self._write_ocr_cache(sha256, new_ocr_cache)

        full_text = "\n\n".join(f"--- PAGE {p.page_no} ---\n{p.text}" for p in normalized_pages if p.text.strip())
        avg_conf = sum(p.confidence for p in normalized_pages) / max(1, len(normalized_pages))
        scanned_doc = bool(ocr_pages) or any(p.is_scanned for p in normalized_pages)

        return NormalizedDocument(
            filename=filename,
            file_path=str(path),
            sha256=sha256,
            file_size_bytes=file_size,
            total_pages=len(pages_meta),
            pages=normalized_pages,
            full_text=full_text,
            is_scanned=scanned_doc,
            ocr_confidence=round(avg_conf, 3),
            ocr_incomplete=ocr_incomplete,
            read_incomplete=not bool(full_text.strip()),
            warnings=warnings,
            ocr_pages=ocr_pages,
        )

    def _inspect_pdf_fitz(self, path: Path, render_dir: Path, dpi: int = 165) -> List[Dict[str, Any]]:
        pages_meta: List[Dict[str, Any]] = []
        zoom = dpi / 72.0
        with fitz.open(str(path)) as doc:
            for idx in range(min(len(doc), self.max_pages)):
                page = doc[idx]
                pno = idx + 1
                rect = page.rect
                pw = max(1.0, float(rect.width))
                ph = max(1.0, float(rect.height))
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                out_png = render_dir / f"page_{pno}.png"
                pix.save(str(out_png))
                txt = page.get_text("text") or ""
                words = []
                for x0, y0, x1, y1, wtxt, *_ in page.get_text("words") or []:
                    token = str(wtxt or "").strip()
                    if not token:
                        continue
                    words.append({
                        "text": token,
                        "x": round(max(0.0, min(1.0, x0 / pw)), 4),
                        "y": round(max(0.0, min(1.0, y0 / ph)), 4),
                        "w": round(max(0.001, min(1.0, (x1 - x0) / pw)), 4),
                        "h": round(max(0.001, min(1.0, (y1 - y0) / ph)), 4),
                    })
                pages_meta.append({
                    "pageNo": pno,
                    "widthPx": int(pix.width),
                    "heightPx": int(pix.height),
                    "text": txt,
                    "hasEmbeddedText": bool(txt.strip()),
                    "words": words,
                })
        return pages_meta

    def _ocr_with_orientation(self, rgb_img: Image.Image, png_path: Path) -> Tuple[str, float, List[WordBox], int, int, Optional[str]]:
        """Run fast orientation detection across 0/90/180/270 if needed, then high-res OCR on upright page."""
        def run_pass(img_obj: Image.Image, target_max_dim: int) -> Tuple[str, float, List[WordBox], int, int, Optional[str]]:
            w_px, h_px = img_obj.size
            cur_max = max(w_px, h_px)
            if cur_max < target_max_dim:
                scale = max(1.0, min(3.0, target_max_dim / max(1, cur_max)))
                ocr_img = img_obj.resize((int(w_px * scale), int(h_px * scale)), Image.Resampling.LANCZOS)
            else:
                ocr_img = img_obj
            ow, oh = ocr_img.size
            with tempfile.NamedTemporaryFile(suffix=".png") as tf:
                gray = ImageOps.autocontrast(ocr_img.convert("L"), cutoff=1)
                if ow > w_px:
                    gray = gray.filter(ImageFilter.SHARPEN)
                gray.save(tf.name, format="PNG", dpi=(300, 300))
                txt, conf, wboxes, err = self._run_tesseract_tsv(Path(tf.name), ow, oh)
                horiz = sum(1 for wb in wboxes if wb.w * ow > wb.h * oh * 1.15 and wb.confidence >= 0.4)
                return txt, conf, wboxes, horiz, len(wboxes), err

        best_deg = 0
        best = run_pass(rgb_img, target_max_dim=1400)
        txt0, conf0, _, horiz0, _, _ = best
        # Probe other angles quickly at ~1400px if upright look is weak or sideways
        if not txt0 or conf0 < 0.65 or horiz0 < 30:
            best_score = (horiz0 * conf0) if txt0 else 0.0
            for deg in (90, 180, 270):
                rot = rgb_img.rotate(deg, expand=True)
                cand = run_pass(rot, target_max_dim=1400)
                c_score = (cand[3] * cand[1]) if cand[0] else 0.0
                if c_score > best_score:
                    best_score = c_score
                    best = cand
                    best_deg = deg

        final_img = rgb_img if best_deg == 0 else rgb_img.rotate(best_deg, expand=True)
        # If the source photo is small/compressed (<1800px), re-run one crisp 3x upscaled OCR pass on the upright winner
        if max(final_img.size) < 1800:
            best = run_pass(final_img, target_max_dim=2800)

        final_w, final_h = final_img.size
        final_img.save(png_path, format="PNG", dpi=(200, 200))
        return best[0], best[1], best[2], final_w, final_h, best[5]

    def _normalize_image(
        self,
        path: Path,
        filename: str,
        sha256: str,
        file_size: int,
        render_dir: Path,
        asset_prefix: str,
    ) -> NormalizedDocument:
        png_path = render_dir / "page_1.png"
        warnings: List[str] = []

        src_to_open = path
        tmp_heic: Optional[Path] = None
        if path.suffix.lower() in {".heic", ".heif"}:
            # Try opening via pillow_heif first; fall back to macOS sips if needed
            try:
                with Image.open(path) as test_img:
                    test_img.verify()
            except Exception:
                sips = shutil.which("sips")
                if sips:
                    tmp_heic = render_dir / "_heic_conv.png"
                    subprocess.run([sips, "-s", "format", "png", str(path), "--out", str(tmp_heic)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20.0)
                    if tmp_heic.exists():
                        src_to_open = tmp_heic

        try:
            with Image.open(src_to_open) as raw_img:
                upright = ImageOps.exif_transpose(raw_img).convert("RGB")
                upright.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
                rgb = upright.copy()
        except Exception as exc:
            return NormalizedDocument(
                filename=filename,
                file_path=str(path),
                sha256=sha256,
                file_size_bytes=file_size,
                doc_kind="UNKNOWN_UNREADABLE",
                warnings=[f"Could not decode image ({type(exc).__name__}). Convert HEIC to JPG/PNG/PDF if running on Linux."],
                read_incomplete=True,
            )
        finally:
            if tmp_heic and tmp_heic.exists():
                try:
                    tmp_heic.unlink()
                except OSError:
                    pass

        ocr_cache = self._read_ocr_cache(sha256)
        cached = ocr_cache.get(1)
        if cached and cached.get("text") and png_path.exists():
            text = cached["text"]
            conf = float(cached.get("confidence", 0.80))
            words = [WordBox(**w) for w in (cached.get("words") or [])]
            with Image.open(png_path) as pim:
                width_px, height_px = pim.size
        else:
            text, conf, words, width_px, height_px, err = self._ocr_with_orientation(rgb, png_path)
            if err:
                warnings.append(err)
            if text:
                self._write_ocr_cache(sha256, {
                    1: {"text": text, "confidence": conf, "words": [w.to_dict() for w in words]}
                })

        image_url = f"{asset_prefix}/renders/{sha256}/page_1.png" if asset_prefix else f"/api/renders/{sha256}/page_1.png"
        page = NormalizedPage(
            page_no=1,
            text=text,
            raw_text=text,
            kind="OCR_TEXT" if text else "SCANNED_IMAGE",
            confidence=conf if text else 0.35,
            is_scanned=True,
            ocr_used=bool(text),
            char_count=len(text),
            width_px=width_px,
            height_px=height_px,
            image_path=str(png_path),
            image_url=image_url,
            words=words,
        )
        return NormalizedDocument(
            filename=filename,
            file_path=str(path),
            sha256=sha256,
            file_size_bytes=file_size,
            doc_kind="SCANNED_INVOICE",
            total_pages=1,
            pages=[page],
            full_text=f"--- PAGE 1 ---\n{text}" if text else "",
            is_scanned=True,
            ocr_confidence=page.confidence,
            ocr_incomplete=not bool(text),
            read_incomplete=not bool(text),
            warnings=warnings,
            ocr_pages=[1] if text else [],
        )
