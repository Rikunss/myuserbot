# Rencana Tampilan Interaktif Userbot

Dokumen ini menyimpan daftar fitur tampilan interaktif yang sudah dibangun.
Semua fitur memakai menu inline bot pendamping (`MAGNET_MENU_BOT_TOKEN`), tanpa dependensi baru, dan tetap pure asyncio.

## Daftar fitur

- [x] **1. Kartu progres dengan tombol**
  - Menu detail tugas menampilkan progres (bar, ukuran, kecepatan, ETA).
  - Tombol: Refresh, Cancel, Pause/Resume antrean, dan Get link untuk tugas selesai.
  - Semua lewat bot pendamping.

- [x] **2. Tombol Upload dan Info di halaman file**
  - Halaman detail file di `.menu` -> Files punya tombol "Upload to Telegram" (pakai `.upload`) dan "Info".
  - Info menampilkan ukuran, waktu ubah, dan untuk video: resolusi serta durasi (ffprobe).

- [x] **3. Halaman tugas dan dashboard hidup**
  - Halaman tugas refresh sendiri tiap 4 detik selama ada tugas aktif.
  - Dashboard menampilkan jumlah tugas aktif/antrean, status antrean, dan bar penyimpanan.

- [x] **4. Tombol untuk pengguna delegasi**
  - Menu inline tahu pemiliknya (owner atau user delegasi).
  - User delegasi bisa memakai tombol untuk menu unduhan dan magnet miliknya; user lain ditolak.
  - Scope tugas tetap milik user yang menekan tombol.

- [x] **5. Pencarian inline**
  - `file <kata>` di inline bot: cari file di `DOWNLOAD_DIR`.
  - `yt <kata>` di inline bot: cari video YouTube lewat yt-dlp.

- [x] **6. Aksi tambahan di riwayat**
  - Riwayat punya tombol: Retry (sudah ada), Upload lagi, Link baru, dan Show error untuk tugas gagal.

- [x] **7. Visual progres lebih jelas**
  - Bar progres memakai blok `█` dan `░`.
  - Ikon tahap (antre, unduh, unggah, dll).
  - Label batch (misal `2/5`) di pesan progres.

- [x] **8. Umur menu dan tombol antrean**
  - Menu tidak dihapus saat ada tugas aktif.
  - Tombol Pause queue / Resume queue di dashboard dan halaman tugas.
  - Antrean berhenti mengambil tugas baru saat di-pause dan lanjut saat di-resume.

- [x] **9. Reaksi emoji sebagai status**
  - Reaksi 👀 saat tugas masuk antrean.
  - Reaksi ✅ saat selesai dan ❌ saat gagal.
  - Gagal reaksi tidak membuat tugas gagal (hanya log debug).

- [x] **10. Foto/GIF custom di `.menu` (Opsi B)**
  - Dashboard dikirim sebagai foto/GIF dengan caption dan tombol di satu pesan.
  - Gambar diatur lewat `.menuimage` (reply foto/GIF di Saved Messages), `.menuimage clear`, `MENU_MEDIA` di `.env`, atau `assets/menu.*`.
  - Pindah dari halaman foto ke halaman teks mengirim pesan menu baru dan menghapus pesan foto. Tombol Menu mengembalikan ke foto.

## Catatan uji

- Tes ada di `tests/test_inline_menus.py` dan `tests/test_extras.py`.
- Jalankan `python -m unittest discover -s tests` dan `python -m compileall -q bot tests`.
