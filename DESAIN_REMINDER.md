# DESAIN: Reminder otomatis CareerPilot (Fase 3)

Status: DESAIN, belum ada kode. Tanpa model AI, tanpa git, tanpa tulis ke Sheets.
Kode yang dibaca untuk desain ini: `application_manager.py`, `careerpilot_tool_worker.py`.

**FAKTA** = terbaca di kode proyek. **DUGAAN** = belum diverifikasi.

## 0. Rekomendasi inti
Satu skrip terpisah (`careerpilot_reminder.py`) dijalankan Windows Task Scheduler tiap pagi 07:00 WIB dan saat logon.
Skrip membaca Sheets (read-only), menghitung pengingat dengan aturan tetap, lalu mengirim **satu pesan ringkasan per hari** lewat bot Telegram khusus reminder.
Duplikat dicegah oleh sent-log idempoten. Pesan terlewat dikejar (catch-up) saat komputer menyala lagi.
Default aman: `--dry-run`. Pengiriman nyata butuh `--send` eksplisit.

## 1. Sumber data
**Rekomendasi: pakai ulang `application_manager.list_applications()` (read-only) dan hitung aturan reminder sendiri. Jangan pakai `get_upcoming_deadlines()` dan jangan baca kolom N/O.**

- FAKTA: `ApplicationManager.from_env()` membuat service dengan scope `spreadsheets.readonly` secara default. Scope tulis hanya dibuat saat `write=True` diminta. Jalur reminder tidak pernah meminta tulis, jadi tidak mungkin mengubah Sheets walau ada bug.
- FAKTA: `get_upcoming_deadlines()` hanya menyaring status penutup dan melaporkan `interview_date`/`test_deadline`/`follow_up_date` apa pun statusnya. Baris berstatus Applied dengan interview_date basi akan memicu pengingat salah.
- Aturan pasangan status-tanggal (dihitung di skrip, bukan dari formula N/O):

| Status | Tanggal yang dipantau |
|---|---|
| Interview, Final Interview | interview_date |
| Technical Test, Assessment | test_start, test_deadline |
| status terbuka lain (bukan penutup) | follow_up_date |
| Accepted, Rejected, Withdrawn, Closed | tidak ada (dilewati total) |

  Alasan tidak membaca N/O: formula bisa berubah tanpa diketahui kode, dan reminder harus deterministik serta bisa dites dengan fake Sheets.
- Mode dan target: pakai ulang fungsi worker `operator_mode()`, `target_spreadsheet_id()`, `test_rows()`. Hasilnya fail-closed identik: `CAREERPILOT_TOOL_ENV` dari process env, ID divalidasi lewat hash yang dipin, tidak ada ID di source.
  - TEST: hanya baris berawalan "Contoh " (`test_rows`).
  - PRODUCTION: tanpa filter nama.
- Konsekuensi: modul reminder meng-import worker (yang meng-import `hermes_plugin`). Itu dapat diterima untuk sekarang. Refactor "config bersama" bisa nanti, supaya worker tidak disentuh di fase ini.
- Zona waktu: pakai `JAKARTA` (UTC+7 tetap) dari `application_manager`, bukan zona waktu mesin.
- DUGAAN: service account yang dipakai adalah yang sama dengan Hermes (jalur kredensial default ada di profil Hermes). Pemisahan akun di luar lingkup, tapi dicatat sebagai risiko di bagian 6.

## 2. Aturan kapan pengingat dikirim (data date-only)
Tanpa jam, jadi pengingat hanya bisa per hari. Tiga opsi:

**Opsi A: ringkasan pagi harian saja.** Tiap pagi, satu pesan berisi semua yang jatuh hari ini dan besok.
- (+) Sederhana, satu pesan per hari, hampir tanpa spam.
- (-) Interview lusa tidak terlihat sampai H-1; jarak persiapan pendek.

