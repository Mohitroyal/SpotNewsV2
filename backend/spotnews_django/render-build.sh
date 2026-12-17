#!/usr/bin/env bash
# exit on error
set -o errexit

pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
export PLAYWRIGHT_BROWSERS_PATH=$PWD/pw-browsers
playwright install chromium
playwright install-deps chromium || true
python manage.py collectstatic --no-input
