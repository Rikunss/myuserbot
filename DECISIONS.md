# Catatan Keputusan Teknis (`DECISIONS.md`)

Dokumen ini mencatat keputusan implementasi yang tidak dirinci secara eksplisit di PRD, dengan mengutamakan kesederhanaan, konsumsi RAM rendah (< 300 MB), dan kompatibilitas penuh di Termux Android (tanpa root).

## Tahap 1: Fondasi
1. **Struktur direktori proyek di `userbot/`**:
   Semua modul diletakkan di bawah `userbot/bot/` dan skrip di `userbot/scripts/` sesuai diagram arsitektur di PRD.
2. **Proteksi non-root & redaksi secret di log**:
   - `ensure_not_root()` memeriksa `os.geteuid() == 0` pada POSIX dan menolak berjalan sebagai root.
   - `RotatingFileHandler` (5 MB x 3 backup) memakai filter `_SecretRedactingFilter` agar `API_HASH` dan `ARIA2_RPC_SECRET` tidak pernah tercetak ke log meskipun muncul dalam pesan error.
3. **`cryptg` bersifat opsional di `requirements.txt`**:
   `cryptg` tidak dipasang otomatis di `install_termux.sh` karena sering memerlukan compiler Rust/C di perangkat ARM Termux. `telethon` berjalan penuh dengan `pyaes` pure-Python.
4. **Instalasi `aiohttp` di Termux tanpa compile berat**:
   `install_termux.sh` mencoba `pip install --prefer-binary`, dan otomatis fallback ke `AIOHTTP_NO_EXTENSIONS=1` jika tidak ada wheel/compiler.
5. **Info sistem `.sys` lintas platform & Termux:API**:
   - Pembacaan RAM membaca `/proc/meminfo` (`MemTotal`, `MemAvailable`) dan `/proc/self/status` (`VmRSS`) secara langsung tanpa dependensi pihak ketiga (`psutil` tidak dipakai agar tidak ada compile native).
   - Info baterai memanggil `termux-battery-status` via `asyncio.create_subprocess_exec` jika biner tersedia, dan menampilkan status fallback yang jelas bila Termux:API belum terpasang.
6. **Penyimpanan `ARIA2_RPC_SECRET` otomatis**:
   Jika `ARIA2_RPC_SECRET` kosong di `.env`, secret acak dibuat sekali dan disimpan di `DATA_DIR/aria2.secret` (`chmod 600`) sehingga tidak ada secret hardcode di repositori.

## Tahap 2: YouTube & Antrian
7. **`yt-dlp` dijalankan via `asyncio.create_subprocess_exec`**:
   Dipilih daripada memanggil library `yt_dlp.YoutubeDL.download()` di thread terpisah agar tetap 100% pure-asyncio (sesuai larangan threading), konsumsi RAM terisolasi, dan proses download bisa langsung dihentikan (`SIGTERM`/`SIGKILL`) saat `.cancel`.
8. **Pemisahan temp internal (`DATA_DIR/tmp/<task_id>`) dan output (`DOWNLOAD_DIR`)**:
   `yt-dlp` memakai `--paths temp:<DATA_DIR>/tmp/<task_id>` dan `--paths home:<DOWNLOAD_DIR>` sehingga file `.part`/stream sementara selalu berada di storage internal, lalu hasil akhir dipindahkan ke `DOWNLOAD_DIR` (SD card). Saat `.cancel`, seluruh folder temp tugas dihapus bersih.
9. **Selektor format tanpa re-encoding video**:
   `.yt` memakai `--merge-output-format mp4/mkv` dengan prioritas `avc1+mp4a` / `mp4+m4a` hingga resolusi maksimal (default `720p`) tanpa pernah memakai `--recode-video`. `.ytaudio` memakai `bestaudio` tanpa konversi kecuali user menuliskan `mp3`.
10. **Penolakan playlist sebelum download**:
    URL dicek secara pola (`/playlist`, `/@`, `/channel/`, parameter `list=` tanpa `v=`) dan diperiksa lewat `yt-dlp --flat-playlist --dump-single-json --no-playlist`.
11. **Database antrian di SQLite (`DATA_DIR/state.db`)**:
    Status tugas (`antri`, `download`, `proses`, `upload`, `selesai`, `gagal`, `dibatalkan`) disimpan di SQLite standar Python agar ringan dan langsung mendukung pemulihan tugas terputus saat startup.

## Tahap 3: Mirror, Storage, dan Pemecahan File
12. **Pemecahan file besar berbasis byte chunk (`.part001`, `.part002`, ...)**:
    File yang melebihi `UPLOAD_LIMIT_MB` dipecah per chunk menggunakan I/O buffer 4 MB (dengan `await asyncio.sleep(0)` antar chunk agar event loop tetap responsif tanpa threading). Untuk batas >= 100 MB dipakai margin 95% (`1900 MiB` untuk `2000`, `3800 MiB` untuk `4000`) agar selalu aman di bawah batas biner maupun desimal Telegram dan berlaku seragam untuk semua jenis file (`.iso`, `.zip`, `.mkv`, dll.) tanpa encode ulang.
13. **Manajemen daemon `aria2c`**:
    Bot mencoba terhubung ke RPC `127.0.0.1:<ARIA2_RPC_PORT>`. Jika belum berjalan dan biner `aria2c` tersedia, bot menyalakannya otomatis menggunakan `scripts/aria2.conf`, `--file-allocation=none`, `--seed-time=0`, `--rpc-listen-all=false`, dan secret lokal.
