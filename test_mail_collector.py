"""Offline tests for careerpilot_mail_collector: fake Gmail, temp folder, no network, no real account."""
import contextlib
import io
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
import urllib.parse
from unittest.mock import patch

import careerpilot_mail_collector as collector
import careerpilot_mail_probe as probe
from careerpilot_mail_probe import MailError
from careerpilot_reminder import run_lock

NOW = 1_800_000_000.0
NOW_MS = int(NOW * 1000)
HOUR = 3_600_000
DAY = 86_400_000


class FakeGmail:
    """Lists newest first, 50 per page, honours after:<seconds>; get returns metadata only."""
    def __init__(self):
        self.calls, self.mail, self.fail_get, self.fail_list, self.list_error = [], {}, set(), None, None
        self.token_error = None

    def add(self, n, date_ms, sender='Rina HR <rina.secret@jobs.example.invalid>', subject=None):
        ident = f'{n:016x}'
        self.mail[ident] = {'internalDate': str(date_ms), 'headers': [
            ('From', sender), ('Subject', subject or f'SUBJEK-RAHASIA-{n}'), ('Date', 'x'),
            ('List-Unsubscribe', '<mailto:u@x.invalid>'), ('Authentication-Results', 'mx; spf=pass; dkim=pass; dmarc=fail')]}
        return ident

    def __call__(self, method, url, headers=None, form=None):
        self.calls.append((method, url))
        if url == probe.TOKEN_URI:
            if self.token_error: raise MailError(self.token_error)
            return {'access_token': 'FAKE-ACCESS-2', 'expires_in': 3599}
        parts = urllib.parse.urlparse(url)
        path, query = parts.path.split('/gmail/v1/')[1], urllib.parse.parse_qs(parts.query)
        if path == 'users/me/messages':
            if self.list_error: raise MailError(self.list_error)
            after = int(re.search(r'after:(\d+)', query['q'][0]).group(1))
            ids = [i for i, m in sorted(self.mail.items(), key=lambda kv: -int(kv[1]['internalDate'])) if int(m['internalDate']) // 1000 > after]
            start = int(query.get('pageToken', ['0'])[0])
            page = ids[start:start + int(query['maxResults'][0])]
            out = {'messages': [{'id': i} for i in page]}
            if start + len(page) < len(ids): out['nextPageToken'] = str(start + len(page))
            return out
        ident = path.rsplit('/', 1)[1]
        if ident in self.fail_get: raise MailError('URLError')
        if ident not in self.mail: raise MailError('http_404')
        m = self.mail[ident]
        return {'internalDate': m['internalDate'], 'payload': {'headers': [{'name': k, 'value': v} for k, v in m['headers']]}}

    def gets(self): return [u for _, u in self.calls if re.search(r'/messages/[0-9a-f]+\?', u)]


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / 'careerpilot-mail'
        self.logfile = Path(tmp.name) / 'collector.log'
        patcher = patch.object(collector, 'LOG_FILE', self.logfile); patcher.start(); self.addCleanup(patcher.stop)
        self.gmail, self.restricted, self.now = FakeGmail(), [], NOW
        self.deps = probe.Deps(directory=self.dir, http=self.gmail, now=lambda: self.now, clock=lambda: 0.0,
                               restrict=lambda f: self.restricted.append((Path(f), sorted(p.name for p in Path(f).iterdir()) if Path(f).exists() else [])))
        (self.dir).mkdir()
        (self.dir / 'token.json').write_text(json.dumps({'access_token': 'FAKE-ACCESS-1', 'refresh_token': 'FAKE-REFRESH-1', 'scope': probe.SCOPE,
                                                         'expires_at': NOW + 3000}))
        self.restricted.clear()

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = collector.main(list(argv), self.deps)
        return code, out.getvalue()

    def state(self): return json.loads((self.dir / 'state.json').read_text())
    def queue(self): return [json.loads(l) for l in (self.dir / 'queue.jsonl').read_text().splitlines()] if (self.dir / 'queue.jsonl').exists() else []
    def init(self, days=0): self.assertEqual(self.main('--init', *(['--since-days', str(days)] if days else []))[0], 0)
    def log(self): return self.logfile.read_text() if self.logfile.exists() else ''


class InitTests(Case):
    def test_default_and_since_days_and_refuse_existing(self):
        self.init(); self.assertEqual(self.state()['cursor_ms'], NOW_MS)
        code, out = self.main('--init'); self.assertEqual(code, 1); self.assertIn('State sudah ada', out)
        self.assertEqual(self.state()['cursor_ms'], NOW_MS)
        (self.dir / 'state.json').unlink(); self.init(7); self.assertEqual(self.state()['cursor_ms'], NOW_MS - 7 * DAY)

    def test_since_days_range_and_option_misuse(self):
        for argv in (('--init', '--since-days', '31'), ('--init', '--since-days', '-1'), ('--run', '--since-days', '3'), ('--status', '--limit', '3')):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit): collector.main(list(argv), self.deps)

    def test_run_and_status_need_init(self):
        self.assertEqual(self.main('--run')[0], 1); self.assertEqual(self.main('--status')[0], 1)
        self.assertEqual(self.gmail.calls, [])

    def test_acl_locked_before_any_file_is_written(self):
        self.init()
        self.assertEqual(self.restricted[0][0], self.dir)
        self.assertEqual(self.restricted[0][1], ['token.json'])         # state.json / lock did not exist yet when the folder was locked
        self.restricted.clear(); self.main('--run'); self.assertTrue(self.restricted)


