"""CareerPilot email intelligence, stage A: incremental collector (headers only, Gmail read-only).

Only emails that arrive after --init are seen. Per email only metadata is kept locally (no address, body, snippet).
The only road to Gmail is careerpilot_mail_probe.gmail_get. Stage B (classification) reads queue.jsonl.
"""
import argparse
import json
import os
from pathlib import Path
import time
from datetime import datetime

import careerpilot_mail_probe as probe
from careerpilot_mail_probe import MailError, printable
from careerpilot_reminder import LockBusy, run_lock
from application_manager import JAKARTA

FETCH_CAP, QUEUE_CAP, SEEN_CAP, OVERLAP_MS, PAGE_SIZE, MAX_PAGES = 200, 2000, 5000, 3_600_000, 50, 100
SUBJECT_WORDS = ('application', 'lamaran', 'melamar', 'applying', 'applied', 'interview', 'wawancara', 'assessment', 'test', 'tes',
                 'psikotes', 'undangan', 'invitation', 'status', 'update', 'result', 'hasil', 'seleksi', 'pengumuman', 'offer',
                 'kontrak', 'contract', 'candidacy', 'rekrutmen', 'recruitment')
PHRASES = ('invite you', 'kami mengundang', 'next steps', 'langkah selanjutnya', 'unfortunately', 'sayangnya', 'not moving forward',
           'other candidates', 'kandidat lain', 'tidak melanjutkan', 'regret to inform', 'pleased to offer', 'offer letter', 'job offer',
           'penawaran kerja')
SENDERS = ('careers', 'career', 'recruitment', 'recruiting', 'recruiter', 'talent', 'hiring', 'hrd', 'rekrutmen')
# Three clauses inside ONE group, so -from:me and after: apply to all of them.
QUERY_TAIL = ('( subject:(' + ' OR '.join(SUBJECT_WORDS) + ') OR ' + ' OR '.join(f'"{p}"' for p in PHRASES)
              + ' OR from:(' + ' OR '.join(SENDERS) + ') )')
LOG_FILE = Path(__file__).resolve().parent / '.careerpilot-mail-collector.log'
EXPLAIN = {**probe.EXPLAIN,
           'state_sudah_ada': 'State sudah ada; --init ditolak. Hapus state.json (dan queue.jsonl) secara manual jika ingin mengulang.',
           'belum_init': 'Belum ada state. Jalankan --init dulu.',
           'state_rusak': 'state.json rusak/tak terbaca; tidak diinisialisasi ulang otomatis. Periksa atau hapus manual.',
           'antrean_rusak': 'queue.jsonl rusak/tak terbaca; tidak diubah. Periksa atau hapus manual.',
           'sedang_berjalan': 'Run lain sedang berjalan (lock); tidak ada yang diubah.',
           'penyimpanan_gagal': 'Gagal menulis state/antrean; kursor tidak dimajukan.',
           'terlalu_banyak_hasil': 'Hasil daftar terlalu banyak; tidak ada yang disimpan.'}


def paths(deps):
    base = Path(deps.directory or probe.mail_dir())
    return base, base / 'state.json', base / 'queue.jsonl', base / 'collector.lock'


def prepare(deps):
    """Folder locked to the current user BEFORE any file (state, queue, lock) is created."""
    base = paths(deps)[0]
    base.mkdir(parents=True, exist_ok=True)
    deps.restrict(base)


def atomic_write(path, text):
    temporary = path.with_name(path.name + '.tmp')
    try:
        temporary.write_text(text, encoding='utf-8', newline='\n')
        os.replace(temporary, path)
    except OSError:
        raise MailError('penyimpanan_gagal') from None


def load_state(deps):
    path = paths(deps)[1]
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        raise MailError('belum_init') from None
    except OSError:
        raise MailError('state_rusak') from None
    try:
        state = json.loads(raw)
        ok = (isinstance(state, dict) and type(state['cursor_ms']) is int and state['cursor_ms'] >= 0
              and isinstance(state['processed'], list) and all(isinstance(i, str) for i in state['processed'])
              and type(state['last_run_ms']) in (int, type(None)) and type(state['failures']) is int and state['failures'] >= 0)
    except (ValueError, KeyError):
        ok = False
    if not ok:
        raise MailError('state_rusak')
    return state


def save_state(deps, state):
    state['processed'] = state['processed'][-SEEN_CAP:]
    atomic_write(paths(deps)[1], json.dumps(state))


def load_queue(deps):
    try:
        lines = paths(deps)[2].read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        raise MailError('antrean_rusak') from None
    try:
        rows = [json.loads(line) for line in lines if line.strip()]
        if not all(isinstance(r, dict) and isinstance(r.get('message_id'), str) and type(r.get('internal_date_ms')) is int for r in rows):
            raise ValueError
    except ValueError:
        raise MailError('antrean_rusak') from None
    return rows


def save_queue(deps, rows):
    atomic_write(paths(deps)[2], ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))


