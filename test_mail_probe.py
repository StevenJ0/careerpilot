"""Offline tests for careerpilot_mail_probe: fake Google (token + Gmail), temp folder, no network, no real account."""
import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

import careerpilot_mail_probe as probe
from careerpilot_mail_probe import MailError

NOW = 1_800_000_000.0
FAKE_CLIENT_ID = 'FAKE-CLIENT-ID.apps.example.invalid'
FAKE_CLIENT_SECRET = 'FAKE-CLIENT-SECRET-0xdeadbeef'
SECRETS = ('FAKE-ACCESS-1', 'FAKE-ACCESS-2', 'FAKE-REFRESH-1', FAKE_CLIENT_SECRET, 'FAKE-CODE')
MESSAGES = {f'18f3a0c1d2e4b5a{n}': {'Date': f'Mon, 7 Dec 2026 0{n}:00:00 +0700', 'From': f'Pengirim {n} <p{n}@example.invalid>',
                                    'Subject': f'SUBJEK-RAHASIA-{n}'} for n in range(1, 6)}


class FakeGoogle:
    def __init__(self):
        self.calls, self.scope, self.refresh_error, self.revoke_error = [], probe.SCOPE, None, None
        self.refresh_scope, self.with_refresh_token, self.messages, self.gmail_error = None, True, dict(MESSAGES), None
        self.estimate, self.internal = 1234, {}

    def __call__(self, method, url, headers=None, form=None):
        self.calls.append((method, url, headers or {}, form))
        if url == probe.TOKEN_URI:
            if form['grant_type'] == 'refresh_token':
                if self.refresh_error: raise MailError(self.refresh_error)
                return {'access_token': 'FAKE-ACCESS-2', 'expires_in': 3599, **({'scope': self.refresh_scope} if self.refresh_scope else {})}
            return {'access_token': 'FAKE-ACCESS-1', **({'refresh_token': 'FAKE-REFRESH-1'} if self.with_refresh_token else {}),
                    'expires_in': 3599, 'scope': self.scope, 'token_type': 'Bearer'}
        if url == probe.REVOKE_URI:
            if self.revoke_error: raise MailError(self.revoke_error)
            return {}
        if url.startswith(probe.GMAIL_API):
            if self.gmail_error: raise MailError(self.gmail_error)
            path = urllib.parse.urlparse(url).path.split('/gmail/v1/')[1]
            if path == 'users/me/messages':
                return {'messages': [{'id': i} for i in self.messages], 'resultSizeEstimate': self.estimate}
            ident = path.rsplit('/', 1)[1]
            meta = {'payload': {'headers': [{'name': k, 'value': x} for k, v in self.messages[ident].items() for x in (v if isinstance(v, list) else [v])]}}
            return {**meta, **({'internalDate': self.internal[ident]} if ident in self.internal else {})}
        raise AssertionError('unexpected call ' + url)

    def gmail(self): return [c for c in self.calls if c[1].startswith(probe.GMAIL_API)]
    def to(self, uri): return [c for c in self.calls if c[1] == uri]


class MailCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'careerpilot-mail'
        self.dir.mkdir()
        (self.dir / 'client_secret.json').write_text(json.dumps({'installed': {
            'client_id': FAKE_CLIENT_ID, 'client_secret': FAKE_CLIENT_SECRET,
            'auth_uri': 'https://evil.example.invalid/auth', 'token_uri': 'https://evil.example.invalid/token'}}))
        self.google, self.restricted, self.browser_urls = FakeGoogle(), [], []
        self.wrong_state, self.denied = False, False
        self.deps = probe.Deps(directory=self.dir, http=self.google, now=lambda: NOW, open_browser=self.open_browser,
                               restrict=lambda folder: self.restricted.append((Path(folder), (Path(folder) / 'token.json').exists())))

    def open_browser(self, url):
        self.browser_urls.append(url)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        redirect = urllib.parse.urlparse(query['redirect_uri'])
        reply = 'error=access_denied&state=' + query['state'] if self.denied else \
            f"code=FAKE-CODE&state={'WRONG' if self.wrong_state else query['state']}"
        def hit():
            connection = http.client.HTTPConnection(redirect.hostname, redirect.port, timeout=10)
            connection.request('GET', '/?' + reply); connection.getresponse().read(); connection.close()
        threading.Thread(target=hit, daemon=True).start()

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertNoLogs():
            code = probe.main(list(argv), self.deps)
        self.assertEqual(err.getvalue(), '')
        for secret in SECRETS: self.assertNotIn(secret, out.getvalue(), secret)
        return code, out.getvalue()

    def write_token(self, **changes):
        token = {'refresh_token': 'FAKE-REFRESH-1', 'access_token': 'FAKE-ACCESS-1', 'scope': probe.SCOPE, 'expires_at': NOW + 3000, 'token_type': 'Bearer'}
        (self.dir / 'token.json').write_text(json.dumps({**token, **changes}))

    def token(self): return json.loads((self.dir / 'token.json').read_text())
    def snapshot(self): return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.dir.iterdir()}


LIST_PARAMS = {'q': 'in:inbox', 'maxResults': 5, 'fields': 'messages/id'}
GET_PARAMS = {'format': 'metadata', 'metadataHeaders': ['From'], 'fields': 'payload/headers'}
FIVE = ['Authentication-Results', 'Date', 'From', 'List-Unsubscribe', 'Subject']


