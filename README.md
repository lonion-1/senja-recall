# senja-recall

Crawler daftar pantau bounty publik yang santai: jalan di GitHub
Actions, request sekuensial **0,5 rps** (jeda 2 detik), tanpa login,
tanpa data sensitif — hanya API publik make.fun.

## Cara kerja

- `watch.toml` — daftar pantau: kategori, hadiah minimum, jeda request.
  Edit file ini saja untuk mengubah cakupan.
- `crawler.py` — satu siklus: ambil kompetisi `open`, parse jadi
  ringkasan bersih, verifikasi `entry_fee` shortlist di endpoint
  requirements (daftar bisa bohong), hitung diff lawan snapshot lalu.
- `.github/workflows/recall.yml` — loop recall: dispatch manual dengan
  `duration_minutes` (default 180) dan `interval_minutes` (default 10).

## Hasil (bersih, hemat token)

- [`out/summary.md`](out/summary.md) — tabel shortlist terbaru.
- [`out/watch.json`](out/watch.json) — snapshot terstruktur + diff.

Snapshot di-commit hanya bila berubah. Baca `summary.md` saja sudah
cukup; tidak perlu mengunyah JSON mentah ribuan baris.