def log(line):
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as handle:
            handle.write(f'{datetime.now(JAKARTA):%Y-%m-%d %H:%M:%S} {line}\n')
    except OSError:
        pass


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, JAKARTA).strftime('%Y-%m-%d %H:%M WIB')


# ---------------------------------------------------------------- fetching

def build_query(after_ms):
    query = f'in:inbox -from:me after:{max(after_ms, 0) // 1000} {QUERY_TAIL}'
    assert len(query) < probe.MAX_QUERY
    return query


def list_ids(deps, token, query):
    ids, page = [], None
    for _ in range(MAX_PAGES):
        params = {'q': query, 'maxResults': PAGE_SIZE, 'fields': 'messages/id,nextPageToken', **({'pageToken': page} if page else {})}
        listing = probe.gmail_get(deps, token, 'users/me/messages', params)
        ids += [m['id'] for m in listing.get('messages') or [] if isinstance(m, dict) and isinstance(m.get('id'), str)]
        page = listing.get('nextPageToken')
        if not page:
            return ids
    raise MailError('terlalu_banyak_hasil')


def row_from(message_id, meta):
    headers = {}
    for h in (meta.get('payload') or {}).get('headers', []):
        if isinstance(h, dict) and isinstance(h.get('name'), str):
            headers.setdefault(h['name'].lower(), []).append(h.get('value'))
    date = int(meta['internalDate'])
    domain, name = probe.sender((headers.get('from') or [''])[0])
    spf, dkim, dmarc = probe.auth_results(headers.get('authentication-results', [])).split('/')
    return {'message_id': message_id, 'internal_date_ms': date, 'from_domain': domain, 'from_name': name,
            'subject': printable((headers.get('subject') or [''])[0], 200),
            'unsub': any(str(v or '').strip() for v in headers.get('list-unsubscribe', [])),
            'spf': spf, 'dkim': dkim, 'dmarc': dmarc, 'status': 'baru'}


def collect(deps, state, queue):
    """Returns (new_rows, new_cursor, duplicates, failed). List/token errors raise; a failed get stops the run there."""
    token = probe.usable_token(deps)
    ids = list_ids(deps, token, build_query(state['cursor_ms'] - OVERLAP_MS))
    known = set(state['processed']) | {r['message_id'] for r in queue}
    fresh = [i for i in dict.fromkeys(ids) if i not in known]
    duplicates = len(set(ids)) - len(fresh)
    # Gmail lists newest first; fetch oldest first so whatever is left (cap, failure) is always NEWER than the cursor.
    fresh.reverse()
    room = min(FETCH_CAP, QUEUE_CAP - len(queue))
    rows, cursor, failed = [], state['cursor_ms'], 0
    clean_prefix = True                         # cursor may only follow rows that come before the first failure
    for message_id in fresh[:room]:
        try:
            meta = probe.gmail_get(deps, token, f'users/me/messages/{message_id}',
                                   {'format': 'metadata', 'metadataHeaders': list(probe.SEARCH_HEADERS), 'fields': 'internalDate,payload/headers'})
            row = row_from(message_id, meta)
        except MailError as error:
            if error.label == 'http_404':       # deleted meanwhile: nothing to fetch, never retry
                rows.append({'message_id': message_id, 'skip': True})
                continue
            failed, clean_prefix = failed + 1, False
            break
        except (KeyError, ValueError, TypeError, OverflowError):
            failed, clean_prefix = failed + 1, False
            break
        rows.append(row)
        if clean_prefix:
            cursor = max(cursor, row['internal_date_ms'])
    return rows, cursor, duplicates, failed, len(fresh) > room


def run(deps):
    started = deps.clock()
    prepare(deps)
    try:
        with run_lock(paths(deps)[3]):
            state, queue = load_state(deps), load_queue(deps)
            try:
                rows, cursor, duplicates, failed, more = collect(deps, state, queue)
            except MailError as error:
                state.update(failures=state['failures'] + 1, last_run_ms=int(deps.now() * 1000))
                save_state(deps, state)
                log(f'run gagal error={error.label} gagal_beruntun={state["failures"]}')
                raise
            new = [r for r in rows if not r.get('skip')]
            save_queue(deps, queue + new)           # queue first: a crash in between only costs a harmless re-fetch (dedup)
            state.update(cursor_ms=max(state['cursor_ms'], cursor), processed=state['processed'] + [r['message_id'] for r in rows],
                         last_run_ms=int(deps.now() * 1000), failures=state['failures'] + 1 if failed else 0)
            save_state(deps, state)
    except LockBusy:
        raise MailError('sedang_berjalan') from None
    full = len(queue) + len(new) >= QUEUE_CAP and more
    log(f'run baru={len(new)} duplikat={duplicates} gagal={failed} antrean_penuh={int(full)} gagal_beruntun={state["failures"]}')
    print(f'baru={len(new)} duplikat_dilewati={duplicates} gagal={failed}')
    if failed:
        print('Gagal sebagian: email yang gagal dicoba lagi di run berikutnya (kursor tidak melewatinya)')
    if full:
        print('antrean penuh (2000): berhenti menambah; yang lama tidak dibuang')
    elif more:
        print('masih ada email tersisa; jalankan --run lagi')
    print(f'{deps.clock() - started:.1f} detik | kursor baru: {stamp(state["cursor_ms"])}')
    return 1 if failed else 0


