# Rencana PM Permit

Tujuan: melindungi chat pribadi akun userbot dari pengguna yang belum disetujui.

## Perintah (khusus owner)

- `.pmpermit` — tampilkan status aktif/nonaktif.
- `.pmpermit on` / `.pmpermit off` — aktifkan atau matikan PM Permit.
- `.approve [user_id]` — setujui pengguna. Bisa dengan ID, reply pesan pengguna, atau di chat pribadi pengguna itu.
- `.disapprove [user_id]` — cabut persetujuan pengguna.
- `.block [user_id]` — blokir pengguna di daftar bot dan di Telegram (`BlockRequest`).
- `.unblock [user_id]` — buka blokir di daftar bot dan di Telegram (`UnblockRequest`).
- `.listapproved` — daftar pengguna yang disetujui beserta ID.

## Alur pesan masuk

1. PM Permit hanya berlaku untuk chat pribadi dari pengguna yang bukan owner, bukan akun userbot, dan belum disetujui.
2. Pengguna yang disetujui: pesan lewat seperti biasa.
3. Pengguna yang diblokir: pesan dihapus, aktivitas dicatat ke chat `.setlog`.
4. Pengguna belum disetujui: bot mengirim peringatan di chat itu, dan mengirim prompt ke owner dengan tombol **Approve** dan **Block** lewat companion bot (`MAGNET_MENU_BOT_TOKEN`). Jika companion bot tidak tersedia, prompt dikirim lewat akun userbot dengan instruksi `.approve <id>` / `.block <id>`.
5. Peringatan diulang paling cepat setiap 10 menit per pengguna supaya tidak spam.

## Tombol companion bot

- Data tombol: `pmpermit:approve:<user_id>` dan `pmpermit:block:<user_id>`.
- Handler ditambahkan di `bot/inline_bot.py` pada pola `CallbackQuery`.
- Hanya owner yang boleh menekan tombol.
- Setelah ditekan, tombol dihapus dan pesan prompt diedit dengan hasilnya.

## Penyimpanan

Database state SQLite yang sama (`state.db`) berisi tabel:

- `bot_settings` untuk status `pm_permit_enabled`.
- `pm_approved (user_id, label, approved_at)`.
- `pm_blocked (user_id, label, blocked_at)`.

Status aktif dimuat saat bot mulai.

## Log aktivitas

Event berikut dikirim ke chat `.setlog` dan file log:

- PM Permit diaktifkan/dimatikan.
- Pesan dari pengguna belum disetujui (peringatan dikirim).
- Pesan dari pengguna yang diblokir (pesan dihapus).
- Pengguna disetujui/dicabut/diblokir/dibuka, baik lewat perintah maupun tombol, lengkap dengan nama, username, dan ID pengguna.

## File

- `bot/pm_permit.py` (baru): penyimpanan, penanganan pesan PM, perintah, tombol, log.
- `bot/handlers.py`: field `AppContext`, pemanggilan PM Permit di `dispatch_message`, perintah owner, bantuan.
- `bot/inline_bot.py`: route tombol `pmpermit:`.
- `bot/__main__.py`: muat status PM Permit saat mulai.
- `tests/test_pm_permit.py` (baru).
- `README.md`: dokumentasi.