**Opsi B: H-3 / H-1 / hari H per item, pesan terpisah.**
- (+) Peringatan dini bertahap.
- (-) Bisa banyak pesan terpisah sehari bila ada beberapa lamaran; terasa spam.

**Opsi C (hybrid): digest pagi harian, isinya memakai offset per jenis.**
- Pesan tetap satu per hari dan hanya dikirim bila ada isi.
- Offset (hari sebelum tanggal target):

| Jenis | Offset |
|---|---|
| Interview / Final Interview | H-3, H-1, H-0 |
| Deadline tes | H-3, H-1, H-0 |
| Mulai tes (test_start) | H-1, H-0 |
| Follow-up | H-0 |

- (+) Peringatan dini seperti B, tanpa spam seperti A. Tes dan interview dibedakan lewat label dan offset.
- (-) Aturan lebih banyak daripada A, tapi tetap tabel statis yang mudah dites.

**Rekomendasi: Opsi C**, jam kirim 07:00 WIB.
Karena tanggal tanpa jam, pesan hari H selalu menulis "jam: cek undangan/email".
Tanggal yang sudah lewat tidak pernah diingatkan, kecuali catch-up hari yang sama (bagian 3).

## 3. Anti-ganda dan anti-terlewat
**Sent-log:** file JSON Lines `.careerpilot-reminder-sent.jsonl` di folder proyek (masuk `.gitignore`). Satu baris per pengingat terkirim:
`{"key": "...", "sent_at": "2026-12-09T07:00:12+07:00", "mode": "TEST"}`

**Kunci idempotensi** (satu per item per offset):
`mode | 8 hex pertama fingerprint sheet | row | hash(company+position ternormalisasi) | jenis | tanggal_target | offset`
- Hash company+position memastikan baris yang diganti isinya (row sama, lamaran lain) tidak dianggap terkirim.
- Tanggal target ada di kunci, sehingga perubahan tanggal otomatis membuat kunci baru.
- Nama perusahaan tidak disimpan polos di log; hanya hash.

**Alur satu eksekusi:**
1. Ambil lock file (pola `msvcrt.locking` seperti `write_lock` worker). Jika lock tidak didapat: keluar tanpa kirim.
2. Baca sent-log dan Sheets, hitung kandidat, buang yang kuncinya sudah ada di log.
3. Susun satu pesan, kirim ke Telegram.
4. Hanya jika Telegram membalas sukses: tulis semua kunci ke log (append, flush, fsync), lalu lepas lock.

**Pilihan semantik: at-least-once.** Jika proses mati tepat setelah kirim dan sebelum catat, pesan bisa terkirim dua kali. Itu lebih baik daripada pengingat hilang.

**Skenario:**
| Skenario | Perilaku |
|---|---|
| Komputer mati lalu menyala (catch-up) | Hitung ulang berdasarkan hari ini. Untuk tiap item, kirim **hanya offset terkecil yang sudah jatuh tempo dan belum terkirim** (mis. mati 2 hari, interview 1 hari lagi: kirim H-1 saja, bukan H-3 + H-1). Item yang tanggalnya sudah lewat dilewati. |
| Tanggal diubah | Kunci baru (tanggal target berubah), jadwal baru berjalan normal. Kunci lama tak relevan. |
| Status jadi penutup | Item tidak lagi menghasilkan kandidat; tidak ada pesan lagi. Pesan yang sudah terkirim tetap ada. |
| Status berubah ke pasangan lain (mis. Interview ke Technical Test) | Jenis berubah, kunci berubah. |
| Dijalankan dua kali (manual + terjadwal, atau dua trigger) | Lock + log: eksekusi kedua tidak mengirim apa pun. |
| Sheets gagal dibaca | Tidak kirim apa pun, exit code non-nol (bagian 4). |
| Telegram gagal | Log tidak ditulis; eksekusi berikut mencoba lagi. |

**Retensi:** hapus entri log yang tanggal targetnya lebih dari 60 hari lalu, saat eksekusi berjalan (di bawah lock).

