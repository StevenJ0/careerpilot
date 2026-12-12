"""CareerPilot email intelligence, stages D1 + D2: change proposals and their approval, WITHOUT a model or Gmail.

Reads extractions.jsonl (local) and the tracker (read-only, through ApplicationManager.list_applications), matches each decided
email (Rejected/Offer) to exactly one tracker row, stores a proposal and sends ONE Telegram message per proposal with a short
approval code. The code exists only in memory and in the Telegram payload; the disk holds salt + SHA-256 only.
D2 (apply_proposal / decline_proposal): the ONLY Sheets write is write_status: status + Result date (today) + a fixed Next action text, through the worker's own update path
after the code, the row fingerprint and the transition table have been checked; it is reached from the worker (Hermes tools) and --apply.
Exit codes: 0 ok, 1 configuration or local file, 2 Google Sheets, 3 Telegram, 4 unexpected, 64 usage.
"""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import unicodedata
from collections import Counter, namedtuple
from datetime import datetime, timedelta
from pathlib import Path

import careerpilot_reminder as reminder
import careerpilot_tool_worker as worker
from application_manager import FORMULA_FIELDS, JAKARTA, ManagerError, normalize

LOG_FILE = Path(__file__).resolve().parent / '.careerpilot-mail-proposals.log'
MAIL_DIR_VARIABLE = 'CAREERPILOT_MAIL_DIR'
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'          # no 0 O 1 I L
CODE_LENGTH, MAX_ATTEMPTS, MAX_MESSAGES, EXPIRY_DAYS, MAX_NOTES, MAX_EVIDENCE, DATE_TOLERANCE = 4, 5, 5, 7, 15, 200, 2
STATES = ('new', 'sent', 'applied', 'declined', 'cancelled', 'expired', 'locked')
ACTIVE = ('new', 'sent')
NEW_STATUSES = ('Rejected', 'Offer')
REQUIRED_COLUMNS = ('row', 'company', 'position', 'status', 'applied_date')
COMPANY_NOISE = frozenset(('pt', 'cv', 'tbk', 'inc', 'ltd', 'llc', 'co', 'corp'))
ALLOWED_FROM = frozenset(('applied', 'screening', 'technical test', 'assessment', 'interview', 'final interview', 'on hold'))
WARNINGS = {'DRAFT': 'PERINGATAN: status saat ini Draft (belum tercatat sebagai sudah dilamar). Pastikan baris ini benar.',
            'OFFER_KE_REJECTED': 'PERINGATAN: status saat ini Offer, sedangkan email ini berisi penolakan. Pastikan tidak salah.'}
REASONS = {'status_tidak_jelas': 'status email tidak jelas', 'bertanda': 'sinyal email diragukan', 'tidak_cocok': 'tidak ada baris tracker yang cocok',
           'ambigu': 'lebih dari satu baris cocok', 'diblokir': 'perubahan status tidak diizinkan'}
EXPLAIN = {'LOCALAPPDATA_tidak_ada': 'LOCALAPPDATA tidak diatur.', 'direktori_ditolak': 'Direktori harus bernama mengandung "demo".',
           'usulan_rusak': 'proposals.jsonl rusak; tidak ada yang diubah.', 'catatan_rusak': 'proposal_notes.jsonl rusak; tidak ada yang diubah.',
           'penyimpanan_gagal': 'Gagal menulis berkas lokal.', 'sedang_berjalan': 'Proses lain sedang berjalan.',
           'tracker_tidak_sesuai': 'Struktur tracker tidak sesuai; tidak ada usulan dibuat.', 'id_tidak_valid': 'ID usulan harus bilangan bulat positif.',
           'id_tidak_ditemukan': 'Usulan tidak ditemukan.', 'state_tidak_boleh': 'Usulan tidak dalam state yang boleh diubah.',
           'hanya_test': 'Perintah ini hanya untuk mode TEST.', 'demo_sudah_ada': 'Direktori demo sudah berisi data; pakai direktori kosong.',
           'ekstraksi_rusak': 'extractions.jsonl rusak; tidak ada yang diubah.', 'demo_dir_di_produksi': 'Mode PRODUCTION tidak boleh memakai CAREERPILOT_MAIL_DIR.', 'audit_rusak': 'proposal_audit.jsonl rusak.', 'guard_rusak': 'proposal_guard.json rusak.',
           'pemberitahuan_rusak': 'progress_notified.jsonl rusak; tidak ada yang diubah.', 'antrean_rusak': 'queue.jsonl rusak; tidak ada yang diubah.',
           'reopen_rusak': 'proposal_reopen.jsonl rusak; tidak ada yang diubah.', 'sudah_dibuka': 'Usulan ini sudah dibuka ulang dan belum dipakai.',
           'masih_aktif': 'Masih ada usulan aktif untuk email ini.', 'tak_ada_baris_demo': 'Tidak ada baris "Contoh ..." berstatus aktif di tracker TEST.'}
