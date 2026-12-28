#!/usr/bin/env bash
# Starts the Midway of Madness shop suggestion overlay on Linux.
# Needs: python3 with tkinter, and tesseract (package tesseract-ocr, or tesseract on Arch/Fedora).
set -e
cd "$(dirname "$0")"
if ! command -v tesseract >/dev/null; then
  echo "Tesseract is missing. Install it first, for example:"
  echo "  sudo apt install tesseract-ocr python3-tk     (Debian/Ubuntu)"
  echo "  sudo pacman -S tesseract tesseract-data-eng tk (Arch)"
  echo "  sudo dnf install tesseract python3-tkinter     (Fedora)"
  exit 1
fi
if [ ! -d .venv ]; then
  echo "First run: installing what the overlay needs and downloading data..."
  python3 -m venv --system-site-packages .venv
  .venv/bin/pip install -q -r requirements.txt
fi
.venv/bin/python -c "import lightgbm" 2>/dev/null || .venv/bin/pip install -q -r requirements.txt
[ -f data/base.json ] || .venv/bin/python setup_data.py
exec .venv/bin/python app.py "$@"