## 4. Penjadwalan di Windows
**Rekomendasi: Task Scheduler, satu proses sekali jalan lalu keluar. Bukan loop dalam proses.**

- Alasan: tidak ada proses yang hidup terus (tidak ada kebocoran memori atau proses mati diam-diam), Windows yang menangani menyala-ulang, dan idempotensi membuat pemanggilan berulang aman.
- Task `CareerPilot_Reminder` terpisah dari `Hermes_Gateway`, jalan sebagai pengguna pemilik, pakai `.venv\Scripts\python.exe -B careerpilot_reminder.py --send`.
- Trigger: harian 07:00 dan saat logon pengguna.
- Setelan: **"Run task as soon as possible after a scheduled start is missed"**, mulai hanya bila jaringan tersedia, tanpa instance paralel, batas waktu 5 menit.
- Frekuensi sekali di pagi sudah cukup karena data date-only. Eksekusi ulang saat logon menjaga catch-up.
- Saat gagal:
  - Exit code: 0 sukses (termasuk "tidak ada yang dikirim"), 1 konfigurasi salah, 2 Sheets gagal, 3 Telegram gagal.
  - Task Scheduler: ulangi tiap 10 menit, maksimal 3 kali.
  - Kegagalan beruntun jangan diam: lihat keputusan terbuka #7.
- Logging: file `.careerpilot-reminder.log` dengan rotasi (mis. 5 x 200 KB), isi hanya waktu, mode, jumlah kandidat, jumlah terkirim, kode error, dan nomor baris + jenis + offset.
  - Dilarang di log: token, chat ID, ID sheet, nama perusahaan, catatan, isi pesan.
  - Karena URL API Telegram memuat token, **jangan pernah mencatat pesan exception HTTP mentah**; log hanya nama kelas exception dan kode HTTP.

## 5. Pengiriman Telegram
**Rekomendasi: bot khusus reminder (token baru dari BotFather), bukan bot Hermes.**

- Sumber secret: file `secrets` di luar proyek, mis. `%LOCALAPPDATA%\careerpilot-reminder\telegram.env`, dengan hak akses hanya pengguna pemilik. Path file diberikan lewat variabel env `CAREERPILOT_REMINDER_SECRETS`. Isi file: `CAREERPILOT_REMINDER_BOT_TOKEN`, `CAREERPILOT_REMINDER_CHAT_ID`.
  - Dibaca dengan `dotenv_values` (sudah ada dependensinya). Tidak ada nilai di source, README, atau log.
  - File ini **bukan** `.env` profil Hermes; reminder tidak membaca file itu.
- Dependensi: **tidak menambah paket baru.** Pengiriman memakai `urllib.request` dari standard library ke `sendMessage`, teks polos tanpa `parse_mode` (tidak ada masalah escaping).
- Memakai bot yang sama dengan Hermes:
  - (+) Satu chat, tanpa setup bot baru.
  - (-) Token Hermes tersimpan di profil Hermes yang tidak boleh dibaca reminder; menyalinnya melebarkan radius kebocoran. Pesan reminder juga bisa tercampur dalam percakapan model.
  - (-) DUGAAN: `sendMessage` tidak konflik dengan polling gateway, tapi belum kuverifikasi.
- Bot terpisah: radius kebocoran terbatas, token bisa dicabut tanpa mengganggu Hermes. Biayanya satu langkah manual: pemilik membuat bot dan menekan Start sekali.
- Format pesan (ringkas, Bahasa Indonesia, maksimal ~10 baris, sisanya "+N lagi"):

```
CareerPilot - Rabu, 2026-12-09
HARI INI  Interview: Contoh Grab (Backend Intern). Jam: cek undangan/email.
BESOK     Deadline tes: Tokopedia (Data Analyst).
H-3       Interview: Contoh Nusantara (Product Analyst), 2026-12-12.
```
  Di TEST, baris pertama diawali `[TEST]`.

