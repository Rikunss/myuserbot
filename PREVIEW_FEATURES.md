# Rencana Fitur Preview Media

Dokumen ini menyimpan daftar fitur preview media yang dibangun setelah 8 fitur powerful di `POWER_FEATURES.md`.
Semua fitur memakai pure asyncio, tanpa dependensi Python baru, dan tetap ramah Termux.

## Daftar fitur

- [x] **1. Preview file lokal `.preview <file>` dan tombol Preview di menu Files**
  - `.preview <file>` menampilkan kartu preview file dari `DOWNLOAD_DIR`.
  - Foto tampil sebagai foto dengan caption dan tombol **Upload to Telegram**, **Create direct link**, **Info**, **Delete**, dan **Back**.
  - Video memakai thumbnail JPEG yang dibuat dengan ffmpeg, lalu ditampilkan sebagai foto preview.
  - File lain tampil sebagai kartu teks berisi nama, ukuran, dan waktu ubah.
  - Di menu **Files** → pilih item → **Preview** membuka halaman preview yang sama.

- [x] **2. Preview media di inline search**
  - `@bot file <kata>` menampilkan foto asli untuk gambar dan thumbnail untuk video.
  - File non-media tetap tampil sebagai hasil artikel biasa.
  - Jika thumbnail gagal dibuat, hasil kembali menjadi artikel tanpa error.

- [x] **3. Album preview folder `.preview <folder>`**
  - Mengirim album berisi maksimal 10 media dari satu folder.
  - Foto dikirim apa adanya; video dikirim sebagai klip pendek 3 detik (atau thumbnail jika ffmpeg tidak ada).
  - File sementara untuk klip dihapus setelah album terkirim.

- [x] **4. Info media Telegram `.peek` (balas pesan)**
  - Menampilkan jenis, nama, ukuran, resolusi, dan durasi media yang dibalas tanpa mengunduhnya.
  - Mengecek apakah sudah ada file lokal dengan nama dan ukuran yang sama di `DOWNLOAD_DIR`.

- [x] **5. Preview media chat lain `.peek <chat> [jumlah]`**
  - Mencari media terbaru di chat yang bisa diakses akun userbot (ID, `@username`, atau link `t.me`).
  - Menampilkan daftar media dengan tombol **Show N** untuk meneruskan media itu ke chat saat ini.
  - Hanya untuk owner. Bot hanya membaca chat yang terlihat oleh akun userbot.

- [x] **6. Thumbnail dan klip pendek `.thumb <file> [detik]`**
  - `.thumb <file>` membuat thumbnail JPEG `<nama>.thumb.jpg` di `DOWNLOAD_DIR`.
  - `.thumb <file> 5` membuat klip pendek `<nama>.preview.mp4` berdurasi 1–15 detik.
  - Hasil disimpan di `DOWNLOAD_DIR` dan dikirim ke chat sebagai preview.

## Catatan uji

- Tes ada di `tests/test_preview_features.py` (9 tes).
- `python -m unittest discover -s tests`: 135 tes OK, 3 dilewati.
- `python -m compileall -q bot tests`: OK.
- Fitur yang butuh alat luar (ffmpeg, Telegram) diuji dengan tiruan, belum dijalankan di perangkat asli.