class AuthorizeTests(MailCase):
    def test_success_saves_a_readonly_token_and_prints_only_the_result(self):
        code, out = self.run_main('--authorize')
        self.assertEqual(code, 0); self.assertTrue(out.rstrip().endswith('\notorisasi berhasil'))
        token = self.token()
        self.assertEqual((token['scope'], token['refresh_token'], token['access_token']), (probe.SCOPE, 'FAKE-REFRESH-1', 'FAKE-ACCESS-1'))
        self.assertEqual(token['expires_at'], NOW + 3599); self.assertNotIn(FAKE_CLIENT_SECRET, (self.dir / 'token.json').read_text())
        self.assertEqual(self.restricted, [(self.dir, False)])           # folder locked before token.json existed

    def test_authorization_request_asks_for_exactly_one_scope_with_pkce(self):
        self.run_main('--authorize')
        parsed = urllib.parse.urlparse(self.browser_urls[0]); query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(f'{parsed.scheme}://{parsed.netloc}{parsed.path}', probe.AUTH_URI)
        self.assertEqual(query['scope'], [probe.SCOPE]); self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(query['response_type'], ['code']); self.assertTrue(query['redirect_uri'][0].startswith('http://127.0.0.1:'))
        exchange = self.google.to(probe.TOKEN_URI)[0][3]
        challenge = probe.base64.urlsafe_b64encode(hashlib.sha256(exchange['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(query['code_challenge'], [challenge])

    def test_endpoints_come_from_the_code_not_from_the_client_file(self):
        self.run_main('--authorize')
        self.assertTrue(all('evil.example' not in c[1] for c in self.google.calls)); self.assertNotIn('evil.example', self.browser_urls[0])

    def test_a_different_scope_is_refused_revoked_and_not_saved(self):
        for granted in (probe.SCOPE + ' https://www.googleapis.com/auth/gmail.modify', 'https://www.googleapis.com/auth/gmail.modify', ''):
            self.google.scope, self.google.calls = granted, []
            code, out = self.run_main('--authorize')
            self.assertEqual(code, 1, granted); self.assertIn('scope', out); self.assertFalse((self.dir / 'token.json').exists())
            self.assertEqual(self.google.to(probe.REVOKE_URI)[0][3], {'token': 'FAKE-REFRESH-1'})

    def test_wrong_state_or_denial_never_reaches_the_token_endpoint(self):
        for flag in ('wrong_state', 'denied'):
            setattr(self, flag, True); self.google.calls = []
            self.assertEqual(self.run_main('--authorize')[0], 1)
            self.assertEqual(self.google.to(probe.TOKEN_URI), []); self.assertFalse((self.dir / 'token.json').exists())
            setattr(self, flag, False)

    def test_no_refresh_token_is_a_failure(self):
        self.google.with_refresh_token = False
        self.assertEqual(self.run_main('--authorize')[0], 1); self.assertFalse((self.dir / 'token.json').exists())

    def test_missing_or_broken_client_file_is_reported_without_its_content(self):
        for content in (None, '{"web": {"client_id": "x"}}', 'not json'):
            (self.dir / 'client_secret.json').unlink(missing_ok=True)
            if content: (self.dir / 'client_secret.json').write_text(content)
            code, out = self.run_main('--authorize')
            self.assertEqual(code, 1); self.assertIn('client_secret.json', out); self.assertNotIn('not json', out)
        self.assertEqual(self.google.calls, [])

    def test_nothing_is_saved_if_the_folder_cannot_be_locked(self):
        def refuse(folder): raise MailError('acl_gagal')
        self.deps.restrict = refuse
        self.assertEqual(self.run_main('--authorize')[0], 1); self.assertFalse((self.dir / 'token.json').exists())
        self.assertFalse((self.dir / 'token.json.tmp').exists())

    def test_loopback_times_out_cleanly(self):
        with self.assertRaises(MailError) as raised:
            probe.loopback_code(lambda redirect: ('http://example.invalid', 'S'), lambda url: None, probe.time.monotonic, timeout=1)
        self.assertEqual(raised.exception.label, 'waktu_habis')


class StatusTests(MailCase):
    def test_status_reports_state_and_refresh_test_without_secrets(self):
        self.write_token()
        code, out = self.run_main('--status')
        self.assertEqual(code, 0)
        for text in ('token: ada', f'scope tersimpan: {probe.SCOPE}', 'refresh token: ada', 'kedaluwarsa sekitar', '50 menit lagi', 'uji refresh: berhasil'):
            self.assertIn(text, out)
        self.assertEqual(self.token()['access_token'], 'FAKE-ACCESS-2')       # the refreshed token was stored
        self.assertEqual(self.restricted, [(self.dir, True)])

    def test_expired_access_token_is_said_so(self):
        self.write_token(expires_at=NOW - 10)
        self.assertIn('sudah lewat', self.run_main('--status')[1])

    def test_invalid_grant_says_to_reauthorize_and_leaks_nothing(self):
        self.write_token(); self.google.refresh_error = 'invalid_grant'
        code, out = self.run_main('--status')
        self.assertEqual(code, 1)
        for text in ('uji refresh: gagal', 'invalid_grant', '--authorize'): self.assertIn(text, out)
        self.assertEqual(self.token()['access_token'], 'FAKE-ACCESS-1')

    def test_no_token_says_how_to_start(self):
        code, out = self.run_main('--status'); self.assertEqual(code, 1); self.assertIn('--authorize', out)
        self.assertEqual(self.google.calls, [])

    def test_stored_scope_other_than_readonly_is_refused_before_any_request(self):
        for scope in (probe.SCOPE + ' https://www.googleapis.com/auth/gmail.send', 'https://mail.google.com/'):
            self.write_token(scope=scope)
            code, out = self.run_main('--status')
            self.assertEqual(code, 1); self.assertIn('Scope', out)
        self.assertEqual(self.google.calls, [])

    def test_a_refresh_that_widens_the_scope_is_refused_and_not_saved(self):
        self.write_token(); self.google.refresh_scope = probe.SCOPE + ' https://www.googleapis.com/auth/gmail.modify'
        self.assertEqual(self.run_main('--status')[0], 1); self.assertEqual(self.token()['access_token'], 'FAKE-ACCESS-1')

    def test_corrupt_token_file(self):
        (self.dir / 'token.json').write_text('{"refresh_token": 1}')
        code, out = self.run_main('--status'); self.assertEqual(code, 1); self.assertIn('token.json tidak terbaca', out)


class ListTests(MailCase):
    def setUp(self):
        super().setUp(); self.write_token()

    def test_lists_five_emails_asking_only_for_metadata_headers(self):
        code, out = self.run_main('--list')
        self.assertEqual(code, 0)
        for n in range(1, 6): self.assertIn(f'SUBJEK-RAHASIA-{n}', out)
        self.assertRegex(out, r'5 email, \d+\.\d detik')
        calls = self.google.gmail()
        self.assertEqual(len(calls), 6)
        first = urllib.parse.parse_qs(urllib.parse.urlparse(calls[0][1]).query)
        self.assertEqual((first['q'], first['maxResults']), (['in:inbox'], ['5']))
        for method, url, headers, form in calls[1:]:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            self.assertEqual(query['format'], ['metadata']); self.assertEqual(sorted(query['metadataHeaders']), ['Date', 'From', 'Subject'])
            self.assertEqual(query['fields'], ['payload/headers'])
        for method, url, headers, form in calls:
            self.assertEqual(method, 'GET'); self.assertIsNone(form)
            self.assertEqual(headers, {'Authorization': 'Bearer FAKE-ACCESS-1'})
            for banned in ('format=full', 'format=raw', 'attachments', 'body', '/send', '/modify', '/trash'): self.assertNotIn(banned, url)

    def test_writes_no_file_and_logs_nothing(self):
        before = self.snapshot()
        self.run_main('--list')                                   # run_main also asserts no log records and empty stderr
        self.assertEqual(self.snapshot(), before)
        with patch.object(probe.Path, 'write_text') as write, patch.object(probe.Path, 'write_bytes') as raw, patch('builtins.open') as opened:
            self.run_main('--list')
        write.assert_not_called(); raw.assert_not_called(); opened.assert_not_called()

    def test_near_expiry_token_is_refreshed_first_and_used(self):
        self.write_token(expires_at=NOW + 10)
        self.run_main('--list')
        self.assertEqual(len(self.google.to(probe.TOKEN_URI)), 1)
        self.assertTrue(all(c[2] == {'Authorization': 'Bearer FAKE-ACCESS-2'} for c in self.google.gmail()))

    def test_fresh_token_is_not_refreshed(self):
        self.run_main('--list'); self.assertEqual(self.google.to(probe.TOKEN_URI), [])

    def test_terminal_control_characters_in_headers_are_neutralised(self):
        self.google.messages = {'18f3a0c1d2e4b5a1': {'Date': 'x', 'From': 'a\x1b[31m', 'Subject': 'Halo\x07\r\nbaris'}}
        self.google.messages['18f3a0c1d2e4b5a1']['Subject'] += '\u202e\u2028'
        out = self.run_main('--list')[1]
        for bad in ('\x1b', '\x07', '\u202e', '\u2028'): self.assertNotIn(bad, out)

    def test_empty_inbox(self):
        self.google.messages = {}
        code, out = self.run_main('--list'); self.assertEqual(code, 0); self.assertIn('INBOX kosong', out)

    def test_gmail_error_shows_only_a_code(self):
        self.google.gmail_error = 'http_403'
        code, out = self.run_main('--list'); self.assertEqual(code, 1); self.assertIn('http_403', out)

    def test_wider_stored_scope_blocks_listing(self):
        self.write_token(scope=probe.SCOPE + ' https://www.googleapis.com/auth/gmail.modify')
        self.assertEqual(self.run_main('--list')[0], 1); self.assertEqual(self.google.calls, [])

    def test_no_token_means_no_request(self):
        (self.dir / 'token.json').unlink()
        code, out = self.run_main('--list'); self.assertEqual(code, 1); self.assertIn('--authorize', out); self.assertEqual(self.google.calls, [])


class RevokeTests(MailCase):
    def test_revoke_then_removes_the_token_file(self):
        self.write_token()
        code, out = self.run_main('--revoke')
        self.assertEqual(code, 0); self.assertIn('token dicabut', out); self.assertIn('token.json dihapus', out)
        self.assertEqual(self.google.to(probe.REVOKE_URI)[0][3], {'token': 'FAKE-REFRESH-1'}); self.assertFalse((self.dir / 'token.json').exists())

    def test_already_invalid_token_is_still_cleaned_up(self):
        self.write_token(); self.google.revoke_error = 'invalid_token'
        code, out = self.run_main('--revoke'); self.assertEqual(code, 0); self.assertFalse((self.dir / 'token.json').exists())

    def test_failed_revocation_keeps_the_token_so_it_can_be_retried(self):
        self.write_token(); self.google.revoke_error = 'URLError'
        code, out = self.run_main('--revoke'); self.assertEqual(code, 1); self.assertTrue((self.dir / 'token.json').exists())

    def test_revoke_without_token(self):
        self.assertEqual(self.run_main('--revoke')[0], 1); self.assertEqual(self.google.calls, [])


class ParameterGuardTests(MailCase):
    TOKEN = {'access_token': 'FAKE-ACCESS-1'}

    def refused(self, path, params):
        with self.assertRaises(MailError, msg=str(params)) as raised: probe.gmail_get(self.deps, self.TOKEN, path, params)
        self.assertEqual(raised.exception.label, 'parameter_gmail_ditolak')

    def test_list_refuses_everything_but_q_maxresults_and_fixed_fields(self):
        base = {'q': 'x', 'maxResults': 5, 'fields': 'messages/id'}
        for extra in ({'labelIds': 'INBOX'}, {'includeSpamTrash': 'true'}, {'format': 'full'}, {'key': 'x'}, {'alt': 'media'}):
            self.refused('users/me/messages', {**base, **extra})
        for bad in ({'maxResults': 0}, {'maxResults': 51}, {'maxResults': True}, {'maxResults': '5'}, {'maxResults': None}, {'q': 5}, {'q': 'x' * 1001},
                    {'fields': 'messages/id,snippet'}, {'fields': 'messages'}, {'fields': '*'}):
            self.refused('users/me/messages', {**base, **bad})
        for missing in ('maxResults', 'fields'):
            self.refused('users/me/messages', {k: v for k, v in base.items() if k != missing})
        self.assertEqual(self.google.calls, [])
        probe.gmail_get(self.deps, self.TOKEN, 'users/me/messages', {'maxResults': 50, 'fields': 'messages/id'})      # q is optional
        probe.gmail_get(self.deps, self.TOKEN, 'users/me/messages', {**base, 'q': 'x' * 1000})

    def test_list_pagetoken_is_validated_and_get_refuses_it(self):
        base = {'q': 'x', 'maxResults': 5, 'fields': 'messages/id,nextPageToken'}
        for bad in ('', 'a b', 'a&labelIds=SPAM', 'a%26b', 'a/b', 'a\nb', 'x' * 513, 5, None, ['a']):
            self.refused('users/me/messages', {**base, 'pageToken': bad})
        probe.gmail_get(self.deps, self.TOKEN, 'users/me/messages', {**base, 'pageToken': 'AbC_-123' + 'x' * 400})
        self.refused('users/me/messages/18f3a0c1d2e4b5a1', {**GET_PARAMS, 'pageToken': 'abc'})

    def test_get_refuses_other_formats_headers_fields_and_parameters(self):
        path = 'users/me/messages/18f3a0c1d2e4b5a1'
        for extra in ({'q': 'x'}, {'maxResults': 5}, {'alt': 'media'}, {'labelIds': 'INBOX'}):
            self.refused(path, {**GET_PARAMS, **extra})
        for bad in ({'format': 'full'}, {'format': 'raw'}, {'format': 'minimal'}, {'format': 'METADATA'}, {'metadataHeaders': ['From', 'To']},
                    {'metadataHeaders': ['Cc']}, {'metadataHeaders': []}, {'metadataHeaders': 'From'}, {'fields': 'snippet'}, {'fields': 'payload'},
                    {'fields': 'payload/headers,snippet'}, {'fields': 'payload/body'}, {'fields': 'raw'}):
            self.refused(path, {**GET_PARAMS, **bad})
        for missing in GET_PARAMS: self.refused(path, {k: v for k, v in GET_PARAMS.items() if k != missing})
        self.assertEqual(self.google.calls, [])

    def test_allowed_field_sets_never_include_content(self):
        for fields in probe.GMAIL_LIST_FIELDS | probe.GMAIL_GET_FIELDS:
            for banned in ('snippet', 'body', 'raw', 'parts', 'attachment', 'threadId', 'labelIds'): self.assertNotIn(banned, fields)
        self.assertEqual(sorted(probe.SEARCH_HEADERS), FIVE)


class SearchTests(MailCase):
    NOW_MS = 1796900000000

    def setUp(self):
        super().setUp(); self.write_token()
        jobs = 'jobs.example.invalid'
        self.google.messages = {
            '18f3a0c1d2e4b5a1': {'From': f'"Rina HR" <hr@{jobs}>', 'Subject': 'Undangan Interview', 'Date': 'Thu, 01 Jan 1970 00:00:00 +0000',
                                 'List-Unsubscribe': '<mailto:unsub-rahasia@example.invalid>',
                                 'Authentication-Results': f'mx.google.com; dkim=pass header.i=@{jobs}; spf=pass (google.com: domain of hr@{jobs} designates 203.0.113.9) smtp.mailfrom=hr@{jobs}; dmarc=pass (p=NONE) header.from={jobs}'},
            '18f3a0c1d2e4b5a2': {'From': f'noreply@{jobs}', 'Subject': 'Terima kasih telah melamar', 'Authentication-Results': 'mx.google.com; spf=softfail; dkim=none; dmarc=fail'},
            '18f3a0c1d2e4b5a3': {'From': 'Seseorang <orang@Other.Example.INVALID>', 'Subject': 'Penawaran', 'Authentication-Results': 'mx.google.com; \x00;;=== spf= =pass'},
        }
        self.google.internal = {k: str(self.NOW_MS + n * 3_600_000) for n, k in enumerate(self.google.messages)}

    def expected_time(self, n=0):
        return probe.datetime.fromtimestamp((self.NOW_MS + n * 3_600_000) / 1000, probe.JAKARTA).strftime('%Y-%m-%d %H:%M')

    def test_output_rows_and_summary(self):
        code, out = self.run_main('--search')
        self.assertEqual(code, 0)
        lines = out.strip().split('\n')
        self.assertEqual(lines[0], f'{self.expected_time(0)} | jobs.example.invalid (Rina HR) | Undangan Interview | unsub=ya | pass/pass/pass')
        self.assertEqual(lines[1], f'{self.expected_time(1)} | jobs.example.invalid | Terima kasih telah melamar | unsub=tidak | fail/none/fail')
        self.assertEqual(lines[2], f'{self.expected_time(2)} | other.example.invalid (Seseorang) | Penawaran | unsub=tidak | tidak ada/tidak ada/tidak ada')
        self.assertEqual(lines[3], '3 hasil (perkiraan total Gmail: 1234)')
        self.assertEqual(lines[4], 'domain teratas: jobs.example.invalid x2, other.example.invalid x1')
        self.assertRegex(lines[5], r'^\d+\.\d detik$')

    def test_time_comes_from_internal_date_not_the_date_header(self):
        out = self.run_main('--search')[1]
        self.assertNotIn('1970', out); self.assertIn(self.expected_time(0), out)
        self.assertEqual(self.expected_time(0)[-5:].count(':'), 1)
        del self.google.internal['18f3a0c1d2e4b5a1']; self.google.internal['18f3a0c1d2e4b5a2'] = 'bukan angka'
        lines = self.run_main('--search')[1].split('\n')
        self.assertTrue(lines[0].startswith('? |') and lines[1].startswith('? |'))

    def test_raw_header_values_are_never_printed(self):
        out = self.run_main('--search')[1]
        for raw in ('mx.google.com', 'header.i=', 'smtp.mailfrom', '203.0.113.9', 'mailto:', 'unsub-rahasia', 'hr@jobs', '\x00', 'softfail', 'p=NONE'):
            self.assertNotIn(raw, out, raw)

    def test_requests_use_exactly_the_allowed_parameters_and_headers(self):
        self.run_main('--search')
        calls = self.google.gmail(); self.assertEqual(len(calls), 4)
        first = urllib.parse.parse_qs(urllib.parse.urlparse(calls[0][1]).query)
        self.assertEqual(set(first), {'q', 'maxResults', 'fields'}); self.assertEqual(first['maxResults'], ['30'])
        for method, url, headers, form in calls[1:]:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            self.assertEqual(set(query), {'format', 'metadataHeaders', 'fields'})
            self.assertEqual(query['format'], ['metadata']); self.assertEqual(sorted(query['metadataHeaders']), FIVE)
            self.assertEqual(query['fields'], ['internalDate,payload/headers'])
        for method, url, headers, form in calls:
            self.assertEqual(method, 'GET'); self.assertIsNone(form)
            for banned in ('snippet', 'format=full', 'format=raw', 'attachments', 'labelIds', '/send', '/modify', '/trash'): self.assertNotIn(banned, url)

    def test_default_query_is_newer_than_plus_all_keywords(self):
        self.run_main('--search')
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.google.gmail()[0][1]).query)['q'][0]
        self.assertTrue(q.startswith('newer_than:90d (') and q.endswith(')'))
        for word in ('interview', 'wawancara', 'lamaran', 'melamar', 'application', 'applied', 'assessment', '"coding test"', 'rekrutmen', 'recruitment',
                     'kandidat', 'candidate', '"terima kasih telah melamar"', '"thank you for applying"', 'unfortunately', '"tidak melanjutkan"', 'offer', 'penawaran'):
            self.assertIn(word, q)
        self.assertEqual(q.count(' OR '), 17); self.assertNotIn('in:', q); self.assertNotIn('label', q)

    def test_days_max_and_custom_query_are_passed_through(self):
        self.run_main('--search', '--days', '180', '--max', '50', '--query', 'from:hr subject:(offer)')
        first = urllib.parse.parse_qs(urllib.parse.urlparse(self.google.gmail()[0][1]).query)
        self.assertEqual((first['q'], first['maxResults']), (['from:hr subject:(offer)'], ['50']))
        self.google.calls = []; self.run_main('--search', '--days', '365')
        self.assertTrue(urllib.parse.parse_qs(urllib.parse.urlparse(self.google.gmail()[0][1]).query)['q'][0].startswith('newer_than:365d '))

    def test_query_is_url_encoded_so_it_cannot_add_parameters(self):
        evil = 'a&format=full&maxResults=500&fields=snippet#frag =x\nlabelIds=INBOX'
        self.run_main('--search', '--query', evil)
        url = self.google.gmail()[0][1]
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(set(query), {'q', 'maxResults', 'fields'}); self.assertEqual(query['q'], [evil]); self.assertEqual(query['maxResults'], ['30'])
        self.assertNotIn('#', url); self.assertEqual(url.count('&'), 2)
        self.assertEqual(urllib.parse.urlparse(url).fragment, '')

    def test_limits_are_enforced(self):
        for argv in (['--days', '0'], ['--days', '366'], ['--days', 'x'], ['--days', '-1'], ['--max', '0'], ['--max', '51'], ['--max', 'x']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised: probe.main(['--search', *argv], self.deps)
            self.assertEqual(raised.exception.code, 2, argv)
        for argv in (['--list', '--days', '5'], ['--status', '--max', '5'], ['--revoke', '--query', 'x']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit): probe.main(argv, self.deps)
        for kwargs in ({'days': 0}, {'days': 366}, {'max_results': 0}, {'max_results': 51}, {'days': True}, {'days': '5'}):
            with self.assertRaises(MailError): probe.search(self.deps, **kwargs)
        with self.assertRaises(MailError): probe.search(self.deps, query='x' * 1001)
        self.assertEqual(self.google.calls, [])

    def test_auth_results_parser_is_tolerant_and_strict_about_meaning(self):
        parse = probe.auth_results
        cases = [
            (['mx.google.com; spf=pass x; dkim=pass; dmarc=pass'], 'pass/pass/pass'),
            (['mx.google.com; SPF=Fail; DKIM = softfail; dmarc=FAIL'], 'fail/fail/fail'),
            (['mx.google.com; spf=neutral; dkim=temperror; dmarc=permerror'], 'none/none/none'),
            (['mx.google.com; spf=none'], 'none/tidak ada/tidak ada'),
            (['mx.google.com; arc=pass'], 'tidak ada/tidak ada/tidak ada'),
            ([], 'tidak ada/tidak ada/tidak ada'), ([''], 'tidak ada/tidak ada/tidak ada'), ([None], 'tidak ada/tidak ada/tidak ada'), ([5], 'tidak ada/tidak ada/tidak ada'),
            (['\x00\xff;;=== spf=== dkim= =pass dmarc='], 'tidak ada/tidak ada/tidak ada'),
            (['spf=fail (spf=pass trick; dkim=pass); dkim=none'], 'fail/none/tidak ada'),
            (['x-spf=pass; header.dkim=pass; dkim-x=pass'], 'tidak ada/tidak ada/tidak ada'),
            (['spf=fail', 'spf=pass; dkim=pass'], 'fail/tidak ada/tidak ada'),
            (['(' * 1500 + 'spf=pass'], 'pass/tidak ada/tidak ada'),
        ]
        for values, expected in cases:
            self.assertEqual(parse(values), expected, values)
        self.assertEqual(parse(['a' * 10_000_000]), 'tidak ada/tidak ada/tidak ada')
        self.assertEqual(parse(['a' * 2000 + 'spf=pass']), 'tidak ada/tidak ada/tidak ada')       # only the first 2000 characters are read

    def test_odd_headers_missing_values_and_no_results_do_not_crash(self):
        self.google.messages = {'18f3a0c1d2e4b5a1': {'Subject': None, 'From': '<<<>>>', 'Authentication-Results': ['', None]},
                                '18f3a0c1d2e4b5a2': {'From': 'sans-at-sign', 'List-Unsubscribe': '   '},
                                '18f3a0c1d2e4b5a3': {'From': 'x@' + 'd' * 500 + '.invalid', 'Subject': 's' * 500}}
        code, out = self.run_main('--search')
        self.assertEqual(code, 0); self.assertIn('(tidak diketahui)', out); self.assertIn('unsub=tidak', out)
        self.assertTrue(all(len(line) < 400 for line in out.split('\n')))
        self.google.messages = {}
        code, out = self.run_main('--search'); self.assertEqual(code, 0); self.assertIn('0 hasil', out); self.assertIn('domain teratas: -', out)

    def test_subject_is_cut_and_control_characters_removed(self):
        self.google.messages = {'18f3a0c1d2e4b5a1': {'From': 'a@b.invalid', 'Subject': 'S' * 95 + '\x1b[31m' + 'T' * 50 + '\u202e'}}
        out = self.run_main('--search')[1]
        subject = out.split(' | ')[2]
        self.assertEqual(len(subject), 100); self.assertNotIn('\x1b', out); self.assertNotIn('\u202e', out)

    def test_writes_no_file_no_log_and_stdout_only(self):
        before = self.snapshot()
        self.run_main('--search')                                  # run_main asserts: no log records, empty stderr, no secrets in stdout
        self.assertEqual(self.snapshot(), before)

    def test_search_without_token_or_with_wider_scope_makes_no_request(self):
        self.write_token(scope=probe.SCOPE + ' https://www.googleapis.com/auth/gmail.modify')
        self.assertEqual(self.run_main('--search')[0], 1)
        (self.dir / 'token.json').unlink()
        self.assertEqual(self.run_main('--search')[0], 1); self.assertEqual(self.google.calls, [])

    def test_gmail_errors_show_only_a_code(self):
        self.google.gmail_error = 'http_429'
        code, out = self.run_main('--search'); self.assertEqual(code, 1); self.assertIn('http_429', out)


class ConnectionTests(unittest.TestCase):
    """Keep-alive: one HTTPS connection per host for a whole run; no real network (fake connection class)."""
    class Response:
        def __init__(self, status, body): self.status, self.body = status, body
        def read(self): return self.body

    def make(self, script):
        test = self
        class Conn:
            instances = []
            def __init__(self, host, timeout=None):
                self.host, self.timeout, self.requests, self.closed = host, timeout, [], False; Conn.instances.append(self)
            def request(self, method, target, body=None, headers=None):
                action = script.pop(0) if script else (200, b'{}')
                self.requests.append((method, target, body, headers))
                if isinstance(action, BaseException): raise action
                self.next = action
            def getresponse(self): return test.Response(*self.next)
            def close(self): self.closed = True
        return probe.Connection(factory=Conn), Conn

    def test_one_connection_per_host_is_reused(self):
        connection, Conn = self.make([(200, b'{"a": 1}')] * 4)
        for n in range(3): self.assertEqual(connection('GET', f'https://gmail.googleapis.com/gmail/v1/users/me/messages?q={n}'), {'a': 1})
        connection('POST', 'https://oauth2.googleapis.com/token', form={'x': 'y z'})
        self.assertEqual([c.host for c in Conn.instances], ['gmail.googleapis.com', 'oauth2.googleapis.com'])
        self.assertEqual(len(Conn.instances[0].requests), 3); self.assertEqual(Conn.instances[0].timeout, 20)
        self.assertEqual(Conn.instances[0].requests[1][1], '/gmail/v1/users/me/messages?q=1')
        method, target, body, headers = Conn.instances[1].requests[0]
        self.assertEqual((body, headers['Content-Type']), (b'x=y+z', 'application/x-www-form-urlencoded'))
        connection.close(); self.assertTrue(all(c.closed for c in Conn.instances)); self.assertEqual(connection.pool, {})

    def test_a_stale_get_is_retried_once_on_a_fresh_connection(self):
        connection, Conn = self.make([(200, b'{}'), probe.http.client.RemoteDisconnected('x'), (200, b'{"ok": true}')])
        connection('GET', 'https://gmail.googleapis.com/a')
        self.assertEqual(connection('GET', 'https://gmail.googleapis.com/b'), {'ok': True})
        self.assertEqual(len(Conn.instances), 2); self.assertTrue(Conn.instances[0].closed)

    def test_get_is_retried_only_once_and_post_never(self):
        connection, Conn = self.make([ConnectionResetError('x'), ConnectionResetError('x')])
        with self.assertRaises(MailError) as raised: connection('GET', 'https://gmail.googleapis.com/a')
        self.assertEqual((raised.exception.label, len(Conn.instances)), ('ConnectionResetError', 2))
        connection, Conn = self.make([probe.http.client.RemoteDisconnected('x')])
        with self.assertRaises(MailError): connection('POST', 'https://oauth2.googleapis.com/token', form={'a': 'b'})
        self.assertEqual(len(Conn.instances), 1)

    def test_errors_carry_no_body_url_or_token(self):
        for action, label in (((400, b'{"error": "invalid_grant", "error_description": "SECRET-DETAIL"}'), 'invalid_grant'),
                              ((500, b'{"error": "has spaces & SECRET"}'), 'http_500'), ((502, b'<html>SECRET'), 'http_502'), ((404, b''), 'http_404'),
                              (OSError('cannot reach https://x.invalid/?access_token=FAKE-ACCESS-1 SECRET'), 'OSError'),
                              ((200, b'<<not json SECRET'), 'respons_tidak_valid')):
            connection, Conn = self.make([action])
            with self.assertRaises(MailError) as raised: connection('GET', 'https://gmail.googleapis.com/a?access_token=FAKE-ACCESS-1')
            error = raised.exception
            self.assertEqual(error.label, label); self.assertTrue(error.__suppress_context__); self.assertIsNone(error.__cause__)
            self.assertNotIn('SECRET', str(error)); self.assertNotIn('FAKE-ACCESS', str(error))

    def test_only_https_is_allowed(self):
        connection, Conn = self.make([])
        for url in ('http://gmail.googleapis.com/a', 'ftp://x/a', '//gmail.googleapis.com/a', 'gmail.googleapis.com/a'):
            with self.assertRaises(MailError): connection('GET', url)
        self.assertEqual(Conn.instances, [])

    def test_a_whole_search_uses_one_connection_for_gmail_and_main_closes_it(self):
        google = FakeGoogle()
        google.messages = dict(list(MESSAGES.items())[:3])
        # a real Connection subclass whose wire traffic is answered by FakeGoogle: counts calls and hosts
        class Routed(probe.Connection):
            def __call__(inner, method, url, headers=None, form=None):
                inner.calls = getattr(inner, 'calls', 0) + 1
                inner.hosts = getattr(inner, 'hosts', set()) | {urllib.parse.urlsplit(url).netloc}
                return google(method, url, headers, form)
        routed = Routed(); closed = []
        routed.close = lambda: closed.append(True)
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name); (folder / 'token.json').write_text(json.dumps({'refresh_token': 'R', 'access_token': 'A', 'scope': probe.SCOPE, 'expires_at': NOW + 3000}))
        deps = probe.Deps(directory=folder, http=routed, now=lambda: NOW)
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(probe.main(['--search', '--max', '3'], deps), 0)
        self.assertEqual((routed.calls, routed.hosts, closed), (4, {'gmail.googleapis.com'}, [True]))

    def test_default_deps_use_the_keep_alive_connection(self):
        self.assertIsInstance(probe.Deps().http, probe.Connection)


class SafetyTests(MailCase):
    SOURCE = Path(probe.__file__).read_text(encoding='utf-8')

    def test_scope_is_exactly_gmail_readonly(self):
        self.assertEqual(probe.SCOPE, 'https://www.googleapis.com/auth/gmail.readonly')
        self.assertEqual(re.findall(r'https://www\.googleapis\.com/auth/[\w.]+', self.SOURCE), ['https://www.googleapis.com/auth/gmail.readonly'])
        for banned in ('mail.google.com', 'gmail.modify', 'gmail.send', 'gmail.compose', 'gmail.insert', 'gmail.settings', 'gmail.labels'):
            self.assertNotIn(banned, self.SOURCE)

    def test_source_names_no_gmail_write_method(self):
        pattern = r"""['"/.](send|modify|trash|untrash|delete|insert|import|batchModify|batchDelete|drafts|labels|settings|watch|stop|attachments)\b"""
        self.assertEqual(re.findall(pattern, self.SOURCE), [])
        self.assertNotRegex(self.SOURCE, r'(?m)^s*(import|from)s+logging')

    def test_gmail_get_refuses_every_path_but_messages_list_and_get(self):
        token = {'access_token': 'FAKE-ACCESS-1'}
        for path in ('users/me/messages/18f3a0c1d2e4b5a1/trash', 'users/me/messages/send', 'users/me/messages/batchDelete', 'users/me/messages/batchModify',
                     'users/me/drafts', 'users/me/drafts/send', 'users/me/messages/import', 'users/me/labels', 'users/me/settings/forwarding',
                     'users/me/messages/18f3a0c1d2e4b5a1/attachments/abc', 'users/me/threads', 'users/other/messages', '../users/me/messages', ''):
            for params in (LIST_PARAMS, GET_PARAMS, {}):
                with self.assertRaises(MailError, msg=path): probe.gmail_get(self.deps, token, path, params)
        self.assertEqual(self.google.calls, [])
        probe.gmail_get(self.deps, token, 'users/me/messages', LIST_PARAMS); probe.gmail_get(self.deps, token, 'users/me/messages/18f3a0c1d2e4b5a1', GET_PARAMS)
        self.assertEqual([c[0] for c in self.google.calls], ['GET', 'GET'])

    def test_every_command_only_issues_get_to_gmail_and_post_to_google_auth(self):
        self.run_main('--authorize'); self.run_main('--status'); self.run_main('--list'); self.run_main('--revoke')
        for method, url, headers, form in self.google.calls:
            if url.startswith(probe.GMAIL_API): self.assertEqual(method, 'GET')
            else: self.assertEqual((method, url in (probe.TOKEN_URI, probe.REVOKE_URI)), ('POST', True))
        self.assertTrue(self.google.gmail())

    def test_only_standard_library_and_project_modules_are_imported(self):
        allowed = {'argparse', 'base64', 'hashlib', 'json', 'os', 'pathlib', 'datetime', 're', 'secrets', 'time', 'urllib', 'http', 'collections', 'email',
                   'webbrowser', 'application_manager', 'careerpilot_reminder'}
        imported = set(re.findall(r'(?m)^(?:import|from)\s+(\w+)', self.SOURCE))
        self.assertLessEqual(imported, allowed)

    def test_default_folder_is_outside_project_and_hermes(self):
        with patch.dict(os.environ, {'LOCALAPPDATA': str(Path(self.tmp.name) / 'Local')}):
            folder = probe.mail_dir()
        self.assertEqual(folder, Path(self.tmp.name) / 'Local' / 'careerpilot-mail')
        self.assertNotIn(Path(probe.__file__).resolve().parent, folder.parents); self.assertNotIn('hermes', folder.parts)

    def test_acl_is_locked_before_every_token_write(self):
        order = []
        self.deps.restrict = lambda folder: order.append(('lock', (Path(folder) / 'token.json.tmp').exists()))
        real_replace = os.replace
        with patch.object(probe.os, 'replace', side_effect=lambda a, b: (order.append(('write', None)), real_replace(a, b))[1]):
            self.run_main('--authorize')
        self.assertEqual(order, [('lock', False), ('write', None)])


if __name__ == '__main__':
    unittest.main()
