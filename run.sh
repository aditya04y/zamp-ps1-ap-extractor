#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

if [[ ! -x "$ROOT/bin/pdf_helper" ]]; then
  echo "Compiling macOS PDFKit helper..."
  swiftc -O "$ROOT/bin/pdf_helper.swift" -o "$ROOT/bin/pdf_helper"
fi

if [[ ! -f "$ROOT/sample_data/invoices/INV-2026-8841_Apex_Cloud_Clean.pdf" ]]; then
  echo "Generating realistic invoice PDFs..."
  python3 "$ROOT/scripts/generate_samples.py"
fi

PORT="${PORT:-8088}"
echo "Starting Zamp PS-1 AP Invoice Decision Engine on http://127.0.0.1:${PORT}"
exec python3 -m uvicorn app.server:app --host 127.0.0.1 --port "$PORT"
