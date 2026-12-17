# Rencana Fitur Powerful Tambahan

Dokumen ini menyimpan daftar fitur powerful yang sudah dibangun setelah UI interaktif dan gambar custom `.menu`.
Semua fitur memakai pure asyncio, tanpa dependensi Python baru, dan tetap ramah Termux.

## Daftar fitur

- [x] **1. Lanjutkan unduhan otomatis setelah restart atau jaringan putus**
  - Tugas yang terputus karena bot mati ditandai gagal sementara oleh antrean.
  - Saat bot hidup lagi, tugas yang punya perintah ulang dijalankan ulang otomatis ke antrean, dan pesannya dikirim ke chat owner.
  - Error jaringan sementara (putus koneksi, timeout) dicoba ulang otomatis sebelum tugas dinyatakan gagal.
  - aria2 melanjutkan file `.aria2` yang tersimpan di `DOWNLOAD_DIR`.

- [x] **2. Kompres dan konversi file dengan ffmpeg**
  - `.compress <file> [crf 18-35]` mengecilkan video (H.264/AAC) lewat antrean tugas, dengan progres.
  - `.convert <file> mp3` mengambil audio dari video atau file audio menjadi MP3.
  - Hasil disimpan di `DOWNLOAD_DIR` dan file asli tidak dihapus.

- [x] **3. Update bot dari Telegram**
  - `.update status` menampilkan branch, commit sekarang, dan perubahan terakhir.
  - `.update` menjalankan `git pull --ff-only`, cek kompilasi, lalu restart bot. Kalau kompilasi gagal, bot tidak restart.
  - Hanya untuk owner di chat pribadi dengan bot.

- [x] **4. Deteksi duplikat dengan hash**
  - Hitung SHA-256 file di `DOWNLOAD_DIR` dan simpan cache-nya di database.
  - `.dupes` menampilkan kelompok file dengan isi sama dan ruang yang terbuang.
  - Setelah unduhan `.yt`, `.ytaudio`, atau `.mirror` selesai, jika isinya sama dengan file tersimpan, salinan baru dihapus dan file lama dipakai untuk unggah atau link.

- [x] **5. Aturan masa hidup link dan file**
  - `.link ... --once` membuat link yang mati setelah satu kali unduhan.
  - `.link ... --max N` membatasi jumlah unduhan.
  - Saat link terakhir untuk sebuah file kedaluwarsa atau habis, file lokal dihapus otomatis oleh file server. Matikan dengan `AUTO_DELETE_LINKS=false`.

- [x] **6. Antrean adil untuk pengguna delegasi**
  - Tugas owner didahulukan dari tugas pengguna delegasi.
  - Setiap pengguna delegasi punya batas tugas aktif sendiri (`MAX_USER_CONCURRENT`, default 1).
  - Batas antrean tampil di menu System.

- [x] **7. Ambil semua link dari pesan yang dibalas**
  - `.grab` pada pesan berisi banyak link menampilkan daftar link untuk dipilih lalu diunduh.
  - `.grab all` mengunduh semua link unik sekaligus lewat antrean (maksimal 10, sama seperti `.batch`).

- [x] **8. Backup dan pulihkan state**
  - `.backup <passphrase>` mengirim arsip terenkripsi (butuh `openssl`) berisi database state dan cookie YouTube ke Saved Messages.
  - `.restore <passphrase>` membalas file backup untuk memulihkan state; file dipakai saat restart berikutnya.
  - Hanya untuk owner di Saved Messages.

## Catatan uji

- Tes ada di `tests/test_power_features.py`.
- `python -m unittest discover -s tests`: 126 tes OK, 3 dilewati.
- `python -m compileall -q bot tests`: OK.
- Fitur yang butuh alat luar (ffmpeg, git, openssl, Telegram) diuji dengan tiruan, belum dijalankan di perangkat asli.
