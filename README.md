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
3. Kirim `.mirror <magnet_link>` dan tunggu daftar folder. Buka folder dengan `.files <id> folder <nomor>` dan tambahkan nomor halaman di akhir untuk melihat halaman lain. `.files <id> 2` membuka halaman kedua folder utama. Pilih file dengan `.select <id> 1,3-5` atau pilih semuanya dengan `.select <id> all`. aria2 mulai mengunduh setelah pilihan diterima. Gunakan `.cancel <id>` untuk membatalkan saat menunggu pilihan. Jika `AUTO_DELETE=false`, hasil disimpan di `DOWNLOAD_DIR/mirror-<id>`.
   - Balas pesan berisi file `.torrent` dengan `.mirror` untuk mengunduhnya. Torrent berhenti seeding setelah selesai (`--seed-time=0`).
4. Uji penyimpanan:
   - Kirim `.ls` → daftar file di `DOWNLOAD_DIR` beserta ukuran dan sisa ruang tampil.
   - Kirim `.del <nama_file>` atau `.del all` → file terhapus (path traversal seperti `../` ditolak).
   - Set `MIN_FREE_GB` lebih besar dari sisa ruang lalu kirim `.mirror <url>` → download langsung ditolak.

## Tombol navigasi magnet

Daftar folder dan tombol muncul sebagai balasan di chat tempat `.mirror <magnet_link>` diketik. Jika belum punya bot pendamping, buat lewat `/newbot` di `@BotFather`. Isi `MAGNET_MENU_BOT_TOKEN` di `.env` dengan token bot pendamping.

Aktifkan mode inline sekali lewat `/setinline` di `@BotFather`, pilih bot pendamping, lalu kirim teks petunjuk seperti `Pilih file magnet`. Mulai ulang userbot dari Termux, misalnya dengan `sv restart userbot` jika memakai `termux-services`.

Hanya pemilik userbot yang bisa memakai tombol. Tekan nama folder untuk membuka isinya. Pakai **⬅️** dan **➡️** untuk pindah halaman dan **⬆️ Folder atas** untuk kembali. Ketuk file untuk menandai pilihan, lalu tekan **Unduh pilihan**. Di chat yang membatasi pesan inline, daftar teks muncul dengan petunjuk `.files` dan `.select`.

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

## Perintah Tambahan (`.sys`, `.speedtest`, `.logs`, `.restart`, `.history`, `.retry`)
- `.sys` — Menampilkan uptime, versi Python/arsitektur, CPU & load average, storage tergabung, RAM + Bot RSS, baterai (+ suhu bila Termux:API ada), dan status layanan (`tugas`, `aria2`, `FileServer`).
- `.speedtest` — Mengukur latensi, download (10 MB), dan upload (2 MB) via Cloudflare Speedtest tanpa dependensi tambahan.
- `.logs [jumlah]` — Membaca hingga 50 baris terakhir dari `DATA_DIR/userbot.log` (default 20 baris).
- `.restart` — Menutup koneksi secara bersih lalu memulai ulang proses bot.
- `.history [jumlah]` — Menampilkan riwayat tugas terbaru dari tabel `tasks` di `state.db` (id, jenis, status, waktu, sumber, dan pesan error bila gagal; default 10 baris).
- `.retry <id>` — Menjalankan ulang tugas berstatus `gagal` atau `dibatalkan` memakai sumber yang tersimpan di kolom `retry_cmd`.
- Pembersihan riwayat — Baris `tasks` yang sudah selesai (`selesai`/`gagal`/`dibatalkan`) dihapus otomatis setelah `HISTORY_KEEP_DAYS` hari (default 30, isi `0` untuk menyimpan semua). Pembersihan berjalan saat startup dan paling sering sekali per jam.

## Pencarian file, direct link, dan unduhan

- `.ls [kata kunci] [--sort name|size|date] [--page N]` menampilkan 10 file atau folder per halaman. Pencarian nama mengabaikan huruf besar dan kecil. Urutan bawaan berdasarkan nama, `size` menampilkan yang terbesar dulu, dan `date` yang terakhir diubah. Misalnya, `.ls film --sort size --page 2` membuka halaman kedua hasil pencarian `film`.
- `.link <url|nama file> [--ttl durasi]` membuat direct link dengan masa berlaku seperti `30m`, `2h`, atau `1d`. Pakai `.link "video liburan.mp4" --ttl 2h` untuk file lokal, atau balas pesan berisi `.torrent` dengan `.link --ttl 1d`. Masa berlaku bawaan mengikuti `LINK_TTL_HOURS`.
- `.links [halaman]` menampilkan direct link aktif, ID, dan masa berlakunya. Pakai `.unlink <id>` dengan ID dari daftar untuk mencabut akses melalui link itu.
- `.info <url>` menampilkan judul, durasi, dan resolusi video sebelum unduhan. Thumbnail tampil sebagai foto balasan jika gambar dari sumber bisa dibaca Telegram. Pakai URL satu video, misalnya `.info https://youtu.be/aqz-KE-bpKQ`.
- `.batch` memasukkan beberapa URL ke antrean. Kirim satu URL per baris, maksimal 10 baris selain baris kosong. URL duplikat dan yang tidak valid dilewati. URL YouTube diproses lewat yt-dlp, sedangkan HTTP(S) lain dan magnet lewat aria2. Tiap tugas punya ID dan progres sendiri serta bisa dikelola dengan `.status`, `.cancel`, dan `.retry`.

Kirim contoh berikut dalam satu pesan Telegram.

```text
.batch
https://youtu.be/aqz-KE-bpKQ
https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf
```

## Video YouTube khusus member

Jalankan `.cookie` di Saved Messages milik akun Telegram yang menjalankan userbot. Pakai cookie akun YouTube yang berlangganan ke channel.

- Untuk teks cookie, kirim `.cookie NAMA=nilai; LAIN=nilai`. Awalan `Cookie:` boleh disertakan.
- Untuk file Netscape, unggah dokumen cookie ke Saved Messages lalu balas dokumen itu dengan `.cookie`. Ukuran file maksimal 64 KiB.

Bot mengganti teks perintah dengan status penyimpanan dan menyimpan cookie di `DATA_DIR/youtube-cookies.txt`. Cookie baru dipakai pada permintaan berikutnya tanpa restart. Cek akses dengan `.info <url-video>`, lalu unduh dengan `.yt <url-video>` atau `.ytaudio <url-video>`. Cookie juga dipakai untuk URL YouTube dalam `.batch` dan `.link`, termasuk saat tugas dijalankan ulang dengan `.retry`.

Jika sesi akun kedaluwarsa, kirim `.cookie` dengan cookie yang baru.

`YTDLP_COOKIES_FILE` di `.env` tetap bisa menunjuk ke file Netscape lokal sebagai cadangan jika file dari `.cookie` belum tersedia. Simpan file lokal di luar `DOWNLOAD_DIR` dengan izin `600` dan mulai ulang proses bot dari Termux setelah mengubah lokasi di `.env`.
