# 2026-12-22 — Error Telegram + sisa temuan audit

## Konteks/tugas
[User] minta sisa temuan audit langsung diperbaiki, bot stabil, dan pesan error
di Telegram diatasi. Branch `fix/stabilitas-2026-12` dari `381d964`.
Sesi lain di hari yang sama mengurus disk box: `logs/2026-12-22.md` (untracked
di checkout utama).

## Penyebab pesan error
1. **Threads**: Meta membatalkan sesi token (kode 190, password diganti/alasan
   keamanan). Post 20 Des (2x) dan 22 Des gagal hanya di Threads; YouTube,
   Facebook, Instagram ok. Pesannya cuma `RetryError[<Future ...>]`.
2. **"Query is too old"** (3x, 20 Des): handler Telegram jalan satu per satu,
   jadi ketukan selama posting baru diproses setelah posting selesai. Akibat
   lain: tombol Stop tidak pernah bisa bekerja selama posting.

## Yang diubah
- `telegram_bot.py`: post/retry jalan di latar belakang, ketukan ganda ditolak,
  ketukan telat tetap dijalankan tanpa error, video tetap antre satu per satu.
- `core/threads_token.py`: token mati dikenali; token baru di `.env` tidak lagi
  kalah oleh file token lama. `scripts/set_threads_token.py`: pasang token baru
  tanpa restart (README → Threads → "Token mati").
- `core/retrying.py` + distributors/gdrive/geocode/gemini: retry hanya untuk
  gangguan sementara, error asli Meta sampai ke Telegram. Koneksi putus saat
  menunggu container IG/Threads ditoleransi.
- `core/state.py`: lock antar-proses, `.bak`, file rusak tidak ditimpa.
- `docker-compose.yml`: rotasi log 3 x 10 MB. Dashboard: cache cek 30 menit.

## Keputusan
- Cek Gemini tetap `generate_content`: `models.get` terbukti menjawab ok untuk
  `gemini-2.5-flash-lite` yang sudah pensiun.
- `core/cleanup.py` tidak diubah (menyangkut penghapusan video).

## Verifikasi
299 tes lulus di Windows, 122 tes terkait lulus di container ARM di box
(tanpa jaringan, terpisah dari produksi). Belum diuji dengan posting sungguhan.

## Next steps
- [User] Tap Retry Threads pada `df2ca4b14726`, `4d2dec63ddda`,
  `4b0d496ac2a5`. Token baru sudah valid (60 hari), tapi per 17:40 WIB log bot
  tidak mencatat satu pun retry dan statusnya masih error lama.
- [User] Rotate token bot Telegram.
- Belum dikerjakan: proxy kecil untuk Gemini, `GRAPH_API_VERSION` v19.0, pin
  dependensi, video tertahan selamanya kalau satu platform gagal.

## Deploy (disetujui [User])
Push `2494383` ke `devin/1777731695-init-mentahanpov`, box di-pull ke commit yang
sama, image layer tipis di atas image lama, `up -d --no-build`. Rollback: image
`mentahanpov-app:rollback-381d964`; salinan riwayat
`state/posts.json.pre-2494383`.
