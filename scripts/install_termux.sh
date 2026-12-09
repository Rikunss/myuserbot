#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "[ERROR] Run this script as a regular user." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_DIR}"

echo "[1/5] Updating Termux packages..."
pkg update -y && pkg upgrade -y

echo "[2/5] Installing prebuilt Termux system dependencies..."
pkg install -y python ffmpeg aria2 cloudflared termux-services termux-api

if [ ! -d "${HOME}/storage" ]; then
    echo "[INFO] Running termux-setup-storage to enable access to device storage and SD cards..."
    termux-setup-storage || true
fi

echo "[3/5] Setting up the Python virtual environment (.venv)..."
if [ ! -d ".venv" ]; then
    python -m venv .venv
fi
# shellcheck source=/dev/null
source .venv/bin/activate
python -m pip install --upgrade pip wheel

echo "[4/5] Installing Python dependencies..."
# AIOHTTP_NO_EXTENSIONS=1 skips the C extension build on devices without clang.
if ! pip install --prefer-binary -r requirements.txt; then
    echo "[INFO] Retrying with pure-Python aiohttp (AIOHTTP_NO_EXTENSIONS=1)..."
    AIOHTTP_NO_EXTENSIONS=1 pip install -r requirements.txt
fi

echo "[5/5] Setting up the initial configuration..."
if [ ! -f ".env" ]; then
    cp .env.example .env
    chmod 600 .env
    echo "[INFO] Created .env from .env.example. Fill in API_ID and API_HASH."
fi

echo ""
echo "Installation complete!"
echo "  1. Set API_ID, API_HASH, and DOWNLOAD_DIR in .env."
echo "  2. Sign in for the first time by running source .venv/bin/activate && python -m bot"
