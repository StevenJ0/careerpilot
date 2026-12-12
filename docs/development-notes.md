# CareerPilot AI — Application Manager dan Hermes Tools (Phase 2.4)

Python CLI dan library untuk membaca, mencari, membuat, dan memperbarui lamaran
di Google Sheets yang sudah tersedia, ditambah plugin Hermes yang membungkus enam
operasinya sebagai tool untuk agent. CLI tidak membutuhkan Hermes.

## Setup

Windows PowerShell, Python 3.12:

```powershell
cd D:\Project\CareerPilot
# Virtual environment .venv sudah tersedia. Pada instalasi baru:
# py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# Pada instalasi baru, jika .env belum ada:
Copy-Item .env.example .env
```

`.env` lokal sudah dibuat untuk spreadsheet project ini. Jangan menimpa konfigurasi
lokal yang telah disesuaikan. Environment variable proses mengungguli `.env`.

- `CAREERPILOT_SPREADSHEET_ID`: ID spreadsheet production, wajib untuk CLI dan
  untuk worker Hermes dalam mode PRODUCTION.
- `GOOGLE_APPLICATION_CREDENTIALS`: path JSON service account, opsional. Default:
  `%LOCALAPPDATA%/hermes/profiles/careerpilot/credentials/google-service-account.json`.
  Path relatif dihitung dari folder project; `%LOCALAPPDATA%` dapat digunakan di path.