class RunTests(Case):
    def setUp(self):
        super().setUp(); self.init()

    def test_first_run_collects_only_after_cursor_and_stores_metadata_only(self):
        self.gmail.add(1, NOW_MS - 3 * DAY); a = self.gmail.add(2, NOW_MS + 1000, subject='Undangan Interview'); b = self.gmail.add(3, NOW_MS + 2000)
        code, out = self.main('--run')
        self.assertEqual(code, 0); self.assertIn('baru=2 duplikat_dilewati=0 gagal=0', out)
        rows = self.queue(); self.assertEqual([r['message_id'] for r in rows], [a, b])
        self.assertEqual(set(rows[0]), {'message_id', 'internal_date_ms', 'from_domain', 'from_name', 'subject', 'unsub', 'spf', 'dkim', 'dmarc', 'status'})
        self.assertEqual((rows[0]['from_domain'], rows[0]['from_name'], rows[0]['unsub'], rows[0]['status']), ('jobs.example.invalid', 'Rina HR', True, 'baru'))
        self.assertEqual((rows[0]['spf'], rows[0]['dkim'], rows[0]['dmarc']), ('pass', 'pass', 'fail'))
        self.assertEqual(self.state()['cursor_ms'], NOW_MS + 2000)

    def test_no_full_address_or_body_stored_and_no_leak_in_stdout_or_log(self):
        self.gmail.add(1, NOW_MS + 1000)
        _, out = self.main('--run'); _, out2 = self.main('--status')
        stored = (self.dir / 'queue.jsonl').read_text() + (self.dir / 'state.json').read_text()
        for text in (stored,):
            self.assertNotIn('rina.secret', text); self.assertNotIn('@', text)
        for text in (out, out2, self.log()):
            for secret in ('SUBJEK-RAHASIA', 'rina', 'Rina', 'jobs.example', f'{1:016x}'): self.assertNotIn(secret, text)
        self.assertIn('RAHASIA', self.main('--show-queue')[1])

    def test_repeat_run_and_overlap_do_not_duplicate(self):
        self.gmail.add(1, NOW_MS + 1000); self.gmail.add(2, NOW_MS + 2000)
        self.main('--run'); code, out = self.main('--run')
        self.assertIn('baru=0 duplikat_dilewati=2', out); self.assertEqual(len(self.queue()), 2)
        self.gmail.add(3, NOW_MS + 3000); self.main('--run'); self.assertEqual(len(self.queue()), 3)
        self.assertEqual(len({r['message_id'] for r in self.queue()}), 3)

    def test_overlap_margin_catches_mail_slightly_older_than_cursor(self):
        self.gmail.add(1, NOW_MS + 10 * HOUR); self.main('--run')
        late = self.gmail.add(2, NOW_MS + 10 * HOUR - HOUR // 2)       # arrives late with an older internalDate, inside the 1h margin
        self.main('--run'); self.assertIn(late, [r['message_id'] for r in self.queue()])
        self.assertEqual(len(self.queue()), 2)

    def test_pagination_and_cap_lose_nothing(self):
        ids = [self.gmail.add(n, NOW_MS + n * 1000) for n in range(1, 451)]
        out = [self.main('--run')[1] for _ in range(3)]
        self.assertIn('baru=200', out[0]); self.assertIn('baru=200', out[1]); self.assertIn('baru=50', out[2])
        self.assertEqual([r['message_id'] for r in self.queue()], ids)
        self.assertEqual(self.state()['cursor_ms'], NOW_MS + 450 * 1000)
        self.assertTrue(any('pageToken' in u for _, u in self.gmail.calls))

    def test_cursor_never_moves_back(self):
        self.gmail.add(1, NOW_MS + 5000); self.main('--run')
        self.now += 100; self.gmail.mail.clear(); self.gmail.add(2, NOW_MS + 1000)      # inside margin, older than cursor
        self.main('--run'); self.assertEqual(self.state()['cursor_ms'], NOW_MS + 5000)

    def test_partial_failure_keeps_cursor_before_failed_mail(self):
        a = self.gmail.add(1, NOW_MS + 1000); b = self.gmail.add(2, NOW_MS + 2000); c = self.gmail.add(3, NOW_MS + 3000)
        self.gmail.fail_get = {b}
        code, out = self.main('--run')
        self.assertEqual(code, 1); self.assertEqual([r['message_id'] for r in self.queue()], [a])
        self.assertEqual(self.state()['cursor_ms'], NOW_MS + 1000); self.assertEqual(self.state()['failures'], 1)
        self.gmail.fail_get = set(); code, out = self.main('--run')
        self.assertEqual(code, 0); self.assertEqual([r['message_id'] for r in self.queue()], [a, b, c])
        self.assertEqual(self.state()['failures'], 0); self.assertEqual(self.state()['cursor_ms'], NOW_MS + 3000)

    def test_failed_mail_that_is_first_leaves_cursor_unchanged(self):
        a = self.gmail.add(1, NOW_MS + 1000); self.gmail.fail_get = {a}
        self.assertEqual(self.main('--run')[0], 1); self.assertEqual(self.state()['cursor_ms'], NOW_MS); self.assertEqual(self.queue(), [])

    def test_list_failure_token_error_and_scope_fail_closed(self):
        self.gmail.add(1, NOW_MS + 1000); before = (self.dir / 'queue.jsonl').exists()
        for setup in (lambda: setattr(self.gmail, 'list_error', 'URLError'),
                      lambda: (setattr(self.gmail, 'list_error', None), setattr(self.gmail, 'token_error', 'invalid_grant'), self.expire()),
                      lambda: (setattr(self.gmail, 'token_error', None), self.wrong_scope())):
            setup(); n = self.state()['failures']
            code, out = self.main('--run')
            self.assertEqual(code, 1); self.assertIn('Gagal:', out)
            self.assertEqual(self.state()['cursor_ms'], NOW_MS); self.assertEqual(self.state()['failures'], n + 1)
            self.assertEqual((self.dir / 'queue.jsonl').exists(), before)
        self.assertIn('error=scope_berbeda', self.log()); self.assertIn('invalid_grant', self.log())

    def expire(self):
        t = json.loads((self.dir / 'token.json').read_text()); t['expires_at'] = 0
        (self.dir / 'token.json').write_text(json.dumps(t)); (self.dir / 'client_secret.json').write_text(json.dumps({'installed': {'client_id': 'c', 'client_secret': 's'}}))

    def wrong_scope(self):
        t = json.loads((self.dir / 'token.json').read_text()); t.update(scope=probe.SCOPE + ' https://mail.google.com/', expires_at=NOW + 3000)
        (self.dir / 'token.json').write_text(json.dumps(t))

    def test_corrupt_state_and_queue_fail_closed_without_reinit(self):
        for bad in ('{not json', '[]', json.dumps({'cursor_ms': 'x'}), json.dumps({'cursor_ms': -1, 'processed': [], 'last_run_ms': None, 'failures': 0})):
            (self.dir / 'state.json').write_text(bad); calls = len(self.gmail.calls)
            code, out = self.main('--run'); self.assertEqual(code, 1); self.assertIn('rusak', out)
            self.assertEqual((self.dir / 'state.json').read_text(), bad); self.assertEqual(len(self.gmail.calls), calls)
            self.assertEqual(self.main('--status')[0], 1); self.assertEqual(self.main('--init')[0], 1)
        (self.dir / 'state.json').write_text(json.dumps({'cursor_ms': NOW_MS, 'processed': [], 'last_run_ms': None, 'failures': 0}))
        (self.dir / 'queue.jsonl').write_text('garbage\n'); self.assertEqual(self.main('--run')[0], 1)
        self.assertEqual((self.dir / 'queue.jsonl').read_text(), 'garbage\n')

    def test_full_queue_stops_adding_and_keeps_old_rows(self):
        old = [{'message_id': f'old{n}', 'internal_date_ms': 1, 'status': 'baru'} for n in range(collector.QUEUE_CAP - 1)]
        (self.dir / 'queue.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in old))
        a = self.gmail.add(1, NOW_MS + 1000); b = self.gmail.add(2, NOW_MS + 2000)
        code, out = self.main('--run')
        self.assertEqual(len(self.queue()), collector.QUEUE_CAP); self.assertEqual(self.queue()[:-1], old); self.assertEqual(self.queue()[-1]['message_id'], a)
        self.assertIn('antrean penuh', out); self.assertEqual(self.state()['cursor_ms'], NOW_MS + 1000)
        code, out = self.main('--run'); self.assertIn('baru=0', out); self.assertEqual(len(self.queue()), collector.QUEUE_CAP)
        self.assertNotIn(b, [r['message_id'] for r in self.queue()]); self.assertEqual(self.state()['cursor_ms'], NOW_MS + 1000)

    def test_processed_set_is_capped(self):
        for n in range(1, 6):
            self.gmail.add(n, NOW_MS + n)
        state = self.state(); state['processed'] = [f'p{n}' for n in range(collector.SEEN_CAP)]
        (self.dir / 'state.json').write_text(json.dumps(state)); self.main('--run')
        self.assertEqual(len(self.state()['processed']), collector.SEEN_CAP); self.assertEqual(self.state()['processed'][-1], f'{5:016x}')

    def test_deleted_message_is_skipped_not_retried_forever(self):
        a = self.gmail.add(1, NOW_MS + 1000); real = self.gmail.__call__
        def vanish(method, url, headers=None, form=None):
            if re.search(r'/messages/[0-9a-f]+\?', url): raise MailError('http_404')
            return real(method, url, headers, form)
        self.deps.http = vanish
        code, out = self.main('--run'); self.assertEqual(code, 0); self.assertIn('gagal=0', out)
        self.assertIn(a, self.state()['processed']); self.assertEqual(self.queue(), [])

    def test_two_concurrent_runs_are_refused_by_the_lock(self):
        self.gmail.add(1, NOW_MS + 1000)
        with run_lock(self.dir / 'collector.lock'):
            code, out = self.main('--run')
            self.assertEqual(code, 1); self.assertIn('Run lain', out); self.assertEqual(self.gmail.calls, [])
            self.assertEqual(self.main('--init')[0], 1)
        self.assertEqual(self.main('--run')[0], 0)

    def test_write_is_atomic_state_survives_failed_replace(self):
        self.gmail.add(1, NOW_MS + 1000); before = (self.dir / 'state.json').read_text()
        with patch('careerpilot_mail_collector.os.replace', side_effect=OSError):
            code, out = self.main('--run')
        self.assertEqual(code, 1); self.assertEqual((self.dir / 'state.json').read_text(), before); self.assertFalse((self.dir / 'queue.jsonl').exists())
        self.assertEqual(self.main('--run')[0], 0); self.assertEqual(len(self.queue()), 1)

    def test_write_goes_through_temp_file_then_replace(self):
        seen = []
        real = collector.os.replace
        with patch('careerpilot_mail_collector.os.replace', side_effect=lambda a, b: (seen.append((Path(a).name, Path(a).exists())), real(a, b))[1]):
            self.gmail.add(1, NOW_MS + 1000); self.main('--run')
        self.assertEqual(seen, [('queue.jsonl.tmp', True), ('state.json.tmp', True)])


class QueryAndSafetyTests(Case):
    def setUp(self):
        super().setUp(); self.init()

    def test_query_has_inbox_not_me_after_with_margin_and_is_short_and_encoded(self):
        self.gmail.add(1, NOW_MS + 1000); self.main('--run')
        url = [u for _, u in self.gmail.calls if u.startswith(probe.GMAIL_API + 'users/me/messages?')][0]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)['q'][0]
        self.assertIn('in:inbox', q); self.assertIn('-from:me', q); self.assertIn(f'after:{(NOW_MS - HOUR) // 1000}', q)
        self.assertIn('subject:(', q); self.assertLess(len(q), 1000); self.assertNotIn(' ', url); self.assertIn('%3A', url)
        self.assertLess(len(collector.build_query(NOW_MS)), 1000)

    def query(self):
        url = [u for _, u in self.gmail.calls if u.startswith(probe.GMAIL_API + 'users/me/messages?')][0]
        return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)['q'][0], url

    def test_query_has_all_three_clauses_in_one_group(self):
        q = collector.build_query(NOW_MS)
        self.assertTrue(q.startswith(f'in:inbox -from:me after:{NOW_MS // 1000} ( subject:('))
        self.assertTrue(q.endswith(' )')); self.assertEqual(q.count('('), q.count(')'))
        for word in collector.SUBJECT_WORDS: self.assertIn(word, q)
        for phrase in ('invite you', 'kami mengundang', 'next steps', 'langkah selanjutnya', 'unfortunately', 'sayangnya', 'not moving forward',
                       'other candidates', 'kandidat lain', 'tidak melanjutkan', 'regret to inform', 'pleased to offer', 'offer letter', 'job offer', 'penawaran kerja'):
            self.assertIn(f'"{phrase}"', q)
        self.assertIn('from:(careers OR career OR recruitment OR recruiting OR recruiter OR talent OR hiring OR hrd OR rekrutmen)', q)
        depth = 0
        for ch in q[:-2]:                          # nothing but the three clauses sits at depth 1; top-level OR cannot escape the group
            depth += (ch == '(') - (ch == ')')
        self.assertEqual(depth, 1); self.assertLess(len(q), 1000)
        self.assertEqual(q.count('"'), 30)

    def test_encoded_query_passes_the_allowlist_unchanged(self):
        self.gmail.add(1, NOW_MS + 1000); self.main('--run')
        q, url = self.query()
        self.assertEqual(q, collector.build_query(NOW_MS - HOUR)); self.assertNotIn('"', url); self.assertNotIn('(', url); self.assertNotIn(' ', url)

    def test_preview_uses_same_query_writes_nothing_and_caps(self):
        for n in range(1, 61): self.gmail.add(n, NOW_MS - n * 1000, subject=f'ZZZ-SUBJEK-{n}')
        self.gmail.add(99, NOW_MS - 40 * DAY)
        before = {f.name: f.read_bytes() for f in self.dir.iterdir()}; self.restricted.clear()
        code, out = self.main('--preview', '--days', '10')
        self.assertEqual(code, 0); self.assertEqual({f.name: f.read_bytes() for f in self.dir.iterdir()}, before)
        q, _ = self.query(); self.assertEqual(q, collector.build_query(NOW_MS - 10 * DAY))
        lines = out.splitlines(); self.assertEqual(len(lines), 51); self.assertIn('60 email cocok', lines[-1]); self.assertIn('ZZZ-SUBJEK-1 ', lines[0])
        self.assertEqual(len(self.gmail.gets()), 50)
        for bad in ('ZZZ', 'jobs.example', f'{1:016x}'): self.assertNotIn(bad, self.log())
        self.assertIn('preview days=10 total=60', self.log())
        self.assertEqual(self.restricted, [])
        run_q = (self.gmail.calls.clear(), self.main('--run'), self.query()[0])[2]
        self.assertEqual(run_q.split(' after:')[1].split(' ', 1)[1], q.split(' after:')[1].split(' ', 1)[1])

    def test_preview_default_30_days_and_day_limits(self):
        self.main('--preview'); self.assertEqual(self.query()[0], collector.build_query(NOW_MS - 30 * DAY))
        for argv in (('--preview', '--days', '0'), ('--preview', '--days', '366'), ('--run', '--days', '5')):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit): collector.main(list(argv), self.deps)
        self.assertEqual(self.main('--preview', '--days', '365')[0], 0)

    def test_only_get_requests_to_allowed_paths_with_header_metadata_only(self):
        self.gmail.add(1, NOW_MS + 1000); self.main('--run')
        for method, url in self.gmail.calls:
            self.assertEqual(method, 'GET')
            if url.startswith(probe.GMAIL_API):
                query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                self.assertTrue(set(query) <= {'q', 'maxResults', 'fields', 'pageToken', 'format', 'metadataHeaders'})
                self.assertNotIn('snippet', url); self.assertNotIn('full', url); self.assertNotIn('raw', url)
        get = self.gmail.gets()[0]; self.assertIn('format=metadata', get)
        self.assertEqual(sorted(urllib.parse.parse_qs(urllib.parse.urlparse(get).query)['metadataHeaders']), sorted(probe.SEARCH_HEADERS))

    def test_pagetoken_injection_rejected_end_to_end(self):
        class Evil(FakeGmail):
            def __call__(s, method, url, headers=None, form=None):
                out = super().__call__(method, url, headers, form)
                if 'pageToken' not in url and url.endswith('fields=messages%2Fid%2CnextPageToken') or 'nextPageToken' in url and 'pageToken=' not in url:
                    out['nextPageToken'] = 'a&labelIds=TRASH'
                return out
        self.gmail = Evil(); self.deps.http = self.gmail; self.gmail.add(1, NOW_MS + 1000)
        code, out = self.main('--run'); self.assertEqual(code, 1); self.assertIn('parameter_gmail_ditolak', out)
        self.assertEqual(self.state()['cursor_ms'], NOW_MS); self.assertEqual(self.queue(), [])
        self.assertFalse([u for _, u in self.gmail.calls if 'labelIds' in u])

    def test_source_has_no_write_calls_and_one_road_to_gmail(self):
        for name in ('careerpilot_mail_collector.py', 'careerpilot_mail_probe.py'):
            text = (Path(__file__).parent / name).read_text(encoding='utf-8')
            for forbidden in ('.send(', 'messages/send', 'modify', 'trash', 'batchDelete', "'POST'", 'gmail.modify', 'gmail.send', 'mail.google.com', 'format=full', "'raw'", 'urlopen'):
                if name.endswith('collector.py') or forbidden not in ("'POST'", 'modify', 'mail.google.com'):
                    self.assertNotIn(forbidden, text, f'{name}: {forbidden}')
        self.assertEqual(probe.SCOPE, 'https://www.googleapis.com/auth/gmail.readonly')
        self.assertNotIn('http(', (Path(__file__).parent / 'careerpilot_mail_collector.py').read_text(encoding='utf-8'))

    def test_log_has_only_counts_and_codes(self):
        self.gmail.add(1, NOW_MS + 1000, subject='ZZZ-SUBJEK'); self.main('--run'); self.gmail.list_error = 'URLError'; self.main('--run')
        log = self.log(); self.assertIn('baru=1', log); self.assertIn('error=URLError', log)
        for bad in ('ZZZ', 'jobs.example', 'rina', f'{1:016x}', 'FAKE'): self.assertNotIn(bad, log)

    def test_show_queue_and_status_output(self):
        self.gmail.add(1, NOW_MS + 1000, sender='Evil <x@a.invalid>', subject='Halo\x1b[2J\u202e' + 'z' * 200)
        for n in range(2, 6): self.gmail.add(n, NOW_MS + n * 1000)
        self.main('--run'); code, out = self.main('--show-queue', '--limit', '3')
        self.assertEqual(len(out.splitlines()), 3); self.assertNotIn('\x1b', out); self.assertNotIn('\u202e', out)
        line = self.main('--show-queue', '--limit', '5')[1].splitlines()[0]
        self.assertRegex(line, r'^\d{4}-\d\d-\d\d \d\d:\d\d \| a\.invalid \(Evil\) \| Halo.* \| unsub=ya \| pass/pass/fail$'); self.assertLessEqual(len(line.split(' | ')[2]), 100)
        status = self.main('--status')[1]
        for word in ('antrean: 5', 'kursor:', 'run terakhir:', 'kegagalan beruntun: 0', 'ukuran state:'): self.assertIn(word, status)
        for bad in ('Halo', 'SUBJEK', 'a.invalid'): self.assertNotIn(bad, status)


if __name__ == '__main__':
    unittest.main()