Files = namedtuple('Files', 'base proposals notes lock triage extractions audit guard reopen')
APPLY_FIELDS = ('status', 'result_date', 'next_action')     # allowlist for apply; formula columns N/O and every other field are never written
NEXT_ACTIONS = {'Rejected': 'Selesai - lamaran ditolak', 'Offer': 'Pertimbangkan dan putuskan tawaran'}   # fixed text: never from email, model or user
PROGRESS_MAX, PROGRESS_DAYS = 5, 30                          # lines per heads-up message; days a notified id is remembered (and the age limit of emails considered)
PROGRESS_INTRO = 'Ada email progres yang perlu dicek manual (tidak diubah otomatis):'
PROGRESS_WARNING = 'Waspadai phishing: periksa pengirim, jangan klik tautan mencurigakan.'
PROGRESS_OUTRO = 'Buka Gmail untuk detailnya; ubah tracker lewat chat bila perlu.'
KNOWN_DOMAINS = ('linkedin.com', 'glints.com', 'dealls.com', 'kantorku.id', 'wellfound.com', 'e.jobstreet.com', 'googlemail.com', 'google.com')   # = the domains the triage rules know (test-checked)
SHOWN_DOMAIN, SHOWN_RULE, SHOWN_ID = re.compile(r'[a-z0-9.-]{1,80}'), re.compile(r'[A-Z_]{1,40}'), re.compile(r'[0-9a-f]{8,32}')
RATE_LIMIT, RATE_WINDOW = 10, 3600                          # wrong codes per rolling hour, across every proposal
FINISHED = ('applied', 'declined', 'cancelled', 'expired', 'locked')
REOPENABLE = ('declined', 'expired', 'locked', 'cancelled')
ANSWERS = {'INVALID_INPUT': 'Input tidak valid. Kirim nomor usulan dan kode empat karakter persis seperti yang diketik pemilik.',
           'PROPOSAL_NOT_FOUND': 'Usulan tidak ditemukan.', 'NOT_PENDING': 'Usulan ini tidak sedang menunggu persetujuan.',
           'ALREADY_APPLIED': 'Usulan ini sudah diterapkan; tidak ada perubahan baru.', 'LOCKED': 'Usulan terkunci. Pemilik harus membukanya lagi di komputer (--reopen).',
           'EXPIRED': 'Usulan sudah kedaluwarsa.', 'MODE_MISMATCH': 'Usulan ini dibuat untuk mode lain dan tidak bisa diterapkan di sini.',
           'RATE_LIMITED': 'Terlalu banyak kode salah. Coba lagi nanti.', 'BAD_CODE': 'Kode tidak sesuai.',
           'STALE': 'Baris tracker sudah berubah sejak usulan dibuat; usulan dibatalkan. Tunggu usulan baru.',
           'BLOCKED': 'Perubahan status ini tidak diizinkan dari status saat ini; tracker tidak diubah.',
           'WRITE_FAILED': 'Perubahan gagal ditulis atau tidak lolos verifikasi baca-ulang. Periksa tracker sebelum mencoba lagi; jangan mengulang dengan kode lain.',
           'SHEETS_ERROR': 'Gagal membaca tracker; tidak ada yang diubah.', 'BUSY': 'Proses lain sedang berjalan; coba lagi sebentar.',
           'CONFIG_ERROR': 'Konfigurasi mode tidak valid; tidak ada yang diubah.', 'LOCAL_STATE_ERROR': 'Berkas status lokal rusak; periksa di komputer.',
           'DEMO_DIR_IN_PRODUCTION': 'Mode PRODUCTION tidak boleh memakai CAREERPILOT_MAIL_DIR; semua aksi usulan ditolak.',
           'UNEXPECTED_ERROR': 'Gagal: kesalahan tak terduga; tidak ada yang diubah.'}


class ProposalError(Exception):
    """Only a short safe label."""
    def __init__(self, label):
        super().__init__(label)
        self.label = label


# ---------------------------------------------------------------- files

def production_with_demo_dir():
    return bool(os.environ.get(MAIL_DIR_VARIABLE, '').strip()) and os.environ.get('CAREERPILOT_TOOL_ENV', '').strip().upper() == 'PRODUCTION'


def mail_dir():
    if production_with_demo_dir():                           # a demo folder can never stand in for the real one in PRODUCTION
        raise ProposalError('demo_dir_di_produksi')
    configured = os.environ.get(MAIL_DIR_VARIABLE, '').strip()
    if configured:
        path = Path(os.path.expandvars(configured)).expanduser()
        if 'demo' not in path.name.lower():                 # fail closed: never fall back silently
            raise ProposalError('direktori_ditolak')
        return path.resolve()
    if not os.environ.get('LOCALAPPDATA'):
        raise ProposalError('LOCALAPPDATA_tidak_ada')
    return Path(os.environ['LOCALAPPDATA']) / 'careerpilot-mail'


def new_code():
    return ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


class Deps:
    """Everything with side effects, replaceable in tests."""
    def __init__(self, directory=None, manager_factory=reminder.default_manager, telegram_factory=reminder.Telegram,
                 secrets_file=reminder.secrets_path, restrict=reminder.restrict_to_current_user, now=None, code_factory=new_code,
                 writer=None, read_secret=getpass.getpass):
        self.directory, self.manager_factory, self.telegram_factory = directory, manager_factory, telegram_factory
        self.writer, self.read_secret = writer or write_status, read_secret
        self.secrets_file, self.restrict, self.code_factory = secrets_file, restrict, code_factory
        self.now = now or (lambda: datetime.now(JAKARTA))


def paths(deps):
    base = Path(deps.directory) if deps.directory else mail_dir()
    return Files(base, base / 'proposals.jsonl', base / 'proposal_notes.jsonl', base / 'proposals.lock', base / 'triage.jsonl', base / 'extractions.jsonl',
                 base / 'proposal_audit.jsonl', base / 'proposal_guard.json', base / 'proposal_reopen.jsonl')


def prepare(deps):
    """Folder locked to the current user BEFORE any file (proposals, notes, lock) is created."""
    base = paths(deps).base
    base.mkdir(parents=True, exist_ok=True)
    deps.restrict(base)


def atomic_write(path, text):
    temporary = path.with_name(path.name + '.tmp')
    try:
        temporary.write_text(text, encoding='utf-8', newline='\n')
        os.replace(temporary, path)
    except OSError:
        raise ProposalError('penyimpanan_gagal') from None