def init(deps, since_days):
    prepare(deps)
    try:
        with run_lock(paths(deps)[3]):
            if paths(deps)[1].exists():
                raise MailError('state_sudah_ada')
            cursor = int(deps.now() * 1000) - since_days * 86_400_000
            save_state(deps, {'cursor_ms': cursor, 'processed': [], 'last_run_ms': None, 'failures': 0})
    except LockBusy:
        raise MailError('sedang_berjalan') from None
    log(f'init since_days={since_days}')
    print(f'state dibuat; kursor awal: {stamp(cursor)}')


def show_row(r):
    name = printable(r.get('from_name'), 30)
    print(f"{stamp(r['internal_date_ms'])[:16]} | {printable(r.get('from_domain'), 60)}{f' ({name})' if name else ''} | "
          f"{printable(r.get('subject'), 100)} | unsub={'ya' if r.get('unsub') else 'tidak'} | "
          f"{printable(r.get('spf'), 10)}/{printable(r.get('dkim'), 10)}/{printable(r.get('dmarc'), 10)}")


def show_queue(deps, limit):
    for r in load_queue(deps)[-limit:]:
        show_row(r)


PREVIEW_ROWS = 50


def preview(deps, days):
    """Same query as --run but after = now - N days; no cursor, nothing written (no state, queue, lock, ACL, subject in log)."""
    started = deps.clock()
    token = probe.usable_token(deps)
    ids = list(dict.fromkeys(list_ids(deps, token, build_query(int(deps.now() * 1000) - days * 86_400_000))))
    failed = 0
    for message_id in ids[:PREVIEW_ROWS]:                  # Gmail lists newest first
        try:
            meta = probe.gmail_get(deps, token, f'users/me/messages/{message_id}',
                                   {'format': 'metadata', 'metadataHeaders': list(probe.SEARCH_HEADERS), 'fields': 'internalDate,payload/headers'})
            show_row(row_from(message_id, meta))
        except (MailError, KeyError, ValueError, TypeError, OverflowError):
            failed += 1
    log(f'preview days={days} total={len(ids)} gagal={failed}')
    print(f'{len(ids)} email cocok (ditampilkan maks. {PREVIEW_ROWS}), gagal={failed}, {deps.clock() - started:.1f} detik')
    return 1 if failed else 0


def status(deps):
    state, queue = load_state(deps), load_queue(deps)
    print(f'antrean: {len(queue)}')
    print(f'kursor: {stamp(state["cursor_ms"])}')
    print(f'run terakhir: {stamp(state["last_run_ms"]) if state["last_run_ms"] else "belum pernah"}')
    print(f'kegagalan beruntun: {state["failures"]}')
    print(f'ukuran state: {paths(deps)[1].stat().st_size} byte')


def main(argv=None, deps=None):
    parser = argparse.ArgumentParser(description='CareerPilot email collector (tahap A, header saja, gmail.readonly).')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--init', action='store_true', help='tetapkan kursor awal (sekali)')
    group.add_argument('--run', action='store_true', help='ambil email baru ke antrean')
    group.add_argument('--show-queue', action='store_true', help='tampilkan metadata antrean')
    group.add_argument('--preview', action='store_true', help='uji kueri yang sama dengan --run, tanpa menulis apa pun')
    group.add_argument('--status', action='store_true', help='ringkasan state tanpa subjek/pengirim')
    parser.add_argument('--since-days', type=probe.bounded(0, 30), default=None, metavar='0-30', help='--init: mundur N hari (default 0)')
    parser.add_argument('--limit', type=probe.bounded(1, QUEUE_CAP), default=None, metavar='N', help='--show-queue: N terakhir (default 20)')
    parser.add_argument('--days', type=probe.bounded(1, 365), default=None, metavar='1-365', help='--preview: N hari terakhir (default 30)')
    args = parser.parse_args(argv)
    if args.days is not None and not args.preview:
        parser.error('--days hanya untuk --preview')
    if args.since_days is not None and not args.init:
        parser.error('--since-days hanya untuk --init')
    if args.limit is not None and not args.show_queue:
        parser.error('--limit hanya untuk --show-queue')
    deps = deps or probe.Deps()
    try:
        if args.init:
            init(deps, args.since_days or 0)
        elif args.run:
            return run(deps)
        elif args.preview:
            return preview(deps, args.days or 30)
        elif args.show_queue:
            show_queue(deps, args.limit or 20)
        else:
            status(deps)
        return 0
    except MailError as error:
        print('Gagal:', EXPLAIN.get(error.label, error.label))
        if args.run and error.label in ('belum_init', 'state_rusak', 'antrean_rusak', 'sedang_berjalan'):
            log(f'run ditolak error={error.label}')
        return 1
    finally:
        getattr(deps.http, 'close', lambda: None)()


if __name__ == '__main__':
    raise SystemExit(main())