14. **Pengecekan ruang bebas (`MIN_FREE_GB`)**:
    Sebelum memulai `.yt`, `.ytaudio`, atau `.mirror`, ruang bebas di `DOWNLOAD_DIR` diperiksa terlebih dahulu dan ditolak dengan pesan jelas bila kurang dari `MIN_FREE_GB`.

## Tahap 4: Direct Link & File Server
15. **Token link disimpan di SQLite (`file_links` di `state.db`)**:
    Menyimpan token per file + `expires_at` di SQLite memastikan direct link yang sudah dibagikan tetap valid meski bot restart (selama belum melewati `LINK_TTL_HOURS`).
16. **Streaming `aiohttp` hemat RAM (chunk 256 KB)**:
    `FileServer` hanya listen di `127.0.0.1:HTTP_PORT`, menyajikan file lewat `StreamResponse` per 256 KB, mendukung `GET`/`HEAD` dan `Range` (`206 Partial Content` / `416`), serta membalas `404` untuk token salah, kedaluwarsa, direktori root, atau path traversal.
17. **Routing `.link <url>`**:
    Jika argumen bukan URL dan cocok dengan file di `DOWNLOAD_DIR`, link langsung dibuat tanpa download ulang. Jika argumen adalah URL YouTube, dipakai `yt-dlp`; jika URL HTTP/magnet atau reply `.torrent`, dipakai `aria2`. File hasil `.link` tidak dihapus otomatis.

## Tahap 5: Ketahanan 24/7 & Pemulihan
18. **Pemulihan tugas terputus lewat `partial_paths` di SQLite**:
    Setiap tugas menyimpan `temp_dir` dan daftar `partial_paths` (termasuk kontrol `.aria2` atau fragmen di `DOWNLOAD_DIR`) ke `state.db`. Saat startup, `TaskQueue.recover_interrupted()` menandai tugas `antri`/`download`/`proses`/`upload` yang tertinggal menjadi `gagal` dan menghapus file parsialnya tanpa menyentuh file yang sudah selesai.
19. **Auto-reconnect Telethon & `termux-services` (`runit`) + `Termux:Boot`**:
    `TelegramClient` memakai `connection_retries=-1, retry_delay=5` agar tahan putus-nyambung Wi-Fi 2.4 GHz. `scripts/start.sh` menyediakan `--install-service` untuk mendaftarkan service `runit` (`userbot`) dan menautkannya ke `~/.termux/boot/`, lengkap dengan `termux-wake-lock`.




## Tambahan Operasional (`.sys`, `.speedtest`, `.logs`, `.restart`)
20. **Penyajian storage gabungan di `.sys`**:
    Jika `DATA_DIR` dan `DOWNLOAD_DIR` berada pada perangkat/partisi yang sama (`st_dev` sama), `.sys` menampilkan satu baris `Storage` ringkas; jika berbeda (mis. internal + microSD), keduanya ditampilkan dalam satu baris `Storage: Internal ... | Download/SD ...`, ditambah info CPU core/load, runtime Python, suhu baterai (jika ada), dan status layanan (`queue`, `aria2`, `FileServer`).
21. **`.speedtest` via `aiohttp` ke Cloudflare Speedtest**:
    Menggunakan `aiohttp` yang sudah ada (tanpa library tambahan/compile) ke endpoint publik `speed.cloudflare.com` (3x ping, 10 MB download, 2 MB upload) agar ringan di RAM dan hemat kuota.
22. **`.restart` memakai `os.execv` setelah shutdown bersih**:
    Setelah seluruh koneksi (`Telethon`, `TaskQueue`, `FileServer`, `aria2`) ditutup bersih, proses di-replace dengan `os.execv` sehingga berfungsi baik saat dijalankan manual maupun di bawah `runit`.

## Riwayat Tugas (`.history`, `.retry`, pruning)
23. **Kolom `retry_cmd` menyimpan perintah ulang yang lengkap**:
    Setiap tugas menyimpan argumen asli yang dibutuhkan untuk mengulang (mis. `url 480` untuk `.yt`, `url mp3` untuk `.ytaudio`, URL/magnet untuk `.mirror`, URL remote untuk `.link`) sehingga `.retry` dapat membangun ulang tugas lewat handler yang sama. Tugas dari reply `.torrent` tidak punya `retry_cmd` dan ditolak dengan pesan jelas. Migrasi memakai `ALTER TABLE ... ADD COLUMN retry_cmd`, sama seperti pola `partial_paths`.
24. **`.history` membaca langsung tabel `tasks`**:
    Riwayat diambil dengan `ORDER BY created_at DESC, updated_at DESC LIMIT n` (maks 50 baris) sehingga tetap tersedia setelah bot restart tanpa perlu memuat semua tugas ke memori.
25. **Pembersihan riwayat berbasis `HISTORY_KEEP_DAYS`**:
    `prune_history()` hanya menghapus baris berstatus terminal (`selesai`/`gagal`/`dibatalkan`) yang `updated_at`-nya lebih tua dari batas; tugas aktif tidak pernah terhapus. Pembersihan berjalan saat startup dan dijaga throttle 1 jam di worker agar SQLite tidak ditulis terus-menerus.
