#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "[ERROR] Jangan jalankan skrip ini sebagai root." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PREFIX_DIR="${PREFIX:-/data/data/com.termux/files/usr}"
SERVICE_ROOT="${PREFIX_DIR}/var/service"
USERBOT_SVC="${SERVICE_ROOT}/userbot"

install_service() {
    mkdir -p "${USERBOT_SVC}/log"
    cat > "${USERBOT_SVC}/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
cd "${PROJECT_DIR}" || exit 1
if [ -x "${PROJECT_DIR}/.venv/bin/python" ]; then
    exec "${PROJECT_DIR}/.venv/bin/python" -m bot
else
    exec python -m bot
fi
EOF
    cat > "${USERBOT_SVC}/log/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
exec svlogd -tt ./main
EOF
    chmod +x "${USERBOT_SVC}/run" "${USERBOT_SVC}/log/run"

    mkdir -p "${HOME}/.termux/boot"
    ln -sf "${SCRIPT_DIR}/start.sh" "${HOME}/.termux/boot/start-userbot.sh"
    chmod +x "${SCRIPT_DIR}/start.sh"

    echo "[OK] Service runit terpasang di ${USERBOT_SVC}"
    echo "[OK] Boot script terhubung di ${HOME}/.termux/boot/start-userbot.sh"
    echo "Catatan: buka ulang Termux agar termux-services aktif, lalu jalankan: sv up userbot"
}

if [ "${1:-}" = "--install-service" ]; then
    install_service
    exit 0
fi

# Bagian ini dijalankan oleh Termux:Boot saat HP menyala
if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
fi

# Tunggu sebentar agar storage & jaringan Wi-Fi siap setelah reboot
sleep 15

# Aktifkan runsvdir (termux-services) bila belum berjalan
if [ -d "${USERBOT_SVC}" ] && command -v runsvdir >/dev/null 2>&1; then
    if ! pgrep -f "runsvdir -P ${SERVICE_ROOT}" >/dev/null 2>&1; then
        nohup runsvdir -P "${SERVICE_ROOT}" >/dev/null 2>&1 &
        sleep 2
    fi
    if command -v sv >/dev/null 2>&1; then
        sv up userbot || true
    fi
else
    # Fallback jika termux-services belum dikonfigurasi
    cd "${PROJECT_DIR}"
    if [ -x "${PROJECT_DIR}/.venv/bin/python" ]; then
        nohup "${PROJECT_DIR}/.venv/bin/python" -m bot >/dev/null 2>&1 &
    else
        nohup python -m bot >/dev/null 2>&1 &
    fi
fi
