# Rencana Peningkatan Resolver `.link`

Tujuan: `.link <url>` harus menemukan file asli dari halaman tombol Download, bukan menyimpan halaman HTML sebagai file.

## 1. Cegah halaman HTML tersimpan sebagai file (sudah ada, dipertahankan)

- `Content-Disposition: attachment` dianggap file, walau isinya HTML.
- Respons dengan `Content-Type: text/html` dibaca sebagai halaman lalu dicari file di dalamnya.
- Respons tanpa `Content-Type` dicek dari magic bytes awalnya (`<!doctype html>`, `<html>`, `<head>`, `<body>`).
- Setelah diunduh, `is_html_page()` memeriksa lagi file hasil unduhan; jika HTML tanpa attachment, file dihapus dan tugas gagal dengan pesan "The download server returned a web page".

## 2. Pencarian link di halaman lebih lengkap

`bot/link_sources.py` ditambah sumber kandidat:

- JSON-LD (`application/ld+json`) dan JSON inline: `contentUrl`, `downloadUrl`, `fileUrl` (termasuk bersarang).
- Script inline: field `downloadUrl`, `contentUrl`, `fileUrl`, `directUrl`, dan URL ber-tanda kutip dengan ekstensi file/media (mp4, webm, mp3, pdf, zip, m3u8, dan lain-lain). Escape `\/` dan `\u002F` dinormalisasi.
- Kandidat tetap diurutkan: tombol/link download eksplisit, link berlabel "Download", media tertanam/JSON/script, lalu link berekstensi file. Setiap kandidat diverifikasi dengan `HEAD`/`GET` sebelum dipakai.

## 3. Cookie, header, dan referer

- Opsi baru `.link <url> --cookie "name=value; other=value"` dan `--header "Name: Value"` (bisa diulang untuk header berbeda).
- Header hanya dikirim ke host yang sama atau satu domain dengan halaman (misalnya `example.com` dan `cdn.example.com` dianggap beda situs; cookie tidak bocor ke CDN). CDN tetap mendapat `Referer` seperti sebelumnya.
- Header ikut diteruskan ke aria2 (`header`) dan yt-dlp (`--add-header`) untuk unduhan akhir.
- Validasi: cookie harus berisi `=`, tanpa karakter kontrol; nama header harus valid; `Host`, `Content-Length`, `Transfer-Encoding`, `Connection` tidak boleh diubah.

## 4. Extractor khusus situs umum

Ditangani di `bot/link_sources.py` sebelum deteksi halaman:

- **Google Drive** (`/file/d/<id>/view`, `/open?id=`, `/uc?id=`): memakai URL `drive.usercontent.google.com/download`, lalu membaca form konfirmasi (input tersembunyi seperti `uuid` dan `confirm`) untuk file besar.
- **Dropbox** (`/s/...`): menambah `dl=1`.
- **GitHub blob/raw**: diubah ke `raw.githubusercontent.com`.
- **Pixeldrain** (`/u/<id>`): diubah ke `/api/file/<id>?download`.

## 5. Dokumentasi dan tes

- `README.md` diperbarui.
- Tes baru di `tests/test_link_resolver_enhancements.py` memakai server palsu: JSON-LD, script inline, cookie/header same-origin, rewrite situs, form Google Drive, dan parsing opsi `.link`.
- Semua tes lama harus tetap lolos.

## Catatan

- Mini App Telegram tidak bisa diotomatiskan dari Telethon; jika semua langkah gagal, bot tetap memberi error yang jelas agar pengguna dapat menempel link file langsung.
