# Userbot Telegram Mirror (Termux Android)

Userbot Telegram pribadi berbasis Python `asyncio` + Telethon yang berjalan 24/7 di Android (Termux non-root).

## Fitur & Status Tahap
- [x] **Tahap 1 — Fondasi**: Konfigurasi `.env`, login Telethon, filter `OWNER_ID`, rotasi log, `.help`, `.ping`, `.sys`, dan `scripts/install_termux.sh`.
- [x] **Tahap 2 — YouTube**: Antrian tugas, progress bar throttled (maks 1x/5 detik), `.yt`, `.ytaudio`, `.status`, `.cancel`, upload video dengan atribut streaming.
- [x] **Tahap 3 — Mirror**: Daemon `aria2c`, `.mirror`, `.ls`, `.del`, split file besar, cek `MIN_FREE_GB`.
- [x] **Tahap 4 — Direct Link**: File server `aiohttp` (`Range`), token per file, TTL, `.link`, panduan Cloudflare Tunnel.
- [x] **Tahap 5 — Ketahanan 24/7**: Autostart `Termux:Boot`, service `runit`, pemulihan tugas terputus saat startup.

## Instalasi Awal di Termux
1. Salin folder `userbot/` ke penyimpanan internal Termux (mis. `~/userbot`).
2. Jalankan skrip instalasi:
   ```bash
   cd ~/userbot
   chmod +x scripts/install_termux.sh
   ./scripts/install_termux.sh
   ```
3. Edit `.env` dan isi `API_ID` serta `API_HASH` dari https://my.telegram.org. Sesuaikan `DOWNLOAD_DIR` (mis. `~/storage/external-1/dl` untuk microSD).

## Uji Manual Tahap 1
1. Jalankan userbot dari direktori `userbot/`:
   ```bash
   source .venv/bin/activate
   python -m bot
   ```
2. Masukkan nomor HP dan kode OTP Telegram saat login pertama kali. Pastikan file session terbuat di `DATA_DIR` (default `~/.userbot/userbot.session`).
3. Dari akun pemilik (mis. di **Saved Messages**), kirim:
   - `.help` → pesan berubah menjadi daftar perintah.
   - `.ping` → pesan berubah menjadi `Pong! <angka> ms`.
   - `.sys` → pesan menampilkan uptime, sisa storage internal & SD card, RAM + Bot RSS, dan baterai (jika Termux:API terpasang).
4. Dari akun Telegram **lain**, kirim `.ping` ke akun userbot → pastikan tidak ada balasan atau edit apa pun (diabaikan).
5. Periksa `~/.userbot/userbot.log` → pastikan tidak ada `API_HASH` atau session string di log.

## Uji Manual Tahap 2
1. Kirim `.yt <url_video_720p_sekitar_10_menit>` di Saved Messages:
   - Pesan berubah menunjukkan progress (nama file, %, ukuran, kecepatan, ETA) dan terupdate maksimal setiap 5 detik.
   - Setelah selesai, video ter-upload dan dapat langsung diputar (streamable) di Telegram dengan durasi dan resolusi yang sesuai.
   - Pastikan log/proses tidak melakukan encode ulang video (`ffmpeg` hanya remux `-c copy`).
2. Kirim `.yt <url_playlist>` → bot menolak dengan pesan bahwa playlist di luar cakupan.
3. Kirim `.ytaudio <url>` → audio ter-upload apa adanya (`m4a`/`opus`). Kirim `.ytaudio <url> mp3` → ter-upload sebagai `.mp3`.
4. Kirim beberapa tugas sekaligus (> `MAX_CONCURRENT`), lalu kirim `.status` → tugas aktif dan yang mengantri tampil beserta progress-nya.
5. Kirim `.cancel <id>` pada tugas yang sedang berjalan → download berhenti seketika dan file parsial di `~/.userbot/tmp/<id>` hilang.

## Uji Manual Tahap 3
1. Pastikan `DOWNLOAD_DIR` mengarah ke microSD (mis. `~/storage/external-1/dl`) dan masih memiliki ruang >= `MIN_FREE_GB`.
2. Kirim `.mirror <direct_link_file_3GB>`:
   - `aria2c` otomatis berjalan lokal (`127.0.0.1:6800`) dengan `--file-allocation=none`.
   - File terdownload ke SD card, dipecah menjadi `.part001`, `.part002` di `~/.userbot/tmp/<id>` jika > `UPLOAD_LIMIT_MB`, lalu ter-upload ke Telegram.