def save_rows(path, rows):
    atomic_write(path, ''.join(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n' for r in rows))


def load_rows(path, valid, label):
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        raise ProposalError(label) from None
    try:
        rows = [json.loads(line) for line in lines if line.strip()]
    except ValueError:
        raise ProposalError(label) from None
    if not all(isinstance(r, dict) and valid(r) for r in rows):
        raise ProposalError(label)
    return rows


def valid_proposal(r):
    t = r.get('tracker')
    return (type(r.get('proposal_id')) is int and r.get('state') in STATES and isinstance(r.get('message_id'), str) and r.get('new_status') in NEW_STATUSES
            and isinstance(t, dict) and all(k in t for k in REQUIRED_COLUMNS) and isinstance(r.get('code_salt'), str) and isinstance(r.get('code_hash'), str)
            and type(r.get('failed_attempts')) is int and isinstance(r.get('expires_at'), str) and isinstance(r.get('created_at'), str)
            and isinstance(r.get('mode'), str) and isinstance(r.get('row_fingerprint'), str))


def load_proposals(deps):
    rows = load_rows(paths(deps).proposals, valid_proposal, 'usulan_rusak')
    if len({r['proposal_id'] for r in rows}) != len(rows):
        raise ProposalError('usulan_rusak')
    return rows


def load_notes(deps):
    return load_rows(paths(deps).notes, lambda r: isinstance(r.get('message_id'), str), 'catatan_rusak')


def load_extractions(deps):
    return load_rows(paths(deps).extractions, lambda r: isinstance(r.get('message_id'), str) and type(r.get('extractor_version')) is int
                     and r.get('status_hint') in ('Rejected', 'Offer', 'Unknown') and isinstance(r.get('flags'), list), 'ekstraksi_rusak')


def email_dates(deps):
    """message_id -> ISO date from triage.jsonl; unreadable triage only means the fallback date is used."""
    try:
        rows = load_rows(paths(deps).triage, lambda r: isinstance(r.get('message_id'), str), 'triage_rusak')
    except ProposalError:
        return {}
    return {r['message_id']: datetime.fromtimestamp(r['internal_date_ms'] / 1000, JAKARTA).date().isoformat()
            for r in rows if type(r.get('internal_date_ms')) is int}


def log(line):
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as handle:
            handle.write(f'{datetime.now(JAKARTA):%Y-%m-%d %H:%M:%S} {line}\n')
    except OSError:
        pass


def locked(deps):
    """Single process at a time; a busy lock raises instead of waiting."""
    prepare(deps)
    return reminder.run_lock(paths(deps).lock)


# ---------------------------------------------------------------- text and matching

def sanitize(value, width):
    """One line, no control or invisible characters, NFKC, cut to width."""
    text = unicodedata.normalize('NFKC', str(value if value is not None else ''))
    text = ''.join(' ' if c.isspace() else c for c in text if c.isspace() or unicodedata.category(c)[0] != 'C')
    return ' '.join(text.split())[:width]


def tokens(text):
    s = re.sub(r"[.'`’]", '', unicodedata.normalize('NFKC', str(text or '')).casefold())      # "P.T." -> "pt"
    return ''.join(c if c.isalnum() else ' ' for c in s).split()


def split_parens(raw):
    return re.sub(r'\([^)]*\)', ' ', raw), re.findall(r'\(([^)]*)\)', raw)


def company_names(raw):
    """Name outside the brackets plus every bracketed alias; legal-form words are dropped."""
    outside, inner = split_parens(str(raw or ''))
    names = [tuple(w for w in tokens(part) if w not in COMPANY_NOISE) for part in (outside, *inner)]
    return [n for n in names if n]


def company_match(a, b):
    for x in company_names(a):
        for y in company_names(b):
            mx, my = {w for w in x if len(w) >= 2}, {w for w in y if len(w) >= 2}
            if x == y or (len(mx) >= 2 and mx <= my) or (len(my) >= 2 and my <= mx):      # containment needs 2+ meaningful tokens in the shorter name
                return True
    return False


def position_forms(raw):
    outside, _ = split_parens(str(raw or ''))
    return {' '.join(tokens(outside)), ' '.join(tokens(raw))} - {''}      # with and without the bracketed part


def position_match(a, b):
    fa, fb = position_forms(a), position_forms(b)
    if not fa or not fb:
        return True                                   # nothing to compare: the company and date decide
    return any(x == y or f' {x} ' in f' {y} ' or f' {y} ' in f' {x} ' for x in fa for y in fb)


def date_match(a, b):
    x, y = (reminder.parse_iso(str(v)[:10]) if v else None for v in (a, b))
    return x is None or y is None or abs((x - y).days) <= DATE_TOLERANCE


def find_rows(extraction, records):
    return [r for r in records if company_match(extraction.get('company'), r['company']) and position_match(extraction.get('role'), r['position'])
            and date_match(extraction.get('applied_on'), r['applied_date'])]


def judge(current, new):
    """('NOOP'|'OK'|'BLOCKED', warning code or None)."""
    cur, target = normalize(current), normalize(new)
    if cur == target:
        return 'NOOP', None
    if cur in ALLOWED_FROM:
        return 'OK', None
    if cur == 'draft':
        return 'OK', 'DRAFT'
    if cur == 'offer' and target == 'rejected':
        return 'OK', 'OFFER_KE_REJECTED'
    return 'BLOCKED', None                            # Rejected -> Offer, Accepted/Withdrawn/Closed, empty or unknown status


def row_fingerprint(record):
    """SHA-256 over row number, company, position, status and applied date; D2 recomputes it from the live row."""
    return hashlib.sha256('\x1f'.join(str(record.get(k) if record.get(k) is not None else '') for k in REQUIRED_COLUMNS).encode('utf-8')).hexdigest()


def check_records(records):
    if not isinstance(records, list) or not all(isinstance(r, dict) and all(k in r for k in REQUIRED_COLUMNS) and type(r['row']) is int for r in records):
        raise ProposalError('tracker_tidak_sesuai')


# ---------------------------------------------------------------- plan

def plan_proposals(deps, mode, records, extractions, proposals, noted, reopened=frozenset()):
    """Pure decision: (new items, manual notes, counters). Nothing is written here."""
    counts = Counter()
    seen = {p['message_id'] for p in proposals if p['state'] != 'new'} - set(reopened)   # 'new' was never delivered: re-evaluated; --reopen allows one more
    taken = {(p['tracker']['row'], p['new_status']) for p in proposals if p['state'] == 'sent' and p['mode'] == mode}
    dates, items, notes, latest = email_dates(deps), [], [], {}
    for r in extractions:
        if r['message_id'] not in latest or r['extractor_version'] >= latest[r['message_id']]['extractor_version']:
            latest[r['message_id']] = r
    for mid, r in latest.items():
        counts['ekstraksi'] += 1
        if mid in seen:
            counts['sudah_ada'] += 1
            continue
        if mode == 'TEST' and not worker.is_test_company(r.get('company')):
            counts['bukan_contoh'] += 1
            continue
        evidence, kind, rows, found = sanitize(r.get('evidence'), MAX_EVIDENCE), None, [], []
        if r['status_hint'] not in NEW_STATUSES:
            kind = 'status_tidak_jelas'
        elif set(r['flags']) & {'conflict', 'mismatch'} or not evidence:
            kind = 'bertanda'
        else:
            found = find_rows(r, records)
            if not found:
                kind = 'tidak_cocok'
            elif len(found) > 1:
                kind, rows = 'ambigu', [f['row'] for f in found]
            else:
                verdict, warning = judge(found[0]['status'], r['status_hint'])
                if verdict == 'BLOCKED':
                    kind = 'diblokir'
                elif verdict == 'NOOP':
                    counts['noop'] += 1
                elif (found[0]['row'], r['status_hint']) in taken:
                    counts['duplikat'] += 1
                else:
                    taken.add((found[0]['row'], r['status_hint']))
                    row = found[0]
                    items.append({'message_id': mid, 'tracker': {'row': row['row'], 'company': str(row['company'] or ''), 'position': str(row['position'] or ''),
                                                                 'status': str(row['status'] or ''), 'applied_date': row['applied_date']},
                                  'row_fingerprint': row_fingerprint(row), 'new_status': r['status_hint'], 'evidence': evidence,
                                  'email_date': dates.get(mid) or str(r.get('created_at') or '')[:10] or None, 'flags': sorted(r['flags']),
                                  'warnings': [warning] if warning else []})
        if kind:
            counts[kind] += 1
            if mid in noted:
                counts['catatan_lama'] += 1
            else:
                notes.append({'message_id': mid, 'kind': kind, 'company': sanitize(r.get('company'), 60) or '-', 'position': sanitize(r.get('role'), 60) or '-', 'rows': rows})
    return items, notes, counts


def known_domain(domain):
    domain = str(domain or '').lower()
    return any(domain == d or domain.endswith('.' + d) for d in KNOWN_DOMAINS)


def progress_state_file(deps):
    return paths(deps).base / 'progress_notified.jsonl'


def load_notified(deps):
    return load_rows(progress_state_file(deps), lambda r: isinstance(r.get('message_id'), str) and isinstance(r.get('notified_at'), str), 'pemberitahuan_rusak')


def plan_progress(deps, extractions, now):
    """Emails to flag for a manual look: triage PROGRESS (P_*) from a domain the rules know, or NEEDS_REVIEW from ANY domain (not SPOOF_SUSPECT / AUTH_FAIL),
    not Rejected/Offer (extraction, else the triage hint), younger than PROGRESS_DAYS, not notified before. Only ids, domains and rule codes leave this function. Reads only."""
    base = paths(deps).base
    rows = load_rows(paths(deps).triage, lambda r: isinstance(r.get('message_id'), str) and isinstance(r.get('label'), str) and isinstance(r.get('rule_id'), str), 'triage_rusak')
    domains = {r['message_id']: r.get('from_domain') for r in load_rows(base / 'queue.jsonl', lambda r: isinstance(r.get('message_id'), str), 'antrean_rusak')}
    done = {r['message_id'] for r in load_notified(deps)}
    status = {}
    for r in extractions:
        if r['message_id'] not in status or r['extractor_version'] >= status[r['message_id']][0]:
            status[r['message_id']] = (r['extractor_version'], r['status_hint'])
    oldest = (now - timedelta(days=PROGRESS_DAYS)).timestamp() * 1000
    found = []
    for r in rows:
        mid, hint = r['message_id'], (status[r['message_id']][1] if r['message_id'] in status else r.get('status_hint'))
        wanted = ((r['label'] == 'PROGRESS' and r['rule_id'].startswith('P_') and known_domain(domains.get(mid)))
                  or (r['label'] == 'NEEDS_REVIEW' and r['rule_id'] not in ('SPOOF_SUSPECT', 'AUTH_FAIL')))
        if mid in done or hint in NEW_STATUSES or not wanted or type(r.get('internal_date_ms')) is not int or r['internal_date_ms'] < oldest:
            continue
        found.append((r['internal_date_ms'], mid, str(domains.get(mid) or '').lower(), r['rule_id']))
    return [x[1:] for x in sorted(found)]


def build_progress_message(items, more, mode):
    lines = [f'{reminder.prefix(mode)}{PROGRESS_INTRO}']
    for mid, domain, rule in items:
        unknown = ' (domain tidak dikenal)' if not known_domain(domain) else ''             # only NEEDS_REVIEW can get here with such a domain
        lines.append(f"- {mid[:8] if SHOWN_ID.fullmatch(mid) else '?'} | {domain if SHOWN_DOMAIN.fullmatch(domain) else '?'}{unknown} | {rule if SHOWN_RULE.fullmatch(rule) else '?'}")
    if more:
        lines.append(f'+{more} lainnya')
    return '\n'.join([*lines, PROGRESS_WARNING, PROGRESS_OUTRO])


def build_message(p, code, mode):
    t = p['tracker']
    lines = [f"{reminder.prefix(mode)}Usulan perubahan status #{p['proposal_id']}", f"Perusahaan: {sanitize(t['company'], 80) or '-'}",
             f"Posisi: {sanitize(t['position'], 80) or '-'}", f"Status: {sanitize(t['status'], 40) or '-'} -> {p['new_status']} (baris {t['row']})",
             f"Tanggal email: {p['email_date'] or '-'}", *[WARNINGS[w] for w in p['warnings']],
             f"Kutipan email (isi tidak tepercaya): \"{sanitize(p['evidence'], MAX_EVIDENCE)}\"",
             f"Untuk menerapkan, balas: setuju {p['proposal_id']} {code}", f"Untuk menolak, balas: tolak {p['proposal_id']}",
             f"Berlaku sampai {p['expires_at'][:10]}."]
    return '\n'.join(lines)


def build_notes_message(notes, mode):
    lines = [f'{reminder.prefix(mode)}Catatan manual CareerPilot: {len(notes)} email perlu dicek sendiri (tanpa kode persetujuan).']
    for n in notes:
        extra = f" (baris {', '.join(map(str, n['rows']))})" if n['rows'] else ''
        lines.append(f"- {n['company']} | {n['position']} | {REASONS[n['kind']]}{extra}")
    return '\n'.join(lines)


def hash_code(salt, code):
    return hashlib.sha256((salt + code).encode('utf-8')).hexdigest()


def expire_old(proposals, now):
    n = 0
    for p in proposals:
        if p['state'] in ACTIVE and now > datetime.fromisoformat(p['expires_at']):
            p['state'] = 'expired'
            n += 1
    return n


# ---------------------------------------------------------------- run

def read_tracker(deps, mode):
    records = deps.manager_factory(worker.target_spreadsheet_id(mode)).list_applications()
    check_records(records)
    return worker.test_rows(records) if mode == 'TEST' else records


def run(deps, send):
    """Returns the exit code. Dry-run (default) writes and sends nothing."""
    stage = 'config'
    try:
        mode = worker.operator_mode()
        telegram = deps.telegram_factory(*reminder.load_secrets(deps.secrets_file())) if send else None
        stage = 'sheets'
        records = read_tracker(deps, mode)
        stage = 'local'
        if not send:
            return execute(deps, mode, records, None, False)
        try:
            with locked(deps):
                return execute(deps, mode, records, telegram, True)
        except reminder.LockBusy:
            print('Proses lain sedang berjalan; tidak mengirim apa pun.')
            log('run ditolak error=sedang_berjalan')
            return 0
    except ProposalError as error:
        print('Gagal:', EXPLAIN.get(error.label, error.label))
        log(f'gagal kode={error.label}')
        return 2 if error.label == 'tracker_tidak_sesuai' else 1
    except ManagerError as error:
        schema = stage == 'sheets' and error.code == 'schema_error'
        print('Gagal:', 'struktur tracker tidak sesuai; tidak ada usulan dibuat.' if schema else (str(error) if stage == 'config' or error.code == 'configuration_error' else 'gagal membaca Google Sheets.'))
        log(f'gagal tahap={stage} kode={error.code}')
        return 1 if stage == 'config' or error.code == 'configuration_error' else 2
    except reminder.TelegramError as error:
        print('Gagal mengirim ke Telegram.')
        log(f'gagal telegram {error.label} status={error.status}')
        return 3
    except Exception as error:
        print('Gagal: kesalahan tak terduga (lihat log).')
        log(f'gagal tak_terduga {type(error).__name__} tahap={stage}')
        return 4


def execute(deps, mode, records, telegram, send):
    now = deps.now()
    proposals, noted, extractions = load_proposals(deps), {n['message_id'] for n in load_notes(deps)}, load_extractions(deps)
    permits = load_permits(deps)
    expired = expire_old(proposals, now) if send else 0
    items, notes, counts = plan_proposals(deps, mode, records, extractions, proposals, noted, {x['message_id'] for x in permits if not x['used']})
    chosen, notes = items[:MAX_MESSAGES], notes[:MAX_NOTES]
    counts['ditunda'], counts['kedaluwarsa'] = len(items) - len(chosen), expired
    counts['catatan'] = len(notes)
    progress = plan_progress(deps, extractions, now)
    print(f'perlu dicek manual={len(progress)}')
    reuse = {p['message_id']: p for p in proposals if p['state'] == 'new'}
    if not send:
        next_id = max((p['proposal_id'] for p in proposals), default=0) + 1
        for n, item in enumerate(chosen):
            print(build_message({**item, 'proposal_id': reuse[item['message_id']]['proposal_id'] if item['message_id'] in reuse else next_id + n,
                                 'expires_at': (now + timedelta(days=EXPIRY_DAYS)).isoformat(timespec='seconds')}, 'XXXX', mode) + '\n' + '-' * 20)
        if notes:
            print(build_notes_message(notes, mode))
        print_counts(counts)
        print('(dry-run: tidak ada yang disimpan atau dikirim; pakai --send)')
        print_summary(items, counts)
        return 0
    for p in proposals:                                                      # delivered-never proposals nobody asks for any more
        if p['state'] == 'new' and p['message_id'] not in {i['message_id'] for i in items}:
            p['state'] = 'cancelled'
    files, sent = paths(deps), 0
    save_rows(files.proposals, proposals)
    try:
        for item in chosen:
            code = deps.code_factory()                                      # memory only
            salt = secrets.token_hex(8)
            old = reuse.get(item['message_id'])
            record = {**item, 'proposal_id': old['proposal_id'] if old else max((p['proposal_id'] for p in proposals), default=0) + 1, 'state': 'new',
                      'code_salt': salt, 'code_hash': hash_code(salt, code), 'failed_attempts': 0, 'created_at': now.isoformat(timespec='seconds'),
                      'sent_at': None, 'expires_at': (now + timedelta(days=EXPIRY_DAYS)).isoformat(timespec='seconds'), 'mode': mode}
            if old:
                proposals[proposals.index(old)] = record
            else:
                proposals.append(record)
            save_rows(files.proposals, proposals)                           # hash stored (state new) BEFORE the code leaves the process
            for permit in permits:                                          # a --reopen permission is good for one new proposal
                if permit['message_id'] == item['message_id'] and not permit['used']:
                    permit['used'] = True
                    save_rows(files.reopen, permits)
            telegram.send(build_message(record, code, mode))
            record['state'], record['sent_at'] = 'sent', deps.now().isoformat(timespec='seconds')
            save_rows(files.proposals, proposals)
            sent += 1
        if notes:
            telegram.send(build_notes_message(notes, mode))
            save_rows(files.notes, load_notes(deps) + [{'message_id': n['message_id'], 'kind': n['kind'], 'noted_at': now.isoformat(timespec='seconds')} for n in notes])
        if progress:                                                         # one heads-up per run; marked as told only AFTER Telegram accepted it
            shown = progress[:PROGRESS_MAX]
            telegram.send(build_progress_message(shown, len(progress) - len(shown), mode))
            keep = [r for r in load_notified(deps) if datetime.fromisoformat(r['notified_at']) > now - timedelta(days=PROGRESS_DAYS)]
            save_rows(progress_state_file(deps), keep + [{'message_id': mid, 'notified_at': now.isoformat(timespec='seconds')} for mid, _, _ in shown])
            counts['diberitahukan'] = len(shown)
    finally:
        counts['dikirim'] = sent
        print_counts(counts)
        log('run ' + ' '.join(f'{k}={v}' for k, v in sorted(counts.items())))
    print_summary(items, counts)
    return 0


def print_counts(counts):
    print(' '.join(f'{k}={v}' for k, v in sorted(counts.items())) or 'tidak ada ekstraksi')


def print_summary(items, counts):
    """Last line of --run: new proposals per new status (all planned, before the per-run cap), emails with no tracker match, emails whose status is unclear."""
    made = Counter(i['new_status'] for i in items)
    print(f"ringkasan: usulan Rejected={made['Rejected']} Offer={made['Offer']} | tidak cocok={counts['tidak_cocok']} | status tidak jelas={counts['status_tidak_jelas']}")


# ---------------------------------------------------------------- shared with D2 (tested, not called from anywhere yet)

def read_proposal(deps, proposal_id):
    """The proposal without code salt/hash, including its row fingerprint; None if absent."""
    for p in load_proposals(deps):
        if p['proposal_id'] == proposal_id:
            return {k: v for k, v in p.items() if k not in ('code_salt', 'code_hash')}
    return None


def set_state(deps, proposal_id, new_state, allowed_from):
    with locked(deps):
        proposals = load_proposals(deps)
        found = [p for p in proposals if p['proposal_id'] == proposal_id]
        if not found:
            raise ProposalError('id_tidak_ditemukan')
        if found[0]['state'] not in allowed_from or new_state not in STATES:
            raise ProposalError('state_tidak_boleh')
        found[0]['state'] = new_state
        save_rows(paths(deps).proposals, proposals)


def check_code(p, code):
    """Constant-time comparison of the typed code with the stored salted hash. No side effects."""
    return hmac.compare_digest(hash_code(p['code_salt'], code.strip().upper() if isinstance(code, str) else ''), p['code_hash'])


def verify_locked(deps, proposals, p, code):
    """verify_code's body for a caller that already holds the lock and loaded `proposals`; saves on any change."""
    if p['state'] == 'locked':
        return 'TERKUNCI'
    if p['state'] != 'sent':
        return 'STATE_SALAH'
    if deps.now() > datetime.fromisoformat(p['expires_at']):
        p['state'] = 'expired'
        save_rows(paths(deps).proposals, proposals)
        return 'KEDALUWARSA'
    if check_code(p, code):
        return 'OK'
    p['failed_attempts'] += 1
    if p['failed_attempts'] >= MAX_ATTEMPTS:
        p['state'] = 'locked'
    save_rows(paths(deps).proposals, proposals)
    return 'TERKUNCI' if p['state'] == 'locked' else 'SALAH'


def verify_code(deps, proposal_id, code):
    """'OK' | 'SALAH' | 'TERKUNCI' | 'KEDALUWARSA' | 'STATE_SALAH' | 'TIDAK_ADA'. Wrong tries are counted; the 5th locks the proposal."""
    with locked(deps):
        proposals = load_proposals(deps)
        found = [p for p in proposals if p['proposal_id'] == proposal_id]
        return verify_locked(deps, proposals, found[0], code) if found else 'TIDAK_ADA'


# ---------------------------------------------------------------- apply / decline (stage D2)

def clean_code(code):
    """The code as the owner typed it (trimmed, upper case) if it is exactly 4 characters of the code alphabet, else None."""
    if not isinstance(code, str):
        return None
    code = code.strip().upper()
    return code if len(code) == CODE_LENGTH and all(c in CODE_ALPHABET for c in code) else None


def answer(code, p=None, old=None):
    """Result handed to the CLI and the worker. Never carries the code; company/position/change only on success."""
    text = ANSWERS.get(code)
    if code in ('APPLIED', 'DECLINED'):
        t = p['tracker']
        who = f"{sanitize(t['company'], 80)} ({sanitize(t['position'], 80) or '-'})"
        text = (f"Usulan #{p['proposal_id']} diterapkan: {who} {sanitize(old, 40)} -> {p['new_status']}. Yang diubah: status, Result date (hari ini), dan Next action (teks tetap); kolom lain tidak."
                if code == 'APPLIED' else f"Usulan #{p['proposal_id']} ditolak: {who}. Tracker tidak diubah.")
    return {'ok': code in ('APPLIED', 'DECLINED'), 'code': code, 'message': text}


def load_guard(deps, now):
    """Timestamps of wrong codes inside the last hour (any proposal). A damaged file fails closed."""
    try:
        data = json.loads(paths(deps).guard.read_text(encoding='utf-8'))
        wrong = data['wrong']
        if not isinstance(wrong, list) or not all(type(x) in (int, float) for x in wrong):
            raise ValueError
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        raise ProposalError('guard_rusak') from None
    return [x for x in wrong if now.timestamp() - RATE_WINDOW < x <= now.timestamp()]


def save_guard(deps, wrong):
    atomic_write(paths(deps).guard, json.dumps({'wrong': wrong}))


def audit(deps, mode, proposal_id, action, result):
    """One line per decision: time, id, action, result, mode. Never a code, company, quote or email text. Best effort."""
    try:
        rows = load_rows(paths(deps).audit, lambda r: isinstance(r.get('result'), str), 'audit_rusak')
        rows.append({'at': deps.now().isoformat(timespec='seconds'), 'proposal_id': proposal_id, 'action': action, 'result': result, 'mode': mode})
        save_rows(paths(deps).audit, rows)
    except ProposalError as error:
        log(f'audit gagal kode={error.label}')


def write_changes(company, position, changes, row, manager=None):
    """Writes ONLY the APPLY_FIELDS through the worker's own update path (sandbox, pinned target, last_update stamp, readback).
    Any other field refuses before anything is sent. A dry run first must resolve to the same row number. True only when the real write is confirmed for that row."""
    if not changes or set(changes) - set(APPLY_FIELDS):
        return False
    args = {'company': str(company or ''), 'changes': dict(changes)}
    if str(position or '').strip():
        args['position'] = str(position)
    for extra in ({'dry_run': True}, {}):
        result = worker.execute('update_application', {**args, **extra}, manager)
        data = result.get('data') if result.get('success') else None
        if not isinstance(data, dict) or data.get('row') != row:
            return False
    return True


def write_status(company, position, new_status, row, manager=None):
    """Status + Result date (today, Asia/Jakarta, ISO like every date field) + the fixed Next action text of that status."""
    text = NEXT_ACTIONS.get(new_status)
    return text is not None and write_changes(company, position, {'status': new_status, 'result_date': worker.today_jakarta(), 'next_action': text}, row, manager)


def write_verified(deps, mode, before, new_status):
    """Reads the row again: only APPLY_FIELDS (+ last_update, + the formula results, which follow the status) may differ from `before`, with the expected values."""
    try:
        after = next((r for r in read_tracker(deps, mode) if r['row'] == before['row']), None)
    except (ManagerError, ProposalError):
        return False
    if after is None:
        return False
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)} - FORMULA_FIELDS
    today = worker.today_jakarta()
    dates = {today, (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()}     # a write just before midnight is still fine
    return (changed <= {*APPLY_FIELDS, 'last_update'} and after['status'] == new_status
            and after.get('next_action') == NEXT_ACTIONS.get(new_status) and after.get('result_date') in dates)


def decide(deps, action, proposal_id, code):
    """apply / decline: the only code path that moves a proposal to applied or declined. One process lock, atomic writes."""
    if type(proposal_id) is not int or proposal_id < 1 or (action == 'apply' and clean_code(code) is None):
        return answer('INVALID_INPUT')                       # nothing is touched, not even the audit file
    if production_with_demo_dir():
        return answer('DEMO_DIR_IN_PRODUCTION')
    mode = None
    try:
        mode = worker.operator_mode()
        with locked(deps):
            result = decide_locked(deps, action, proposal_id, code, mode)
            audit(deps, mode, proposal_id, action, result['code'])
        log(f"{action} hasil={result['code']}")
        return result
    except reminder.LockBusy:
        return answer('BUSY')
    except ManagerError as error:
        log(f'{action} gagal kode={error.code}')
        return answer('CONFIG_ERROR' if mode is None else 'SHEETS_ERROR')
    except ProposalError as error:
        log(f'{action} gagal kode={error.label}')
        return answer('DEMO_DIR_IN_PRODUCTION' if error.label == 'demo_dir_di_produksi' else 'LOCAL_STATE_ERROR')
    except Exception as error:
        log(f'{action} gagal {type(error).__name__}')
        return answer('UNEXPECTED_ERROR')


def decide_locked(deps, action, proposal_id, code, mode):
    files, proposals, now = paths(deps), load_proposals(deps), deps.now()
    p = next((x for x in proposals if x['proposal_id'] == proposal_id), None)
    if p is None:
        return answer('PROPOSAL_NOT_FOUND')
    pending = ('sent',) if action == 'apply' else ('sent', 'new')
    if p['state'] not in pending:
        return answer({'applied': 'ALREADY_APPLIED', 'locked': 'LOCKED', 'expired': 'EXPIRED'}.get(p['state'], 'NOT_PENDING'))
    if p['mode'] != mode:
        return answer('MODE_MISMATCH')
    if now > datetime.fromisoformat(p['expires_at']):
        p['state'], p['reason'] = 'expired', 'expired'
        save_rows(files.proposals, proposals)
        return answer('EXPIRED')
    if action == 'decline':
        p['state'], p['declined_at'], p['reason'] = 'declined', now.isoformat(timespec='seconds'), 'declined'
        save_rows(files.proposals, proposals)
        return answer('DECLINED', p)
    wrong = load_guard(deps, now)
    if len(wrong) >= RATE_LIMIT:
        return answer('RATE_LIMITED')                          # the code is not even compared
    verdict = verify_locked(deps, proposals, p, code)
    if verdict in ('SALAH', 'TERKUNCI'):
        save_guard(deps, wrong + [now.timestamp()])
        return answer('BAD_CODE')
    if verdict != 'OK':
        return answer('NOT_PENDING')
    try:
        records = read_tracker(deps, mode)
    except (ManagerError, ProposalError):
        return answer('SHEETS_ERROR')
    row = next((r for r in records if r['row'] == p['tracker']['row']), None)
    if row is None or row_fingerprint(row) != p['row_fingerprint']:
        if row is not None and normalize(row['status']) == normalize(p['new_status']):
            p['state'], p['applied_at'], p['reason'] = 'applied', now.isoformat(timespec='seconds'), 'already_applied'
            save_rows(files.proposals, proposals)
            return answer('ALREADY_APPLIED')
        p['state'], p['reason'] = 'expired', 'row_changed'
        save_rows(files.proposals, proposals)
        return answer('STALE')
    if judge(row['status'], p['new_status'])[0] != 'OK':      # the same transition table as proposal creation
        return answer('BLOCKED')
    try:
        written = deps.writer(row['company'], row['position'], p['new_status'], row['row'])
    except Exception:
        written = False
    if written is True and not write_verified(deps, mode, row, p['new_status']):
        written = False
    if written is not True:
        return answer('WRITE_FAILED')                         # state stays sent; failed_attempts untouched
    p['state'], p['applied_at'], p['reason'] = 'applied', now.isoformat(timespec='seconds'), 'applied'
    save_rows(files.proposals, proposals)
    return answer('APPLIED', p, row['status'])


def apply_proposal(deps, proposal_id, code):
    return decide(deps, 'apply', proposal_id, code)


def decline_proposal(deps, proposal_id):
    return decide(deps, 'decline', proposal_id, None)


def load_permits(deps):
    return load_rows(paths(deps).reopen, lambda r: isinstance(r.get('message_id'), str) and isinstance(r.get('used'), bool), 'reopen_rusak')


def reopen(deps, proposal_id):
    """One-time permission for a NEW proposal (new code) for the same email; the old proposal is left as it is."""
    with locked(deps):
        proposals, permits = load_proposals(deps), load_permits(deps)
        found = next((p for p in proposals if p['proposal_id'] == proposal_id), None)
        if found is None:
            raise ProposalError('id_tidak_ditemukan')
        if found['state'] not in REOPENABLE:
            raise ProposalError('state_tidak_boleh')
        if any(p['message_id'] == found['message_id'] and p['state'] in ACTIVE for p in proposals):
            raise ProposalError('masih_aktif')
        if any(x['message_id'] == found['message_id'] and not x['used'] for x in permits):
            raise ProposalError('sudah_dibuka')
        save_rows(paths(deps).reopen, permits + [{'message_id': found['message_id'], 'proposal_id': proposal_id, 'used': False,
                                                  'reopened_at': deps.now().isoformat(timespec='seconds')}])
    log('reopen dipanggil=1')
    print('Izin satu kali dibuat: jalankan --run --send untuk usulan baru dengan kode baru.')


# ---------------------------------------------------------------- views

def age(created, now):
    hours = int((now - datetime.fromisoformat(created)).total_seconds() // 3600)
    return f'{hours} jam' if hours < 48 else f'{hours // 24} hari'


def show_list(deps):
    rows, now = load_proposals(deps), deps.now()
    print(f'{len(rows)} usulan')
    for p in rows:
        t = p['tracker']
        print(f"#{p['proposal_id']} | {sanitize(t['company'], 60) or '-'} | {sanitize(t['status'], 30) or '-'} -> {p['new_status']} | {p['state']} | {age(p['created_at'], now)}")


def show_one(deps, proposal_id):
    p = read_proposal(deps, proposal_id)
    if p is None:
        raise ProposalError('id_tidak_ditemukan')
    t = p['tracker']
    for label, value in (('id', p['proposal_id']), ('state', p['state']), ('mode', p['mode']), ('perusahaan', sanitize(t['company'], 80)), ('posisi', sanitize(t['position'], 80)),
                         ('baris', t['row']), ('status', f"{sanitize(t['status'], 40)} -> {p['new_status']}"), ('tanggal lamar', t['applied_date']),
                         ('tanggal email', p['email_date']), ('peringatan', ','.join(p['warnings']) or '-'), ('flags', ','.join(p['flags']) or '-'),
                         ('dibuat', p['created_at']), ('dikirim', p['sent_at']), ('berlaku sampai', p['expires_at']), ('salah kode', p['failed_attempts']),
                         ('sidik jari baris', p['row_fingerprint'][:16]), ('kutipan', sanitize(p['evidence'], MAX_EVIDENCE))):
        print(f'{label}: {value}')


def cancel(deps, proposal_id):
    set_state(deps, proposal_id, 'cancelled', ACTIVE)
    log('batal dipanggil=1')
    print('Usulan dibatalkan.')


# ---------------------------------------------------------------- demo

def make_demo(deps, directory):
    """TEST only, folder named *demo*: fake triage/extractions built from the sandbox 'Contoh ...' tracker rows (read-only)."""
    if worker.operator_mode() != 'TEST':
        raise ProposalError('hanya_test')
    base = Path(directory).expanduser().resolve()
    if 'demo' not in base.name.lower():
        raise ProposalError('direktori_ditolak')
    demo = Deps(directory=base, restrict=deps.restrict, now=deps.now)
    files = paths(demo)
    if files.extractions.exists() or files.triage.exists():
        raise ProposalError('demo_sudah_ada')
    usable = [r for r in read_tracker(deps, 'TEST') if normalize(r['status']) in ALLOWED_FROM][:3]
    if not usable:
        raise ProposalError('tak_ada_baris_demo')
    when, stamp = deps.now(), deps.now().isoformat(timespec='seconds')
    plan = [(r['company'], r['position'], r['applied_date'], status) for r, status in zip(usable, ('Rejected', 'Offer', 'Rejected'))]
    plan += [('Contoh Tanpa Baris Demo', 'Analyst', None, 'Rejected'), ('Contoh Tidak Jelas Demo', 'Analyst', None, 'Unknown')]
    phrase = {'Rejected': 'Contoh: kami tidak melanjutkan proses lamaran Anda.', 'Offer': 'Contoh: kami pleased to offer posisi ini kepada Anda.', 'Unknown': None}
    triage_rows, extractions = [], []
    for n, (company, role, applied, status) in enumerate(plan):
        mid = hashlib.sha256(f'demo-{n}'.encode()).hexdigest()[:32]
        triage_rows.append({'message_id': mid, 'internal_date_ms': int(when.timestamp() * 1000), 'label': 'PROGRESS', 'rule_id': 'DEMO', 'company': company, 'role': role})
        extractions.append({'message_id': mid, 'extractor_id': 'EX_DEMO', 'extractor_version': 2, 'status_hint': status, 'company': company, 'role': role,
                            'applied_on': applied, 'evidence': phrase[status], 'evidence_source': 'body', 'source': 'plain', 'flags': [], 'created_at': stamp})
    prepare(demo)                                                            # ACL before the first file
    save_rows(files.triage, triage_rows)
    save_rows(files.extractions, extractions)
    log(f'demo dibuat ekstraksi={len(extractions)}')
    print(f'Demo dibuat: ekstraksi={len(extractions)}. Arahkan perintah berikutnya ke folder ini dengan env {MAIL_DIR_VARIABLE}.')


# ---------------------------------------------------------------- CLI

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'{self.prog}: error: {message}', file=sys.stderr)
        raise SystemExit(64)


def proposal_id(text):
    if not re.fullmatch(r'[1-9][0-9]{0,9}', text):
        raise argparse.ArgumentTypeError('ID usulan harus bilangan bulat positif')
    return int(text)


def main(argv=None, deps=None):
    parser = Parser(description='CareerPilot: usulan perubahan dari email (tahap D1; tidak menulis ke Sheets).')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--run', action='store_true', help='bangun usulan; default DRY-RUN (tidak menyimpan/mengirim)')
    group.add_argument('--list', action='store_true', help='semua usulan')
    group.add_argument('--show', type=proposal_id, metavar='ID', help='detail satu usulan (tanpa kode)')
    group.add_argument('--cancel', type=proposal_id, metavar='ID', help='batalkan usulan new/sent')
    group.add_argument('--make-demo', metavar='DIREKTORI', help='mode TEST saja: data palsu di folder bernama "demo"')
    group.add_argument('--apply', type=proposal_id, metavar='ID', help='terapkan usulan; kode ditanyakan lewat getpass (tidak lewat argumen)')
    group.add_argument('--reopen', type=proposal_id, metavar='ID', help='izin satu kali usulan baru (kode baru) untuk usulan declined/expired/locked/cancelled')
    parser.add_argument('--send', action='store_true', help='dengan --run: simpan dan kirim ke Telegram')
    args = parser.parse_args(argv)
    if args.send and not args.run:
        parser.error('--send hanya untuk --run')
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    deps = deps or Deps()
    if args.run:
        return run(deps, args.send)
    try:
        if args.list:
            show_list(deps)
        elif args.show:
            show_one(deps, args.show)
        elif args.cancel:
            cancel(deps, args.cancel)
        elif args.reopen:
            reopen(deps, args.reopen)
        elif args.apply:
            result = apply_proposal(deps, args.apply, deps.read_secret('Kode persetujuan (tidak ditampilkan): '))
            print(f"{result['code']}: {result['message']}")
            return 0 if result['ok'] else 1
        else:
            make_demo(deps, args.make_demo)
        return 0
    except ProposalError as error:
        print('Gagal:', EXPLAIN.get(error.label, error.label))
        return 1
    except reminder.LockBusy:
        print('Gagal:', EXPLAIN['sedang_berjalan'])
        return 1
    except ManagerError as error:
        print('Gagal:', str(error) if error.code == 'configuration_error' else 'gagal membaca Google Sheets.')
        return 1 if error.code == 'configuration_error' else 2


if __name__ == '__main__':
    raise SystemExit(main())
