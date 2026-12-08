#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "[ERROR] Jangan jalankan skrip ini sebagai root." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_DIR}"

echo "[1/5] Memperbarui paket Termux..."
pkg update -y && pkg upgrade -y

echo "[2/5] Memasang dependensi sistem Termux (tanpa compile berat)..."
pkg install -y python ffmpeg aria2 cloudflared termux-services termux-api

if [ ! -d "${HOME}/storage" ]; then
    echo "[INFO] Menjalankan termux-setup-storage agar akses penyimpanan/SD card aktif..."
    termux-setup-storage || true
fi

echo "[3/5] Menyiapkan Python virtual environment (.venv)..."
if [ ! -d ".venv" ]; then
    python -m venv .venv
fi
# shellcheck source=/dev/null
source .venv/bin/activate
python -m pip install --upgrade pip wheel

echo "[4/5] Memasang dependensi Python..."
# AIOHTTP_NO_EXTENSIONS=1 menghindari compile C extension berat bila clang tidak terpasang
if ! pip install --prefer-binary -r requirements.txt; then
    echo "[INFO] Mencoba ulang instalasi aiohttp mode pure-Python (AIOHTTP_NO_EXTENSIONS=1)..."
    AIOHTTP_NO_EXTENSIONS=1 pip install -r requirements.txt
fi

echo "[5/5] Menyiapkan konfigurasi awal..."
if [ ! -f ".env" ]; then
    cp .env.example .env
    chmod 600 .env
    echo "[INFO] File .env dibuat dari .env.example. Silakan isi API_ID dan API_HASH."
fi

echo ""
echo "Instalasi selesai!"
echo "Langkah berikutnya:"
echo "  1. Edit .env (isi API_ID, API_HASH, DOWNLOAD_DIR)."
echo "  2. Jalankan bot untuk login pertama kali: source .venv/bin/activate && python -m bot"