3. Kirim `.mirror <magnet_link>` atau reply pesan file `.torrent` dengan `.mirror` → file terdownload tanpa seeding setelah selesai (`--seed-time=0`).
4. Uji penyimpanan:
   - Kirim `.ls` → daftar file di `DOWNLOAD_DIR` beserta ukuran dan sisa ruang tampil.
   - Kirim `.del <nama_file>` atau `.del all` → file terhapus (path traversal seperti `../` ditolak).
   - Set `MIN_FREE_GB` lebih besar dari sisa ruang lalu kirim `.mirror <url>` → download langsung ditolak.

## Setup Cloudflare Tunnel (untuk Direct Link di Balik CGNAT)
### Opsi A: Quick Tunnel (cepat, URL acak tiap restart)
```bash
cloudflared tunnel --url http://127.0.0.1:8080
```
Salin URL `https://xxxx.trycloudflare.com` ke `PUBLIC_BASE_URL` di `.env`, lalu restart bot.

### Opsi B: Named Tunnel (domain tetap, disarankan untuk 24/7)
1. Login Cloudflare: `cloudflared tunnel login`
2. Buat tunnel: `cloudflared tunnel create userbot-dl`
3. Arahkan DNS: `cloudflared tunnel route dns userbot-dl dl.domainkamu.com`
4. Buat `~/.cloudflared/config.yml`:
   ```yaml
   tunnel: <TUNNEL_UUID>
   credentials-file: /data/data/com.termux/files/home/.cloudflared/<TUNNEL_UUID>.json
   ingress:
     - hostname: dl.domainkamu.com
       service: http://127.0.0.1:8080
     - service: http_status:404
   ```
5. Set `PUBLIC_BASE_URL=https://dl.domainkamu.com` di `.env`.
6. Jalankan tunnel: `cloudflared tunnel run userbot-dl`.

## Uji Manual Tahap 4
1. Pastikan file server dan `cloudflared` berjalan, serta `PUBLIC_BASE_URL` sudah diisi di `.env`.
2. Kirim `.link <url>` (atau `.link <nama_file_yang_ada>`). Bot mengembalikan URL berbentuk `https://.../token/nama-file` tanpa upload ke Telegram.
3. Dari jaringan lain (mis. data seluler), uji download dan resume:
   ```bash
   curl -I "https://dl.domainkamu.com/<token>/<nama-file>"
   curl -C - -O "https://dl.domainkamu.com/<token>/<nama-file>"
   ```
   Pastikan server merespons `Accept-Ranges: bytes` dan `206 Partial Content` saat resume.
4. Ubah satu karakter pada `<token>` atau akses `/` → pastikan HTTP status yang kembali adalah `404`.

## Setup Autostart 24/7 (Termux:Boot + termux-services)
1. Pastikan aplikasi **Termux:Boot** (F-Droid) sudah terpasang dan dibuka minimal sekali, serta optimasi baterai Android untuk **Termux** dan **Termux:Boot** diatur ke **Unrestricted / Tidak dibatasi**.
2. Daftarkan service `runit` dan skrip boot (non-root):
   ```bash
   cd ~/userbot
   chmod +x scripts/start.sh
   ./scripts/start.sh --install-service
   ```
3. Tutup penuh lalu buka ulang Termux agar `termux-services` aktif, kemudian jalankan:
   ```bash
   sv up userbot
   sv status userbot
   ```
   (Opsional) Jika memakai Named Cloudflare Tunnel 24/7, buat juga service `runit` terpisah untuk `cloudflared tunnel run userbot-dl`.

## Uji Manual Tahap 5
1. Mulai download besar dengan `.mirror <url>`, lalu hentikan paksa proses bot (`kill -9` atau tutup Termux).
2. Jalankan ulang bot:
   - Cek `~/.userbot/userbot.log` → tercatat pembersihan tugas terputus.
   - Cek `~/.userbot/tmp/` dan `DOWNLOAD_DIR` → file parsial tugas yang terputus sudah bersih, sedangkan file lama yang sudah selesai tetap aman.
3. Reboot HP Android tanpa membuka Termux secara manual:
   - Tunggu ~30 detik setelah HP menyala.
   - Kirim `.ping` dan `.sys` ke Saved Messages dari HP/PC lain → bot merespons normal dan siap berjalan 24/7.

## Perintah Tambahan (`.sys`, `.speedtest`, `.logs`, `.restart`)
- `.sys` — Menampilkan uptime, versi Python/arsitektur, CPU & load average, storage tergabung, RAM + Bot RSS, baterai (+ suhu bila Termux:API ada), dan status layanan (`tugas`, `aria2`, `FileServer`).
- `.speedtest` — Mengukur latensi, download (10 MB), dan upload (2 MB) via Cloudflare Speedtest tanpa dependensi tambahan.
- `.logs [jumlah]` — Membaca hingga 50 baris terakhir dari `DATA_DIR/userbot.log` (default 20 baris).
- `.restart` — Menutup koneksi secara bersih lalu memulai ulang proses bot.