Variabel khusus worker Hermes dijelaskan di bagian
[Konfigurasi worker](#konfigurasi-worker-wajib-fail-closed).

Aktifkan Sheets API dan bagikan spreadsheet kepada service account sebagai Editor
untuk operasi write. Simpan credential di luar repository. Tidak ada scope Drive,
Gmail, atau Calendar. Read dan dry-run memakai `spreadsheets.readonly`; client
`spreadsheets` baru dibuat ketika write benar-benar dijalankan.

## CLI

Gunakan `.venv\Scripts\python.exe` atau aktifkan `.venv` terlebih dahulu.

```powershell
.\.venv\Scripts\python.exe application_manager.py list
.\.venv\Scripts\python.exe application_manager.py list --status Draft --type Internship
.\.venv\Scripts\python.exe application_manager.py find --company "Contoh Grab"
.\.venv\Scripts\python.exe application_manager.py find --company "Contoh Grab" --position "Backend Intern"
.\.venv\Scripts\python.exe application_manager.py summary
.\.venv\Scripts\python.exe application_manager.py deadlines --days 7
.\.venv\Scripts\python.exe application_manager.py create --company "Acme" --position "Backend Engineer" --status Applied --applied-date 2026-12-03 --dry-run
.\.venv\Scripts\python.exe application_manager.py update --company "Contoh Grab" --position "Backend Intern" --status Interview --interview-date 2026-12-04 --dry-run
.\.venv\Scripts\python.exe application_manager.py update --company "Contoh Grab" --notes= --dry-run
.\.venv\Scripts\python.exe application_manager.py update --help
```

`--dry-run` melakukan validasi dan pembacaan ulang tanpa write. Menghapus flag itu
menjalankan write sungguhan ke spreadsheet di `CAREERPILOT_SPREADSHEET_ID`
(production). Semua contoh write di atas memakai preview. Status pengujian write
sungguhan dirangkum di [Status verifikasi](#status-verifikasi).

Pencarian/filter menggunakan exact match, case-insensitive, dan normalisasi
whitespace. `find` selalu mengembalikan daftar kandidat. Update memerlukan satu
kandidat unik; tambahkan position jika nama perusahaan ambigu. `--new-company` dan
`--new-position` mengubah identitas setelah pengecekan duplikasi.

Hanya company dan position wajib pada create. Field lain tidak diisi otomatis,
termasuk status, applied date, dan last update. Update hanya menulis field eksplisit.
`--notes=` mengosongkan notes (juga berlaku untuk field opsional lain). API Python
juga menerima `None` untuk mengosongkan field opsional; company/position tidak
dapat dikosongkan. Nilai field berupa teks atau `None`.

Output sukses membaca data:

```json
{"status":"ok","data":{"total":1,"by_status":{"Draft":1},"by_type":{"Internship":1}}}
```

Output write/preview berisi row dan perubahan eksplisit:

```json
{"status":"dry_run","row":6,"changes":{"company":"Acme","position":"Backend Engineer","status":"Applied"}}
```

Status lain: `created`, `updated`, `duplicate`, `ambiguous`, `not_found`, `conflict`.
Duplicate/ambiguity mengandung `candidates`. Error berbentuk
`{"status":"error","error":{"code":"validation_error","message":"..."}}`.
Exit code: **0** sukses/preview, **1** konflik atau target tidak ditemukan,
**2** argumen, konfigurasi, schema, validasi, atau API error. `--help` berupa teks.

## Schema aktual dan field

Verifikasi read-only pada 3 Desember 2026 (dilaporkan, belum terverifikasi ulang):
sheet `Dashboard`, `Applications`, `Panduan`; locale API `in_ID`, timezone
`Asia/Jakarta`. Header `Applications` di baris 4 dan data mulai baris 5. Grid memiliki
**1.000 baris, 26 kolom**, sedangkan tracker menggunakan **A:U**. Formula N/O dan
dropdown hanya dipersiapkan di **baris 5–304** (300 slot). Daftar kolom dan dropdown
di bawah dikonfirmasi ulang oleh pemilik dari ekspor sheet TEST pada 6 Desember 2026.

| Kolom | Header aktual | Field Python / opsi CLI |
|---|---|---|
| A | Company | `company` / `--company` |
| B | Position | `position` / `--position` |
| C | Type | `type` / `--type` |
| D | Location | `location` / `--location` |
| E | Work mode | `work_mode` / `--work-mode` |
| F | Priority | `priority` / `--priority` |
| G | Status | `status` / `--status` |
| H | Applied date | `applied_date` / `--applied-date` |
| I | Interview date | `interview_date` / `--interview-date` |
| J | Test start | `test_start` / `--test-start` |
| K | Test deadline | `test_deadline` / `--test-deadline` |
| L | Follow-up date | `follow_up_date` / `--follow-up-date` |
| M | Next action | `next_action` / `--next-action` |
| N | Next date (auto) | `next_date`, read-only |
| O | Time alert (auto) | `time_alert`, read-only |
| P | Offer / salary | `offer_salary` / `--offer-salary` |
| Q | Source / Apply URL | `source_url` / `--source-url` |
| R | Recruiter / contact | `recruiter_contact` / `--recruiter-contact` |
| S | Last update | `last_update` / `--last-update` |
| T | Notes | `notes` / `--notes` |
| U | Result date | `result_date` / `--result-date` |

Dropdown aktual:

- Type: Internship, Full-time, Contract, Part-time, Graduate Program, Bootcamp, Freelance.
- Work mode: WFO, Hybrid, Remote, Unknown.
- Priority: High, Medium, Low.
- Status: Draft, Applied, Screening, Technical Test, Assessment, Interview,
  Final Interview, Offer, Accepted, Rejected, Withdrawn, Closed, On Hold.

Aturan dropdown dibaca dari sel target saat write, bukan di-hardcode dalam validasi.
Nilai input yang cocok setelah normalisasi ditulis dengan ejaan dropdown aktual.
Aturan selain `ONE_OF_LIST` ditolak agar tidak dilewati tanpa validasi. Daftar di
atas juga muncul sebagai *petunjuk* dalam deskripsi tool Hermes
(`DROPDOWN_HINTS` di `hermes_plugin/__init__.py`); sheet tetap sumber kebenaran, dan
pesan VALIDATION_ERROR menyebut opsi yang benar-benar berlaku.

Input tanggal hanya `YYYY-MM-DD`, sesuai kolom DATE aktual; datetime input ditolak.
Tanggal ditulis sebagai serial numerik menggunakan `RAW`, sehingga tetap dapat
dipakai formula/dashboard dan mempertahankan formatting. Teks ditulis literal
untuk mencegah formula injection. Perilaku ini mengikuti
[dokumentasi values API Google](https://developers.google.com/workspace/sheets/api/guides/values).

## Python API

```python
from application_manager import ApplicationManager, ManagerError

manager = ApplicationManager.from_env()
applications = manager.list_applications(status="Applied")
candidates = manager.find_application("Contoh Grab", position="Backend Intern")
summary = manager.get_application_summary()
deadlines = manager.get_upcoming_deadlines(days=7)
preview = manager.create_application({"company": "Acme", "position": "Engineer"}, dry_run=True)
preview = manager.update_application("Contoh Grab", {"notes": "Follow up"}, dry_run=True)
```

`from_env(spreadsheet_id=...)` dipakai worker Hermes untuk meneruskan target yang
sudah diverifikasi; tanpa argumen, ID dibaca dari `CAREERPILOT_SPREADSHEET_ID`.
Read methods mengembalikan list/dict langsung. Create/update mengembalikan status
terstruktur. Tangkap `ManagerError` dan gunakan `exc.code` untuk error yang dapat
dipresentasikan kepada agent. Object manager menggunakan client Google sinkron;
gunakan satu pemanggilan write pada satu waktu.

Deadline meliputi interview, test deadline, dan follow-up; diurutkan dari tanggal
terdekat. Rentang mencakup hari ini sampai hari ini + `days` secara inklusif
(default 7; 0 berarti hari ini). Accepted/Rejected/Withdrawn/Closed dikecualikan,
sesuai status terminal pada formula tracker. Test start bukan deadline.
Tanggal tanpa jam menghasilkan `precision: "date"`, `datetime: null`; jam tidak
dikarang. Jika data manual menyimpan serial pecahan atau format DATE_TIME,
jam yang tersimpan dipertahankan dengan offset `+07:00`, dan agenda yang waktunya
sudah lewat dikecualikan. Asia/Jakarta memakai UTC+7 untuk tanggal modern tanpa
dependensi `tzdata` tambahan.

## Hermes Custom Tools — Phase 2.4

Hermes 0.23.1 memakai plugin native `careerpilot`, dengan source di
`hermes_plugin/`. `register(ctx)` mendaftarkan delapan tool (enam tool tracker + dua tool usulan email, D2) ke toolset `careerpilot`.
Handler menjalankan `careerpilot_tool_worker.py` melalui Python `.venv` project
dan JSON stdin/stdout, tanpa shell; business logic tetap di Application Manager.
Hermes menggunakan Python 3.14.9, sedangkan worker menggunakan Python 3.12.4.

Plugin dipasang pada `%LOCALAPPDATA%\hermes\profiles\careerpilot\plugins\careerpilot`
dan diaktifkan khusus profil careerpilot. **Setelah perubahan source plugin, salin
ulang `plugin.yaml` dan `__init__.py` ke folder itu**; worker tetap di project.
Deskripsi tool yang baru hanya terlihat oleh model setelah salinan itu diperbarui.
Periksa instalasi dan toolset dengan:

```powershell
$hermes = "$env:LOCALAPPDATA\hermes\bin\hermes.exe"
& $hermes -p careerpilot plugins doctor careerpilot
& $hermes -p careerpilot tools list
& $hermes -p careerpilot tools list --platform telegram
```

Hermes melaporkan aktivasi plugin diterapkan pada sesi berikutnya. Konfigurasi
toolset per platform dapat diperiksa dengan
`hermes -p careerpilot tools list --platform telegram`; perintah aktivasi native ialah
`hermes -p careerpilot tools enable careerpilot --platform telegram` jika diperlukan.
Lihat bantuan `tools enable --help` sebelum mengubah pengaturan.

### Konfigurasi worker (wajib, fail-closed)

Worker tidak punya mode default. Konfigurasi diperiksa pada setiap panggilan
**sebelum** client Google Sheets dibuat atau data dibaca; jika ada yang hilang atau
tidak valid, hasilnya `CONFIGURATION_ERROR` yang hanya menyebut *nama* variabel.

| Variabel | Mode TEST | Mode PRODUCTION | Sumber |
|---|---|---|---|
| `CAREERPILOT_TOOL_ENV` | `TEST` | `PRODUCTION` | hanya environment proses (tidak dibaca dari `.env`) |
| `CAREERPILOT_TEST_SPREADSHEET_ID` | wajib | tidak dipakai | environment proses, lalu `.env` |
| `CAREERPILOT_SPREADSHEET_ID` | tidak dipakai | wajib | environment proses, lalu `.env` |
| `CAREERPILOT_VERIFY_FAILURE` | opsional, `1` menyimulasikan error tak terduga | diabaikan | environment proses |

ID spreadsheet tidak disimpan di kode. Worker hanya menyimpan SHA-256 dari ID TEST
dan ID production (`TEST_ID_SHA256`, `PRODUCTION_ID_SHA256`) dan menolak ID yang
hash-nya tidak cocok dengan mode aktif, sehingga mode TEST tidak dapat diarahkan ke
sheet production dan sebaliknya. Model tidak dapat memilih target: tool tidak punya
parameter `spreadsheet_id`, dan argumen yang tidak dikenal ditolak.

Variabel harus tersedia di environment **proses gateway Hermes**; mengubah shell
interaktif tidak memengaruhi gateway yang sedang berjalan. Variabel `CAREERPILOT_*`
lain yang tidak ada di tabel ini diabaikan dan ditandai oleh `--selfcheck`.

### Mode TEST: sandbox prefiks "Contoh "

Dalam mode TEST, worker selalu (tanpa bisa dimatikan lewat env) membatasi diri pada
perusahaan yang namanya diawali kata **`Contoh` diikuti spasi dan nama**, misalnya
`Contoh Grab` atau `Contoh Tokopedia`. Perbandingan memakai satu fungsi
(`is_test_company`) yang sama dengan pencocokan baris Application Manager: huruf
besar/kecil diabaikan dan spasi berlebih dirapatkan, jadi `contoh  GRAB` cocok
dengan `Contoh Grab`. `Contoh` saja, `ContohGrab`, atau `Contohan Corp` **tidak**
termasuk sandbox.

- find/create/update/list dengan company di luar sandbox, atau update yang mengganti
  company ke luar sandbox, ditolak `VALIDATION_ERROR` sebelum manager dibuat.
- list, find, summary, deadlines, dan kandidat DUPLICATE/AMBIGUOUS hanya berisi
  baris sandbox; baris tanpa company dibuang.
- Semua field yang dapat ditulis boleh dipakai (termasuk tanggal, notes, next action).
  Kolom formula N/O, field yang tidak dikenal, dan sel berformula tetap ditolak.
- Mode PRODUCTION tidak terkena filter ini.

### Self-check

`--selfcheck` memeriksa konfigurasi tanpa membuat client Sheets dan tanpa membaca
data. Output berisi mode aktif, ada/tidaknya tiap variabel (true/false, tanpa nilai),
variabel `CAREERPILOT_*` yang tidak dikenal (nama saja), prefiks sandbox, dan
**8 karakter pertama SHA-256** dari ID target beserta kecocokannya dengan hash yang
dipin. Exit code 0 jika konfigurasi valid, 1 jika tidak.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_tool_worker.py --selfcheck
```

Self-check membaca environment shell tempat ia dijalankan. Untuk memeriksa
konfigurasi gateway, jalankan dengan environment yang sama dengan proses gateway.

### Deskripsi tool untuk model

Deskripsi di `hermes_plugin/__init__.py` memuat petunjuk dropdown, format tanggal
`YYYY-MM-DD`, format `changes` (hanya field yang diubah; `""` mengosongkan field
opsional, company/position tidak dapat dikosongkan), aturan "tanya pengguna, jangan
pilih sendiri" untuk AMBIGUOUS/DUPLICATE, serta aturan pemilik:

- create: position wajib ditanyakan bila tidak disebut; "sudah daftar/melamar"
  berarti status `Applied` dengan applied date dikosongkan (server mengisinya, lihat
  di bawah); "magang" berarti type `Internship`.
- update: "dipanggil/diundang interview" berarti status `Interview` **dan**
  `interview_date` dalam satu panggilan (contoh
  `{"status": "Interview", "interview_date": "2026-12-10"}`); "final interview" berarti
  `Final Interview`; tes teknis berarti `Technical Test` (+ `test_start`/`test_deadline`
  bila disebut); assessment berarti `Assessment`. Alasannya (dari pemilik, sesuai
  sheet Panduan): formula Next date / Time alert di sheet memakai `interview_date`
  hanya untuk status Interview/Final Interview dan `test_start`/`test_deadline` hanya
  untuk Technical Test/Assessment. Teks formula tidak ada di repository sehingga aturan
  ini belum terverifikasi dari kode. Perhatikan bahwa `get_upcoming_deadlines` di
  Application Manager **tidak** bergantung pada status (hanya mengecualikan status
  tertutup), jadi tool itu dan kolom Next date bisa berbeda untuk baris yang statusnya
  tidak sesuai.

### Default applied date

Hanya untuk `create_application`: jika status (setelah normalisasi spasi dan huruf)
sama dengan `Applied` dan `applied_date` tidak diisi (tidak ada atau kosong/spasi),
worker mengisinya dengan tanggal hari ini di UTC+7 (`JAKARTA` dari Application
Manager, tanpa `tzdata`) **sebelum** manager dipanggil, sehingga nilainya melewati
validasi, sandbox, dan readback yang sama. Tanggal dari model selalu diutamakan, dan
tanggal tidak valid dari model ditolak, bukan diganti. Tidak berlaku untuk update atau
status lain. Tanggal yang diisi muncul di `data.changes.applied_date` dan di kunci
`defaults_applied` pada hasil, agar agent menyebutkannya kepada pengguna. Berlaku di
mode TEST dan PRODUCTION.

### Kolom sensitif disembunyikan dari model

Model bot adalah layanan pihak ketiga, jadi nilai kolom `offer_salary` ("Offer / salary") dan `recruiter_contact` ("Recruiter / contact") tidak pernah sampai ke sana. Penyaringan terjadi di `hermes_plugin.handler` (`hide_sensitive`), satu pintu untuk semua tool: jawaban akhir worker disaring di seluruh kedalaman (daftar, `changes`, `before`/`after`, `candidates`), kunci berupa nama field atau label sheet dalam huruf apa pun. Nilai terisi menjadi tepat `[tersembunyi]` (tanpa masking sebagian); nilai kosong tetap kosong, sehingga model masih bisa membedakan terisi/kosong. Salinan nilai itu di teks lain (mis. pesan error, atau nilai yang dikirim model sendiri) juga diganti; nilai di bawah 3 karakter tidak dicari di teks bebas. Worker tidak berubah: penulisan dan verifikasi baca-ulang memakai nilai asli, dan sheet menyimpan nilai asli. Berlaku di TEST dan PRODUCTION. Konsekuensi: setelah `update`, `find` hanya membuktikan kolom itu terisi, bukan isinya; pemilik membuka sheet untuk melihat isi. Plugin hasil edit harus disalin ulang ke profil Hermes (bandingkan SHA-256; preflight tahap E melaporkan selisihnya).

### Lock, error, dan rollback

Create/update memegang lock file Windows lintas proses selama pembacaan, validasi,
write, dan pembacaan ulang. Lock hanya mencakup worker CareerPilot yang menggunakan
folder project yang sama; CLI Application Manager langsung dan perubahan/sorting
manual tidak mengikuti lock. Tidak ada retry otomatis saat write tidak pasti; baca
ulang spreadsheet sebelum mencoba lagi. Handler mengembalikan error generik jika
worker gagal atau timeout agar credential/payload error tidak terekspos.

Untuk rollback, jalankan `& $hermes -p careerpilot plugins disable careerpilot`;
perintah Hermes dapat memberitahukan gateway bahwa perubahan berlaku pada sesi
berikutnya. Folder plugin profil dapat dihapus secara manual setelah dinonaktifkan;
source dalam project tetap tersedia. Jangan menghapus data spreadsheet TEST tanpa
meninjau record uji yang ada.

## Reminder Telegram — Phase 3

`careerpilot_reminder.py` mengirim ringkasan pagi lewat Telegram **tanpa model AI**. Desain dan alasan: `DESAIN_REMINDER.md`.
Hanya membaca Sheets (scope read-only), fail-closed seperti worker (`CAREERPILOT_TOOL_ENV` dari process env, hash ID sheet), dan di TEST hanya baris "Contoh ".

Aturan (tanggal date-only, hari dihitung di UTC+7): Interview/Final Interview dan Test deadline di H-3, H-1, H-0; Test start di H-1, H-0; Follow-up hanya H-0 (untuk semua status terbuka).
Status Accepted/Rejected/Withdrawn/Closed tidak pernah memicu pengingat. Satu pesan per hari, hanya bila ada isi. Pesan TEST diawali `[TEST]`;
pesan interview di hari H menyebut jam belum tercatat dan meminta cek email/undangan. Isi pesan hanya perusahaan, posisi, jenis, tanggal (tanpa gaji, kontak, catatan, URL).

```powershell
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --setup-token     # token bot (input tersembunyi) -> "token tersimpan"
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --setup-chat-id   # ketik chat ID (tersembunyi), tanpa menghubungi Telegram -> "chat tersimpan"
$env:CAREERPILOT_TOOL_ENV = 'TEST'
.\.venv\Scripts\python.exe -B careerpilot_reminder.py                   # dry-run (default): cetak pesan, tidak kirim
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --dry-run --today 2026-12-09
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --send            # kirim sungguhan
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --print-task-script   # cetak skrip Task Scheduler (tidak mendaftarkan)
```

- **Satu bot untuk semua** (keputusan pemilik): token bot Hermes ditempel manual lewat `--setup-token`; kode reminder tidak membaca file di profil Hermes. `sendMessage` aman berdampingan dengan polling Hermes, tetapi `getUpdates` tidak: bisa gagal HTTP 409 dan mengonsumsi update milik Hermes. Karena itu simpan chat ID dengan **`--setup-chat-id`** (untuk chat pribadi, chat ID = user ID Telegram pemilik; grup memakai angka negatif). `--setup-chat` (getUpdates) tetap ada, tetapi menampilkan peringatan dan hanya lanjut bila diketik `YA` (default batal); jangan dipakai dengan token bot yang sedang berjalan.
- **Secret**: `%LOCALAPPDATA%\careerpilot-reminder\telegram.env` (atau path di `CAREERPILOT_REMINDER_SECRETS`), harus di luar proyek dan profil Hermes. Folder dibatasi ke pengguna saat ini lewat `icacls` sebelum file ditulis. Variabel: `CAREERPILOT_REMINDER_BOT_TOKEN`, `CAREERPILOT_REMINDER_CHAT_ID`. Pakai bot baru khusus reminder.
- **State** (di folder proyek, di-gitignore): `.careerpilot-reminder-sent.jsonl` (kunci idempotensi, tanpa nama perusahaan), `.careerpilot-reminder-state.json` (hitungan gagal), `.careerpilot-reminder.lock`, `.careerpilot-reminder.log` (tanpa secret/nama).
- **Catch-up**: bila terlewat, hanya offset terkecil yang jatuh tempo yang dikirim. Tanggal/status berubah membuat kunci baru. Dua kali jalan atau dua proses tidak mengirim ganda.
- **Gagal**: exit code 1 konfigurasi, 2 Sheets, 3 Telegram, 4 tak terduga. Setelah 3 kegagalan `--send` beruntun, satu pesan peringatan singkat dikirim; sukses mereset hitungan.
- **Task Scheduler**: `--print-task-script` mencetak skrip PowerShell (harian 07:00 + saat logon, `StartWhenAvailable`, restart 2x tiap 10 menit, wrapper `run_reminder.cmd` yang mengatur `CAREERPILOT_TOOL_ENV`). Pemilik menjalankannya sendiri; kode tidak mendaftarkan apa pun.
- Belum diverifikasi dengan Sheets/Telegram nyata: lihat tabel "Status verifikasi".

## Email intelligence: uji kelayakan Gmail (read-only)

`careerpilot_mail_probe.py` hanya menguji akses Gmail; belum ada ekstraksi atau penulisan. Hanya library standar (tanpa dependensi baru).
Scope tunggal `gmail.readonly` (akun utama pemilik, klien OAuth Desktop). Scope ini mencakup seluruh kotak masuk; mitigasinya ada di kode:
satu-satunya panggilan Gmail adalah GET `messages.list` dan GET `messages.get` (`format=metadata`, header From/Subject/Date), jalur lain ditolak,
scope token diperiksa tiap pemakaian, tidak ada log, dan output hanya ke terminal.

File di `%LOCALAPPDATA%\careerpilot-mail\` (di luar proyek dan profil Hermes): `client_secret.json` (dibaca, tidak pernah dicetak) dan `token.json`
(folder dikunci ke pengguna saat ini lewat `icacls` sebelum token ditulis).

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --authorize   # login browser -> "otorisasi berhasil"
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --status      # token, scope, refresh token, kedaluwarsa, uji refresh
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --list        # 5 email INBOX terbaru: Date | From | Subject, plus waktu
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --revoke      # cabut di Google lalu hapus token.json

# Melihat email rekrutmen (hanya header) sebagai bahan merancang filter:
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --search                          # 90 hari terakhir, maksimal 30 email, kueri kata kunci bawaan
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --search --days 180 --max 50      # rentang dan jumlah lebih besar (--days 1-365, --max 1-50)
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --search --query "from:hr newer_than:30d"   # mengganti kueri bawaan (dikirim sebagai q, di-URL-encode)
```

`--search` memanggil `messages.list` (parameter `q`, `maxResults`) lalu `messages.get` dengan `format=metadata` dan tepat lima header: From, Subject, Date, List-Unsubscribe, Authentication-Results.
Tidak ada body, snippet, atau lampiran. Header List-Unsubscribe dan Authentication-Results tidak pernah dicetak mentah; yang tampil hanya turunannya.
Contoh baris (tanggal diambil dari `internalDate`, WIB):

```
2026-12-07 09:12 | jobs.example.com (Rina HR) | Undangan Interview | unsub=ya | pass/pass/pass
```

Kolom terakhir adalah spf/dkim/dmarc: `pass`, `fail` (termasuk softfail), `none` (netral, none, error sementara), atau `tidak ada` (tidak tertera di header). Ringkasan di akhir: jumlah hasil, perkiraan total Gmail, 10 domain pengirim teratas, dan waktu eksekusi.
Semua panggilan memakai satu koneksi HTTPS keep-alive per host (tanpa thread), termasuk `--list`. Parameter selain `q`, `maxResults`, `format`, `metadataHeaders`, dan `fields` (hanya string tetap yang mempersempit respons) ditolak.

`invalid_grant` pada `--status`/`--list`/`--search` berarti otorisasi harus diulang (`--authorize`). Belum diuji dengan akun Gmail nyata (lihat "Status verifikasi").

## Email intelligence: pengumpul inkremental (tahap A)

`careerpilot_mail_collector.py` mengumpulkan metadata email baru ke antrean lokal untuk tahap berikutnya (klasifikasi belum ada). Tidak ada impor email lama:
hanya email yang masuk setelah titik awal (`--init`). Tidak membaca body/snippet/lampiran, tidak memakai model, tidak menyentuh Sheets/Telegram.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_collector.py --init --since-days 7   # sekali; kursor = sekarang dikurangi N hari (0-30, default 0); ditolak jika state sudah ada
.\.venv\Scripts\python.exe -B careerpilot_mail_collector.py --run                   # ambil email baru: hanya hitungan (baru, duplikat, gagal), waktu, kursor
.\.venv\Scripts\python.exe -B careerpilot_mail_collector.py --show-queue --limit 20 # metadata antrean ke terminal saja (default 20 terakhir)
.\.venv\Scripts\python.exe -B careerpilot_mail_collector.py --status                # jumlah antrean, kursor, run terakhir, kegagalan beruntun, ukuran state
```

- Lokasi: `%LOCALAPPDATA%\careerpilot-mail\` (folder dikunci ke pengguna saat ini sebelum file ditulis): `state.json` (kursor, ID yang sudah diproses maks. 5000, run terakhir, kegagalan beruntun), `queue.jsonl` (maks. 2000 baris), `collector.lock`.
- Kueri: `in:inbox -from:me after:<kursor - 1 jam> ( A OR B OR C )`; tanda kurung memastikan `-from:me` dan `after` berlaku untuk ketiga klausa. Sistem hanya mengurus perkembangan lamaran; konfirmasi lamaran dan digest lowongan disaring di tahap B, bukan di kueri. Klausa:
  A. `subject:(...)` kata subjek (application, interview, status, offer, kontrak, dst.);
  B. frasa isi email dalam tanda kutip (mis. "next steps", "unfortunately", "kandidat lain", "offer letter"): penolakan dan kabar lanjutan sering bersubjek hambar. Dicocokkan di sisi server Gmail; tidak ada body yang dibaca atau diunduh;
  C. `from:(careers OR recruiter OR hiring OR hrd OR ...)`: pengirim bagian rekrutmen, juga untuk subjek hambar.
  Konstanta ada di `careerpilot_mail_collector.py` (`SUBJECT_WORDS`, `PHRASES`, `SENDERS`); panjang kueri 743 karakter (batas 1000).
- `--preview [--days N]` (N 1-365, default 30): memakai kueri yang SAMA dengan `--run` tetapi `after` = sekarang dikurangi N hari. Tanpa kursor; tidak menulis state, antrean, atau lock; log hanya hitungan. Menampilkan maks. 50 email terbaru (format `--show-queue`), jumlah total yang cocok, dan waktu. Dipakai untuk menguji kueri (recall dan noise) sebelum `--init`/`--run`.
- Lainnya: kata kunci subjek di atas; maks. 200 email per run (sisa diambil di `--run` berikutnya). Email diambil dari yang terlama; kursor hanya maju sampai email terakhir yang berhasil disimpan dan tidak pernah melewati email yang gagal.
- Antrean penuh: berhenti menambah dan melapor; baris lama tidak dibuang. State/antrean rusak: perintah gagal, tidak ada inisialisasi ulang otomatis.
- Reset manual: tutup semua run, hapus `state.json` dan `queue.jsonl` di folder di atas, lalu `--init` lagi.
- Privasi: yang disimpan lokal hanya message_id, waktu, domain pengirim, nama pengirim (dipotong), subjek (dipotong 200), ada/tidaknya List-Unsubscribe, dan verdict spf/dkim/dmarc; tanpa alamat email lengkap, body, snippet, atau header mentah. Log `.careerpilot-mail-collector.log` (gitignored) hanya berisi waktu, hitungan, dan kode error.

## Email intelligence: triase metadata (tahap B)

`careerpilot_mail_triage.py` memberi label pada item `queue.jsonl` dengan aturan deterministik (regex pada subjek, sufiks domain pengirim, nama pengirim). Tanpa jaringan, tanpa Gmail, tanpa body, tanpa model; `queue.jsonl` hanya dibaca. Hasil: `%LOCALAPPDATA%\careerpilot-mail\triage.jsonl` (message_id, label, rule_id, hasil ekstraksi, flag; tanpa subjek penuh/pengirim). Idempotent per message_id. File rusak: gagal tertutup, tidak diproses ulang otomatis. Log `.careerpilot-mail-triage.log` hanya hitungan.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_triage.py --triage                      # proses item baru; cetak hitungan per label dan per aturan
.\.venv\Scripts\python.exe -B careerpilot_mail_triage.py --report                      # hitungan + baris NEEDS_REVIEW, UNMATCHED, AUTH_FAIL (format --show-queue)
.\.venv\Scripts\python.exe -B careerpilot_mail_triage.py --triage --retriage                                         # hitung ulang SEMUA item queue dengan aturan saat ini (ganti triage.jsonl secara atomik)
.\.venv\Scripts\python.exe -B careerpilot_mail_triage.py --show --label PROGRESS --limit 20   # label | rule_id | status_hint | perusahaan | posisi | tanggal | flag
```

Label: `PROGRESS` (undangan interview/tes/assessment, hasil/status, penolakan; membawa status_hint, company, role, event_date, reminder, body_needed), `CONFIRMATION`, `INFO`, `IGNORE_NOISE`,
`NEEDS_REVIEW` (kata kunci kuat tanpa template, atau template PROGRESS dari domain palsu dengan `spoof_suspect`), `AUTH_FAIL` (spf/dkim/dmarc ada yang fail; tidak diproses lebih lanjut), `UNMATCHED`.
`auth_weak` = salah satu spf/dkim/dmarc "none"/"tidak ada" (bukan kegagalan). Urutan: AUTH_FAIL, PROGRESS, CONFIRMATION/INFO, IGNORE_NOISE, kata kunci kuat, UNMATCHED.
Template PROGRESS milik platform hanya berlaku dari domainnya (cocok jika sama atau berakhir `.<sufiks>`): LinkedIn `linkedin.com`, Glints `glints.com`, Dealls `dealls.com` dan `kantorku.id` (pengirim aslinya `notification.kantorku.id`), Wellfound `wellfound.com`.
Noise Jobstreet: pengirim `e.jobstreet.com` (persis atau subdomain; `jobstreet.com` biasa tidak ikut) diabaikan apa pun subjeknya, dan subjek berisi `[Kamu kandidat kuat!]`, `[Kandidat yang sangat kuat]`, `+ N lowongan`, `masih menerima lamaran`, atau `Peringatan Pekerjaan` diabaikan dari domain mana pun; template PROGRESS tetap menang karena urutan evaluasi.
Konfirmasi tambahan: `C_ROADMAP` ("Thanks for putting C on your roadmap") dan `I_WELCOME` ("Welcome to the ... Careers Portal", "Account Activation (Aktivasi Akun)").
`--triage` biasa idempotent: item yang sudah ada di triage.jsonl tidak disentuh, jadi aturan baru tidak berlaku untuk mereka. Jalankan `--triage --retriage` setelah mengubah aturan; hanya hitungan yang dicetak (diproses, baru, label_berubah), baris triase yang queue-nya sudah tidak ada dipertahankan.
Domain platform tidak pernah dibuang per domain; aturan memakai pola subjek. Tanggal acara hanya diambil dari subjek jika tepat satu tanggal bernama bulan lengkap dengan tahun dan hari-minggunya (bila ada) cocok; selain itu kosong (tidak menebak).

Menambah aturan: tambahkan satu baris `R('ID_BARU', 'LABEL', r'^pola subjek', ('sufiks.domain',), ...)` di daftar `RULES` (letakkan sebelum aturan yang lebih umum dalam label yang sama; urutan antar label ditentukan `STAGES`),
lalu tambahkan minimal satu baris (subjek fiktif "Contoh ...", domain, label, rule_id, ekstraksi) ke `CASES` di `test_mail_triage.py` (ada tes yang menuntut setiap aturan punya kasus), dan jalankan `python -B -m unittest discover`.

## Email intelligence: pembaca isi lokal (tahap C1)

`careerpilot_mail_extract.py` membaca isi HANYA email yang berlabel `PROGRESS` di `triage.jsonl` (label lain tidak pernah diambil isinya). Tanpa model; status ditentukan oleh kalimat tetap yang konservatif, dan yang tidak yakin berstatus `Unknown` (bahan tahap C2). Hasil hanyalah usulan; tahap ini tidak menulis ke Sheets.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_extract.py --extract                  # ambil isi email PROGRESS yang belum diekstrak; cetak hanya hitungan
.\.venv\Scripts\python.exe -B careerpilot_mail_extract.py --show-extractions --limit 20   # id(8) | extractor | status | perusahaan | posisi | applied_on | flag | evidence
```

- Jalur ke Gmail: hanya `gmail_get_body` di probe (GET `users/me/messages/<id>` dengan `format=full` dan satu string `fields` tetap: id, internalDate, mimeType/body(data,size) dan parts bersarang; ID harus ada di triase berlabel PROGRESS dan dicek ulang di dalam fungsi). Allowlist lain tidak dilonggarkan: `format=full` ditolak di endpoint list, bersama `metadataHeaders`, atau dengan `fields` lain. Tidak ada panggilan attachments.
- Pengolahan (stdlib): text/plain DAN text/html dianalisis terpisah (pipeline sama, tiap sumber diputuskan sendiri) lalu digabung (lihat "Penggabungan dua sumber"); HTML -> teks dengan teks tersembunyi dibuang (lihat "Teks tersembunyi di HTML"); bagian berlampiran (filename), bagian > 200 KB, dan parts lebih dalam dari 3 tingkat dilewati; NFKC, karakter kontrol/zero-width dibuang, URL menjadi `<url>`; teks dipotong di penanda boilerplate pertama (rekomendasi lowongan, footer) lalu maks. 3000 karakter. Isi email hanya ada di memori: tidak disimpan, tidak dicetak, tidak dicatat di log.
- Status: `Rejected` hanya dengan frasa kuat (mis. "will not be moving forward", "regret to inform you", "tidak melanjutkan", "belum sesuai", "kandidat lain"); `Offer` hanya dengan "pleased to offer", "offer letter", "job offer", "penawaran kerja". "Unfortunately"/"sayangnya" saja tidak cukup. Sinyal bertentangan (penolakan + undangan/offer) atau kalimat kondisional -> `Unknown` + flag `conflict`. Nama perusahaan dari triase harus muncul di teks, kalau tidak `Unknown` + flag `mismatch`. Glints "belum sesuai" -> `Rejected` dengan evidence dari subjek (`evidence_source=subject`) walau isi gagal diambil (`body_unavailable`).
- `applied_on` dari "Applied on <Mon D>"/"<D Mon>" dengan tahun dari tanggal email (tahun sebelumnya jika tanggalnya lebih besar); selain itu kosong. `evidence` (maks. 200 karakter) selalu potongan literal dari teks.
- Berkas: `extractions.jsonl` di `%LOCALAPPDATA%\careerpilot-mail\` (message_id, extractor_id/version, status_hint, source, company, role, applied_on, evidence, evidence_source, flags, created_at). `source` = `plain`/`html` (sumber penentu; `null` bila Unknown atau dari subjek Glints). Idempotent per message_id + versi ekstraktor; `EXTRACTOR_VERSION = 2`: baris versi 1 dihitung ulang di `--extract` berikutnya dan digantikan (bukan ditambah). Gagal ambil isi: tidak ada baris, dicoba lagi di run berikutnya. Berkas rusak: berhenti, tidak dibangun ulang. Log `.careerpilot-mail-extract.log`: hitungan dan kode error.

### Diagnosis pengolahan teks: `--diagnose`

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_extract.py --diagnose <awalan-id>   # 6-16 karakter hex; harus cocok tepat SATU baris triase PROGRESS
```

Mengambil isi satu email (lewat `gmail_get_body`, aturan keamanan yang sama) dan mencetak ke terminal HANYA angka dan nama konstanta, tanpa satu pun potongan isi, subjek, atau pengirim; tidak menulis berkas dan log hanya berisi "diagnose dipanggil=1". Isinya: pohon MIME (kedalaman, mimeType, ukuran, filename ya/tidak, data ya/tidak, dipilih atau dilewati beserta alasan), jenis bagian terpilih dan panjang mentah, hitungan kelas karakter dan karakter tak terlihat (U+034F, U+200B..U+200F, U+2060, U+FEFF, U+00AD), panjang teks setelah tiap tahap (tanpa tak-terlihat, NFKC, rapat, potong boilerplate, batas 3000), offset kemunculan pertama tiap penanda boilerplate dan penanda yang dipakai memotong, ya/tidak plus offset tiap frasa kunci, "applied on", dan nama perusahaan (diperiksa sebelum dan sesudah pemotongan+batas), lalu keputusan akhir.

Per sumber (plain dan html, masing-masing dengan pohon angkanya sendiri) dicetak: panjang mentah, jumlah elemen dan karakter tersembunyi yang dibuang (HTML), panjang tiap tahap, offset penanda/frasa/"applied on"/perusahaan, dan hasil sumber itu; lalu satu baris keputusan gabungan (status, sumber penentu, flags, alasan). Semuanya angka dan nama konstanta.

Kode alasan keputusan gabungan: `DECIDED_BY_PLAIN` / `DECIDED_BY_HTML` (hanya satu sumber punya frasa kuat), `BOTH_AGREE` (kedua sumber sepakat), `SOURCE_CONFLICT` (kedua sumber kuat tetapi berbeda status), `STRONG_REJECT` / `STRONG_OFFER` (alasan satu sumber, tampil di bagian per-sumber), `NO_STRONG_PHRASE` (tidak ada frasa kuat), `BOILERPLATE_CUT_BEFORE_PHRASE` (frasa ada sebelum pemotongan tetapi terpotong sebagai boilerplate), `PHRASE_BEYOND_3000_CAP` (frasa ada tetapi di luar 3000 karakter), `COMPANY_MISMATCH` (nama perusahaan triase tak ada di teks sumber mana pun), `CONFLICT` (sinyal bertentangan atau kalimat kondisional di salah satu sumber), `EMPTY_BODY` (teks kosong setelah pembersihan), `NO_TEXT_PARTS` (tidak ada bagian teks yang bisa dibaca), `EVIDENCE_UNVERIFIED` (evidence bukan potongan literal).

Aturan pengolahan teks: urutan decode -> buang karakter tak terlihat dan kontrol -> NFKC -> ganti URL -> rapatkan semua jenis spasi -> potong boilerplate -> batas 3000 (dihitung setelah pembersihan). HTML diubah ke teks dengan spasi di setiap batas elemen (termasuk tag void seperti `<br>` dan tag yang tidak ditutup). Kedua sumber selalu diproses; tidak ada lagi pemilihan "salah satu" berdasarkan panjang. Penanda boilerplate hanya memotong pada kemunculan yang didahului minimal 200 huruf/angka teks bersih (`MIN_CUT_MEANINGFUL`); kemunculan lebih awal (mis. "Help Center"/"Unsubscribe" di header) diabaikan. Tradeoff: email yang sangat pendek (isi utama < 200 huruf/angka sebelum rekomendasi) tidak dipotong, sehingga rekomendasi/footer ikut terbaca; hasilnya tetap dijaga cek perusahaan, deteksi konflik, dan evidence literal.

### Penggabungan dua sumber (EXTRACTOR_VERSION 2)

Latar belakang: pada email LinkedIn asli bagian text/plain hanya berisi kerangka pendek sementara paragraf keputusan ada di HTML; aturan lama (pilih satu sumber) gagal. Sekarang:

- Satu sumber punya frasa kuat, yang lain Unknown -> sumber kuat menang (`DECIDED_BY_*`); evidence dan `source` dari sumber itu, dan flag sumber lain tidak ikut.
- Keduanya kuat dan sama -> `BOTH_AGREE` (evidence/source dari plain). Kuat tetapi berbeda status -> `Unknown` + flag `conflict` (`SOURCE_CONFLICT`). Salah satu sumber sudah bertanda `conflict` (mis. penolakan + undangan) -> `Unknown` + `conflict`, walau sumber lain bersih.
- `applied_on` dari sumber mana pun yang memilikinya; dua tanggal berbeda -> `null` + flag `applied_conflict`.
- Tidak ada yang kuat -> `Unknown`; flag kedua sumber digabung. Cek perusahaan (`mismatch`) dan evidence literal berlaku per sumber.

### Teks tersembunyi di HTML

Karena HTML kini ikut menentukan status, teks yang tidak terlihat pembaca dibuang sebelum dianalisis (agar pengirim tidak bisa menyelipkan "pleased to offer" tersembunyi). Parser stdlib berbasis tumpukan; keraguan = tersembunyi. Dibuang: `head`/`title`/`script`/`style`/`noscript`/`template`, komentar HTML, atribut `hidden`, `aria-hidden="true"`, dan style (tanpa peduli huruf besar/spasi/`!important`/komentar CSS) `display:none`, `visibility:hidden|collapse`, `opacity:0`, `font-size:0`, `max-height:0`, `height:0` + `overflow:hidden`, `width:0`, `mso-hide:all`. Elemen turunan mewarisi; nesting > 200 tingkat, tag rusak (tidak berakhir `>` atau nama atribut sampah), dan potongan tag mentah yang tak selesai dianggap tersembunyi (sisa dokumen setelahnya dibuang). Hitungan elemen/karakter yang dibuang (termasuk turunan) muncul di `--diagnose`.

Tradeoff yang disengaja (arah aman: jadi `Unknown`, bukan salah status): teks sah setelah tag rusak atau `<p style="display:none">` yang tidak ditutup ikut hilang; teks literal `&lt;tag` di isi bisa menyembunyikan sisa dokumen. TIDAK tertangani: teks putih di atas putih, font kecil tapi bukan nol, penempatan di luar layar, `text-indent`, dan escape CSS. Perbedaan tafsir antara parser stdlib dan peramban untuk HTML yang sangat rusak mungkin ada.

## Email intelligence: usulan perubahan (tahap D1)

`careerpilot_mail_proposals.py` mengubah hasil ekstraksi (`extractions.jsonl`) menjadi USULAN perubahan status dan mengirimnya ke Telegram untuk disetujui pemilik. Tanpa model dan tanpa Gmail. Pembuatan usulan (D1) hanya membaca tracker lewat `list_applications`; satu-satunya penulisan ke Sheets ada di D2 (`apply`). Penerapan usulan ke tracker adalah tahap D2 (bagian "Persetujuan usulan" di bawah).

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --run              # DRY-RUN (default): pratinjau, kode tampil XXXX, tidak ada yang disimpan/dikirim
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --run --send       # simpan + kirim (maks. 5 pesan usulan per eksekusi)
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --list             # id | perusahaan | status lama -> baru | state | umur
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --show 3           # detail (tanpa kode)
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --cancel 3         # batalkan usulan new/sent
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --make-demo D:\data\mail-demo   # mode TEST saja
```

Alur `--run --send`: baca tracker (baca-saja; header kolom harus sesuai, kalau tidak berhenti) -> tandai usulan lewat 7 hari sebagai `expired` -> cocokkan tiap ekstraksi -> untuk tiap usulan: buat kode 4 karakter di memori, simpan salt + SHA-256 (state `new`), kirim, lalu state `sent`. Kirim gagal: state tetap `new`, kode tidak pernah terkirim, dan eksekusi berikutnya membuat kode BARU (usulan `new` dievaluasi ulang; yang sudah tak relevan menjadi `cancelled`). Kode asli hanya ada di memori dan payload Telegram: tidak di disk, log, atau terminal. Satu pesan Telegram per usulan (tanpa `parse_mode`, tidak pernah digabung); balasan yang diharapkan `setuju <id> <kode>` atau `tolak <id>`. Isi perubahan hanya berasal dari tracker + ekstraksi, bukan dari bot.

Aturan usulan:
- Hanya ekstraksi `Rejected`/`Offer` (versi ekstraktor terbaru per message_id), tanpa flag `conflict`/`mismatch` dan dengan bukti. Selain itu (Unknown, bertanda, tak cocok, ambigu, diblokir) tanpa kode -> "catatan manual": SATU pesan ringkasan per eksekusi (maks. 15 baris; hanya perusahaan, posisi, alasan singkat, nomor baris bila ambigu; tanpa kutipan), dicatat di `proposal_notes.jsonl` agar tidak berulang. Tidak pernah membuat baris baru di tracker.
- Perusahaan: NFKC, huruf kecil, tanda baca dibuang, kata PT/CV/Tbk/Inc/Ltd/LLC/Co/Corp dibuang; teks dalam kurung menjadi alias (kedua nama diterima). Cocok bila sama persis, atau semua token bermakna (panjang >= 2) dari nama yang lebih pendek termuat di nama lain dan nama pendek itu punya >= 2 token bermakna. Posisi: normalisasi sama, bagian dalam kurung opsional; cocok bila sama atau salah satu memuat yang lain (batas token); kosong di salah satu sisi = diabaikan. Tanggal lamar: selisih <= 2 hari bila keduanya ada; kosong = diabaikan.
- Tepat satu baris cocok -> usulan; nol -> tak cocok (catatan manual); dua atau lebih -> ambigu (catatan manual + nomor baris).
- Status baris sudah sama -> NOOP (dibuang, hanya dihitung). Dari Applied/Screening/Technical Test/Assessment/Interview/Final Interview/On Hold -> boleh. Dari Draft, atau dari Offer ke Rejected -> boleh dengan peringatan di pesan. Rejected -> Offer, serta dari Accepted/Withdrawn/Closed atau status kosong/tak dikenal -> BLOCKED (catatan manual).
- Satu usulan aktif per (baris, status baru); email lain untuk pasangan yang sama hanya dihitung (`duplikat`). Satu message_id tidak pernah diusulkan dua kali.
- Mode TEST: ekstraksi non-"Contoh " dilewati dan dihitung (`bukan_contoh`), dan tracker disaring ke baris "Contoh ". Mode tidak jelas -> berhenti.

Model data (`proposals.jsonl` di `%LOCALAPPDATA%\careerpilot-mail\`, folder dikunci ACL sebelum ditulis, tulis atomik, kunci proses tunggal, rusak = berhenti): `proposal_id`, `message_id`, `state`, `tracker` (row, company, position, status, applied_date), `row_fingerprint` (SHA-256 nomor baris + perusahaan + posisi + status + tanggal lamar), `new_status`, `evidence` (disanitasi, <= 200), `email_date`, `flags`, `warnings`, `code_salt`, `code_hash`, `failed_attempts`, `created_at`, `sent_at`, `expires_at` (7 hari), `mode`.

| state | arti | berpindah ke |
|---|---|---|
| `new` | hash tersimpan, belum terkirim (atau kirim gagal) | `sent`, `cancelled`, `expired` |
| `sent` | terkirim, menunggu pemilik | `applied`/`declined` (D2), `cancelled`, `expired`, `locked` |
| `applied` / `declined` | selesai (D2) | - |
| `cancelled` | dibatalkan `--cancel`, atau usulan `new` yang sudah tak relevan | - |
| `expired` | lewat 7 hari (dicek di `--run --send` dan `verify_code`) | - |
| `locked` | 5 kode salah | - |

Fungsi bersama untuk D2 (diuji, belum dipanggil dari mana pun): `verify_code(deps, id, kode)` (perbandingan waktu-konstan; mengembalikan `OK`/`SALAH`/`TERKUNCI`/`KEDALUWARSA`/`STATE_SALAH`/`TIDAK_ADA`; salah dihitung, kesalahan ke-5 mengunci), `read_proposal(deps, id)` (tanpa salt/hash, dengan `row_fingerprint`), `set_state(deps, id, state_baru, state_asal)`, `row_fingerprint(record)`. D2 wajib membandingkan sidik jari dengan baris tracker saat ini sebelum menulis.

Log `.careerpilot-mail-proposals.log`: hanya hitungan dan kode galat. Kode keluar: 0 ok, 1 konfigurasi/berkas lokal, 2 Sheets, 3 Telegram, 4 tak terduga, 64 salah pakai.

Menguji ujung-ke-ujung tanpa menyentuh data nyata (mode TEST, tracker TEST berisi baris "Contoh ..."): `CAREERPILOT_TOOL_ENV=TEST`, lalu `--make-demo <folder yang namanya memuat "demo">` membuat `triage.jsonl` + `extractions.jsonl` palsu dari baris "Contoh ..." di tracker TEST (menolak menimpa), kemudian arahkan semua perintah ke folder itu dengan `$env:CAREERPILOT_MAIL_DIR = '<folder>'` (hanya diterima bila namanya memuat "demo"; probe/collector memakai aturan yang sama) dan jalankan `--run`, `--run --send`, `--list`. Pesan Telegram memakai awalan `[TEST]`.

Belum ada: pengiriman nyata ke Telegram/Sheets tidak pernah dijalankan dalam tes (semua fake).

Baris terakhir `--run` (dry-run maupun `--send`) selalu ringkasan satu baris: `ringkasan: usulan Rejected=a Offer=b | tidak cocok=c | status tidak jelas=d` (usulan baru yang terencana per status baru, sebelum batas 5 pesan per run; email tanpa baris tracker yang cocok; email dengan status tidak jelas). `--run` tanpa `--send` di PRODUCTION hanya membaca: tracker lewat `list_applications` (kredensial Sheets read-only), tanpa lock, tanpa file baru, tanpa Telegram.

### Pemberitahuan email progres (hanya notifikasi)

Email progres selain Rejected/Offer (undangan interview/tes/assessment, hasil umum) tidak diubah otomatis dan tidak diekstrak tanggalnya; pemilik hanya diberi tahu supaya tidak terlewat. Syarat sebuah email diberitahukan: kelas triage `PROGRESS` dengan kode `P_*` dari domain yang dikenal rule triage (`KNOWN_DOMAINS`, diuji sama dengan rule; domain dari `queue.jsonl`), atau `NEEDS_REVIEW` dari domain APA PUN (kecuali kode `SPOOF_SUSPECT`/`AUTH_FAIL`); status efektif bukan Rejected/Offer (ekstraksi terbaru, atau petunjuk triage bila belum diekstrak); umur email di bawah 30 hari; belum pernah diberitahukan. `N_*`, `C_*`, `I_*`, `UNMATCHED`, dan `P_*` dari domain tak dikenal tidak diberitahukan. Baris `NEEDS_REVIEW` dari domain di luar `KNOWN_DOMAINS` (termasuk domain tiruan seperti `evil-linkedin.com`) diberi akhiran ` (domain tidak dikenal)`, dan setiap pesan memuat kalimat tetap "Waspadai phishing: periksa pengirim, jangan klik tautan mencurigakan." sebelum kalimat penutup.

Pada `--run --send` dikirim SATU pesan per run (awalan `[TEST] ` di TEST): kalimat tetap "Ada email progres yang perlu dicek manual (tidak diubah otomatis):", maksimum 5 baris `- <id 8 karakter> | <domain> | <kode triage>` (tertua dulu), baris `+N lainnya` bila lebih (sisanya di run berikutnya), dan "Buka Gmail untuk detailnya; ubah tracker lewat chat bila perlu." Tanpa subjek, isi, nama, perusahaan, tautan, kutipan, atau kode. Id ditandai terkirim di `progress_notified.jsonl` (folder data email, ditulis atomik) HANYA setelah Telegram menerima pesan; kirim gagal berarti dicoba lagi di run berikutnya. Entri lebih tua dari 30 hari dibuang. Dry-run tidak mengirim dan tidak menulis; keluarannya memuat `perlu dicek manual=N`.

### Persetujuan usulan (tahap D2)

Pemilik menyetujui lewat Telegram dengan membalas `setuju <nomor> <kode>` atau `tolak <nomor>`. Bot (Hermes) hanya MENERUSKAN nomor dan kode yang diketik pemilik ke dua tool, `careerpilot_apply_email_proposal(proposal_id, code)` dan `careerpilot_decline_email_proposal(proposal_id)`; isi perubahan (status, baris, perusahaan) tidak pernah berasal dari bot: tidak ada parameternya, dan skema tool menolak parameter lain. Tiap tool menjalankan `careerpilot_tool_worker.py` sebagai subprocess (pola yang sama dengan tool tracker), yang memanggil `apply_proposal` / `decline_proposal` di `careerpilot_mail_proposals.py`.

Urutan pemeriksaan `apply` (semuanya di bawah satu kunci proses yang sama dengan pembuatan usulan, tulis atomik): input valid (nomor bilangan bulat positif; kode tepat 4 karakter alfabet kode setelah trim + huruf besar) -> usulan ada -> state `sent` -> mode usulan = mode saat ini -> belum lewat `expires_at` -> batas global 10 kode salah per jam (tanpa membandingkan kode bila tercapai) -> kode (waktu-konstan; salah menaikkan `failed_attempts` dan hitungan global, kesalahan ke-5 mengunci) -> baris tracker dibaca ulang (baca-saja) dan sidik jarinya harus sama -> tabel transisi D1 yang sama -> tulis TIGA field (allowlist `APPLY_FIELDS`: `status`, `result_date`, `next_action`) lewat jalur update worker (sandbox TEST, target terpin, `last_update` diisi server, baca-ulang pembuktian). `result_date` = tanggal hari penerapan (Asia/Jakarta, format ISO seperti kolom tanggal lain; tampilan "09 Des 2026" ditentukan format sel di sheet). `next_action` = teks tetap di kode (`NEXT_ACTIONS`): Rejected -> "Selesai - lamaran ditolak", Offer -> "Pertimbangkan dan putuskan tawaran"; tidak pernah dari email, model, atau input pengguna, dan menimpa isi lama. Kolom N/O (rumus) tidak pernah ditulis; `notes`, `priority`, dan field lain tidak disentuh. Setelah tulis, baris dibaca ulang: hanya ketiga field itu (dengan nilai yang diharapkan) plus `last_update` yang boleh berbeda (hasil rumus N/O diabaikan karena ikut status); selain itu hasilnya `WRITE_FAILED`, usulan tetap `sent`, dan tracker perlu diperiksa manual (percobaan ulang dengan kode yang sama akan terbaca `ALREADY_APPLIED` bila status sudah terlanjur berubah). Usulan bersifat sekali pakai: setelah `applied`, apply kedua ditolak. Gagal tulis: state tetap `sent`, `failed_attempts` tidak naik, dan kode yang sama boleh dicoba lagi. Tulisan yang terlanjur masuk tetapi state belum tersimpan (proses mati) dikenali sebagai `ALREADY_APPLIED` pada percobaan berikutnya.

| kode | arti |
|---|---|
| `APPLIED` / `DECLINED` | sukses (pesan menyebut perusahaan, posisi, dan perubahan status; hanya pada sukses) |
| `INVALID_INPUT` | nomor atau kode tidak berbentuk benar; tidak ada yang disentuh dan tidak ada baris audit |
| `PROPOSAL_NOT_FOUND` | tidak ada usulan dengan nomor itu |
| `NOT_PENDING` | state `new`, `declined`, atau `cancelled` |
| `ALREADY_APPLIED` | sudah diterapkan (atau baris sudah berstatus tujuan; usulan ditandai `applied` dengan alasan `already_applied`) |
| `LOCKED` | 5 kode salah; hanya `--reopen` oleh pemilik yang membuka jalan |
| `EXPIRED` | lewat 7 hari |
| `MODE_MISMATCH` | usulan dibuat untuk mode lain (TEST vs PRODUCTION) |
| `RATE_LIMITED` | 10 kode salah dalam satu jam di seluruh usulan; semua apply ditolak sampai jendela lewat |
| `BAD_CODE` | kode tidak cocok (selalu pesan yang sama, tanpa petunjuk dan tanpa sisa percobaan) |
| `STALE` | baris tracker berubah sejak usulan dibuat; usulan ditandai `expired` (alasan `row_changed`) |
| `BLOCKED` | transisi tidak diizinkan dari status saat ini; usulan tetap `sent`, tracker tidak diubah |
| `WRITE_FAILED` | penulisan gagal, tak terbukti, atau baca-ulang menemukan field lain yang berbeda / nilai tak sesuai; usulan tetap `sent` |
| `SHEETS_ERROR` / `CONFIG_ERROR` / `LOCAL_STATE_ERROR` | tracker tak terbaca / mode tak jelas / berkas lokal rusak (gagal tertutup) |
| `BUSY` | proses lain memegang kunci; coba lagi sebentar |
| `DEMO_DIR_IN_PRODUCTION` | env `CAREERPILOT_MAIL_DIR` terpasang di mode PRODUCTION; semua aksi usulan (juga `mail_dir()`/CLI) ditolak |
| `VALIDATION_ERROR` / `CONFIGURATION_ERROR` / `WORKER_ERROR` / `UNEXPECTED_ERROR` | dari lapisan worker/plugin: argumen asing atau kurang / mode tak jelas / worker gagal atau timeout / galat tak terduga |

`decline` hanya dari `sent`/`new`, tanpa kode, dan tidak membaca atau menulis tracker. Audit: `proposal_audit.jsonl` (satu baris per keputusan: waktu, nomor, aksi, hasil, mode; tidak pernah kode, perusahaan, kutipan, atau isi email). Batas global: `proposal_guard.json`. Kode asli hanya ada di memori selama pemeriksaan: tidak di disk, log, terminal, kembalian tool, atau audit.

Uji lewat terminal (TEST, kode diminta lewat `getpass`; kode tidak pernah lewat argumen):

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --apply 3      # meminta "Kode persetujuan" tersembunyi; mencetak "KODE: pesan"
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --reopen 3     # izin SATU KALI usulan baru (kode baru) untuk email yang sama
```
`--reopen` hanya untuk usulan `declined`/`expired`/`locked`/`cancelled` yang belum punya usulan aktif; usulan lama tidak berubah; `--run --send` berikutnya membuat usulan baru dan izin hangus. Uji lewat Telegram: jalankan `--run --send` (TEST), lalu balas bot `setuju <nomor> <kode>` / `tolak <nomor>`. Untuk uji TEST dengan folder demo, gateway Hermes perlu environment `CAREERPILOT_MAIL_DIR=<folder demo>` dan `CAREERPILOT_TOOL_ENV=TEST` pada prosesnya (worker mewarisi env gateway); hapus keduanya dan restart gateway sesudah uji. Plugin hanya aktif setelah `plugin.yaml` dan `__init__.py` disalin ke profil dan gateway di-restart; SOUL.md cukup `/new` + `/approve`. Catatan: nomor dan kode yang diketik pemilik tampil di riwayat chat Telegram dan mungkin di log sesi Hermes; kode sekali pakai dan terkunci setelah 5 kesalahan.


## Email intelligence: siklus terjadwal (tahap E)

`careerpilot_mail_cycle.py` menjalankan collector -> triage -> extract -> proposals berurutan, tiap tahap sebagai subproses `.venv\Scripts\python.exe` (timeout 10 menit per tahap), dan berhenti di tahap pertama yang gagal (exit bukan 0, exception, atau timeout). Tanpa model dan tanpa klien Telegram baru (memakai `careerpilot_reminder.Telegram`).

```powershell
$env:CAREERPILOT_TOOL_ENV = 'TEST'
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --cycle           # proposals dry-run
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --cycle --send    # --send hanya diteruskan ke tahap proposals
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --status          # sukses terakhir, gagal beruntun, tahap/kategori gagal, alert
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --preflight       # PASS/FAIL/WARN per cek; "SIAP" atau "BELUM SIAP: n FAIL"
```

Exit: 0 sukses (juga bila siklus lain memegang kunci), 1 konfigurasi (mode kosong/tidak dikenal = gagal tertutup; `CAREERPILOT_MAIL_DIR` ditolak di PRODUCTION), 2 ada tahap gagal, 4 tak terduga, 64 salah pakai. Kunci `cycle.lock` mencegah siklus bertumpuk; kunci lebih tua dari 60 menit diambil alih.

**Berkas** (folder data email, akses dibatasi ke pengguna): `cycle_status.json` (waktu sukses terakhir, gagal beruntun, tahap dan kategori gagal terakhir, alert terkirim) dan `careerpilot_mail_cycle.log` (rotasi 512 KB x 3). Log hanya berisi waktu, tahap, status, exit code, kategori error, dan hitungan; keluaran tahap dibaca di memori untuk menentukan kategori lalu dibuang, jadi tidak pernah masuk log, status, atau alert. Contoh baris: `tahap=collector status=gagal exit=1 kategori=AUTH_EXPIRED detik=1`.

**Alert Telegram:** pada kegagalan beruntun KE-3 dikirim SATU pesan (mode, tahap, kategori, sukses terakhir, saran satu baris); kegagalan ke-4 dst. tidak mengirim lagi. Bila pengiriman gagal, dicoba lagi pada siklus berikutnya. Sukses pertama sesudah alert mengirim satu pesan "pulih" dan menolkan penghitung. Kategori: `AUTH_EXPIRED` (invalid_grant/otorisasi dicabut atau token hilang: otorisasi Gmail perlu diperbarui di komputer), `NETWORK`, `TIMEOUT` (tahap dibunuh setelah 10 menit), `STAGE_ERROR`. Alert dikirim juga bila siklus berjalan tanpa `--send`.

**Jadwal:** `register_mail_cycle_task.ps1` (tidak dijalankan oleh proyek). Tugas `CareerPilot_MailCycle`, tiap 3 jam mulai 07:00 selama 15 jam, pengguna saat ini, StartWhenAvailable, boleh di baterai, IgnoreNew, batas 30 menit, jendela tersembunyi (pembungkus `.vbs` di `%LOCALAPPDATA%\careerpilot-mail-cycle` yang menetapkan `CAREERPILOT_TOOL_ENV` dan menunggu runner). `-Mode TEST` (default): tanpa `--send`; `-Mode PRODUCTION`: `--cycle --send`. Daftar ulang menimpa; `-Unregister` menghapus.

```powershell
.\register_mail_cycle_task.ps1 -Mode TEST
Start-ScheduledTask -TaskName CareerPilot_MailCycle
Get-ScheduledTaskInfo -TaskName CareerPilot_MailCycle | Select LastRunTime, LastTaskResult   # 0 = baik
.\register_mail_cycle_task.ps1 -Unregister
```

`--preflight` hanya membaca: mode, token Gmail (memanggil `careerpilot_mail_probe.py --status`, yang menguji refresh token dan menyimpan access token baru bila berhasil), folder data dan ACL, state collector (WARN bila PRODUCTION tetapi folder berisi antrean atau usulan TEST), SHA-256 plugin di profil Hermes, `CAREERPILOT_TOOL_ENV` di `Hermes_Gateway.vbs`/`.cmd`, label mode di SOUL.md, tugas `CareerPilot_MailCycle` dan `CareerPilot_Reminder`, umur sukses terakhir (WARN > 6 jam), serta toggle Hermes careerpilot (`auxiliary.background_review.enabled=false`, skill `job-application-tracking` terkunci; WARN bila `hermes.exe` tidak ada).

## Tests

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -v
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe test_connection.py   # manual, mengakses Google Sheets sungguhan
```

Pada 6 Desember 2026: **284 tests lulus** dan `pip check` tidak menemukan konflik.
Semua test offline: tanpa jaringan, credential, `.env` asli, LLM, atau Telegram.
`test_connection.py` hanya mengakses Google ketika dijalankan langsung, sehingga aman
saat test discovery.

- `test_application_manager.py`: Application Manager dengan Google Sheets API yang di-mock.
- `test_mail_collector.py`: pengumpul email (init, kursor, dedup, paginasi, kegagalan parsial, state rusak, lock, privasi log) dengan Gmail palsu.
- `test_mail_triage.py`: triase (80+ kasus subjek fiktif, domain palsu, auth, idempotensi, berkas rusak, lock, ACL, tanpa jaringan).
- `test_mail_extract_diag.py`: pipeline teks (preheader tak terlihat, elemen terpisah, penanda header, NBSP, plain vs HTML) dan `--diagnose` (hanya angka, ID ganda/tak berlabel ditolak).
- `test_mail_extract_sources.py`: penggabungan plain+HTML, teks tersembunyi (daftar penyembunyi dan teks yang harus tetap terlihat), HTML rusak, penggantian baris v1 -> v2, `--diagnose` per sumber, kode alasan.
- `test_mail_extract.py`: pembaca isi (Gmail palsu, data fiktif: boilerplate, parts, lampiran, konflik, mismatch, applied_on, sanitasi, guard probe).
- `test_mail_apply.py`: penerapan usulan D2 (inti, CLI `--apply`/`--reopen`, aksi worker, tool plugin; Sheets/Telegram palsu).
- `test_plugin_redaction.py`: penyaringan kolom sensitif (unit, setiap tool lewat handler, label sheet, bersarang, kosong tetap kosong, pesan error, dan worker sungguhan di TEST/PRODUCTION: penulisan tetap menyimpan nilai asli).
- `test_mail_production_dryrun.py`: `--run` PRODUCTION hanya membaca (tanpa file/lock/Telegram/write), usulan mode TEST ditolak di PRODUCTION, baris ringkasan.
- `test_mail_progress.py`: pemberitahuan email progres (syarat kelas/domain, dedupe, batas 5, dry-run, tanpa data sensitif, kegagalan kirim, kedaluwarsa 30 hari).
- `test_mail_cycle.py`: siklus tahap E (urutan/berhenti, timeout, penghitung dan alert, kunci, gagal tertutup, tanpa data sensitif, skrip jadwal, preflight; subproses/Telegram palsu).
- `test_mail_proposals.py`: usulan D1 (tabel pencocokan 80+ kasus, kode tidak di disk/log/stdout, verify_code, kirim gagal lalu ulang, batas 5, catatan manual, mode TEST, berkas rusak, ACL, atomik, lock, demo, impor tanpa Gmail/model; Sheets/Telegram palsu).
- `test_mail_probe.py`: probe Gmail (scope, larangan tulis, ACL sebelum token, tanpa log, invalid_grant) dengan Google palsu.
- `test_reminder.py`: reminder (aturan offset, catch-up, sent-log, kegagalan beruntun, sandbox TEST, secret, setup) dengan fake Sheets dan fake Telegram.
- `test_hermes_tools.py`: konfigurasi fail-closed, hash target, `--selfcheck`,
  sandbox "Contoh ", skema/deskripsi tool, dan **integrasi plugin → worker**:
  `hermes_plugin.handler` sungguhan menjalankan subprocess worker sungguhan dengan
  Python `.venv`, dan Application Manager sungguhan berjalan di atas
  `fake_sheets.py` (Sheets API in-memory, khusus test).
- Fake dipasang oleh `sitecustomize.py` yang hanya ada di folder sementara test dan
  diaktifkan lewat `PYTHONPATH` milik test. Kode produksi tidak memuat hook test;
  test memastikan tidak ada `sitecustomize.py` di project dan bahwa worker, plugin,
  dan Application Manager tidak menyebut fake tersebut.

## Status verifikasi

| Klaim | Status |
|---|---|
| 284 test offline lulus (6 Desember 2026), termasuk 66 test reminder dan mutation test | terverifikasi |
| Live read-only production (3 Desember 2026): list satu lamaran Contoh Grab Draft/Internship, find `contoh grab`, summary total 1, deadlines kosong, create preview baris 6, update preview baris 5 | dilaporkan, belum terverifikasi ulang |
| Handler TEST langsung berhasil untuk read, create, update, duplicate, ambiguity (dengan fixture lama) | dilaporkan, belum terverifikasi ulang; sandbox "Contoh " belum pernah diuji terhadap sheet TEST sungguhan |
| `plugins doctor` mendaftarkan enam tool | dilaporkan, belum terverifikasi ulang |
| Live create/update ke spreadsheet **production** | belum pernah dilakukan |
| Pemilihan tool oleh model (end-to-end Telegram → Hermes → tool) | belum lulus; belum diuji |
| Variabel `CAREERPILOT_*` sampai ke proses gateway sungguhan | belum dikonfigurasi dan belum diuji |
| Gmail probe: `--search` dan keep-alive dengan akun Gmail nyata (`--authorize`/`--status`/`--list` dilaporkan berhasil oleh pemilik) | belum diuji |
| Reminder: baca sheet TEST nyata (dry-run), kirim Telegram nyata, bot/token/chat nyata, Task Scheduler nyata (termasuk restart saat exit code non-nol) | belum diuji |

## Integritas dan batasan

- Write memakai `values.batchUpdate` hanya untuk sel yang diberikan; tidak ada
  append/insert, perubahan format/dropdown, atau penulisan N/O. Sel input yang
  ternyata berisi formula juga dilindungi.
- Create memilih baris kosong yang memiliki formula N/O dan dropdown lengkap;
  baris terisi sebagian tidak digunakan. Jika slot habis, operasi ditolak tanpa
  memperluas schema. Tambahkan baris siap pakai secara manual bila diperlukan.
- Header dan timezone diverifikasi setiap pembacaan. Perubahan header atau schema
  yang tidak didukung memerlukan pembaruan mapping/validasi sebelum write.
- Company + position menentukan duplikasi. Tidak mendukung melamar ulang pasangan
  yang sama sebagai record baru tanpa perubahan kebijakan identitas.
- Target, isi, formula, dan validasi dibaca ulang sebelum write. Perubahan manual
  atau sorting yang terdeteksi menghasilkan conflict. **Ini bukan transaksi atau
  compare-and-swap**: masih ada celah antara pembacaan terakhir dan write. Hindari
  mengedit/sorting sheet bersamaan dengan write.
- Tidak ada retry write otomatis. Jika koneksi putus saat write, baca ulang sheet
  sebelum mencoba lagi karena hasil operasi mungkin belum dapat dipastikan.
- Teks tanggal manual selain ISO dan error sel dilaporkan untuk diperbaiki; tidak
  ditebak. Field opsional kosong menghasilkan `null` saat dibaca.
- Credential, token, dan payload error API tidak dicetak. `.env`, credential,
  `auth.json`, private keys, virtual environment, cache, dan log dicakup `.gitignore`.
  Repository Git belum diinisialisasi.
- Tidak ada integrasi Gmail, Calendar, scheduler, atau reminder.