## 6. Keamanan dan privasi
- **Boleh di pesan:** nama perusahaan, posisi, jenis (interview/tes/follow-up), tanggal, offset.
- **Tidak boleh di pesan:** `offer_salary`, `recruiter_contact`, `notes`, `source_url`, `next_action`, ID sheet, nomor baris. Kode memakai whitelist field, bukan daftar blokir.
- Pesan Telegram tersimpan di server Telegram, jadi minimal data adalah prinsipnya.
- **TEST vs PRODUCTION:** mode dari `CAREERPILOT_TOOL_ENV` (fail-closed, sama seperti worker). TEST hanya data "Contoh " dan pesan berprefiks `[TEST]`. PRODUCTION tidak pernah dijalankan oleh tes otomatis.
- **Dry-run adalah default.** Tanpa `--send`, skrip mencetak pesan ke stdout, tidak menghubungi Telegram, dan tidak menulis sent-log. Dry-run tetap membaca Sheets (read-only), dan variabel Telegram tidak diperlukan.
- Risiko sisa (DUGAAN, perlu diverifikasi): service account bersama dengan Hermes berarti kompromi satu proses membuka akses ke lainnya. Tidak diubah di fase ini; scope read-only membatasi dampak reminder.

## 7. Strategi pengujian
1. **Unit test** (stdlib `unittest`, offline) memakai `fake_sheets.py` yang sudah ada dan `FakeTelegram` (menggantikan fungsi kirim, merekam pesan):
   - aturan offset per jenis, termasuk batas hari dan tanggal lewat;
   - filter status penutup dan pasangan status-tanggal;
   - sandbox "Contoh " di TEST; mode tidak diset ditolak sebelum membuat client;
   - idempotensi: dua eksekusi berturut-turut, hanya pertama yang mengirim;
   - catch-up: hanya offset terkecil yang sudah jatuh tempo;
   - tanggal berubah, status jadi Rejected;
   - Telegram gagal tidak menulis log; kirim ulang berikutnya berhasil;
   - log tidak memuat token, chat ID, ID sheet, atau nama perusahaan;
   - pesan tidak memuat field terlarang;
   - dry-run: tidak memanggil kirim, tidak menulis log.
2. **Mutation test** pada aturan offset, filter penutup, kunci idempotensi, dan sandbox, seperti pada fase worker.
3. **Uji dry-run nyata:** baca sheet TEST sungguhan, cetak pesan. Perlu izin pemilik karena aturan "tanpa akses Sheets sungguhan".
4. **Satu uji kirim nyata:** `--send` di TEST, dengan satu baris "Contoh ", ke chat pemilik. Perlu izin pemilik terpisah. Pemilik membersihkan data uji sesudahnya.
- Jam sistem diinjeksi (`now` sebagai parameter) supaya tes tidak bergantung pada waktu nyata.

## 8. Keputusan terbuka
Lihat daftar di laporan chat (disalin di bawah).

1. Aturan pengingat: A (ringkasan pagi saja), B (H-3/H-1/H terpisah), **C (hybrid, default)**.
2. Jam kirim: 07:00 (default), 08:00, atau 06:00 WIB.
3. Offset interview dan tes: **H-3/H-1/H-0 (default)**, H-7/H-3/H-1/H-0, atau hanya H-1/H-0.
4. Bot: **bot baru khusus reminder (default)** atau bot Hermes yang sama.
5. Lokasi secret Telegram: **file di LocalAppData dengan hak akses terbatas (default)** atau variabel env pengguna Windows.
6. Follow-up date: **ikut diingatkan pada hari H (default)**, atau tidak.
7. Kegagalan beruntun (Sheets/Telegram): **hanya log (default)**, atau pesan peringatan singkat ke Telegram setelah 3 kali gagal.
8. Pesan saat tidak ada agenda: **diam (default)**, atau kirim "tidak ada agenda" tiap pagi.
