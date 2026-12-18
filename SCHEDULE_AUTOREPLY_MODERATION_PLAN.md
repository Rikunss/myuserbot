# Rencana Pesan Terjadwal, Snips/Filter, dan Moderasi Grup

## Fitur 2 — Pesan terjadwal (`bot/scheduling.py`)

- `.schedule <waktu> <teks>`: kirim teks ke chat setelah waktu yang ditentukan.
- Reply pesan lalu `.schedule <waktu>`: jadwalkan teks atau caption pesan itu.
- Format waktu: detik (`90`), atau `30s`, `5m`, `2h`, `1d`, dan gabungan seperti `1h30m`. Batas maksimal 365 hari.
- Telethon mengirim dengan parameter `schedule=timedelta(...)`, jadi jadwal disimpan di server Telegram dan tetap jalan walau bot mati.
- Setiap penjadwalan dicatat ke chat `.setlog`.

## Fitur 3 — Snips dan filter (`bot/autoreply.py`)

- Snips (global, dipicu pesan sendiri): `.addsnip <kata> [file]` dengan reply pesan, `.remsnip <kata>`, `.listsnip`. Ketik `$kata` untuk memunculkan isi snip.
- Filter (per chat): `.addfilter <kata> [file]` dengan reply pesan, `.remfilter <kata>`, `.listfilter`. Pesan masuk dari pengguna lain yang memuat kata itu dijawab otomatis.
- `[file]` opsional: nama file di `DOWNLOAD_DIR` yang dikirim bersama teks. Path dicek aman.
- Pemicu tidak berjalan untuk pesan perintah (berawalan prefix) dan pesan dari bot.
- Tabel SQLite: `snips` dan `chat_filters`.

## Fitur 4 — Moderasi grup dasar (`bot/moderation.py`)

- `.purge` (reply): hapus pesan dari pesan yang di-reply sampai sebelum pesan perintah (maksimal 100 pesan).
- `.ban [user_id] [alasan]`, `.unban [user_id]`, `.kick [user_id]`: reply pesan atau ID. Memakai `edit_permissions` Telethon.
- `.mute [user_id]`, `.unmute [user_id]`.
- `.warn [user_id] [alasan]`, `.warns [user_id]`, `.resetwarns [user_id]`: 3 peringatan di chat yang sama membuat pengguna di-ban.
- Blacklist kata: `.addblacklist <kata>`, `.remblacklist <kata>`, `.listblacklist`. Pesan dari pengguna lain yang memuat kata terlarang dihapus otomatis dan dicatat ke chat `.setlog`.
- Semua perintah moderasi hanya untuk owner dan hanya di grup/supergrup (chat ID negatif).

## Integrasi

- `bot/handlers.py`: hook untuk pesan non-perintah (`handle_moderation`, `handle_autoreply`), registrasi perintah owner, dan bantuan.
- `README.md`: dokumentasi.
- Tes baru: `tests/test_schedule_autoreply_moderation.py`.
