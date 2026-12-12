"""Offline tests for stage D1 (careerpilot_mail_proposals): fake tracker, fake Telegram, temp folder. Fictional "Contoh ..." data only."""
import ast
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import careerpilot_mail_probe as probe
import careerpilot_mail_proposals as proposals
import careerpilot_reminder as reminder
import careerpilot_tool_worker as worker
import fake_sheets
from application_manager import ApplicationManager, JAKARTA

FAKE_TEST_ID = 'FAKE-test-sheet-id-for-proposal-tests-0001'
FAKE_PRODUCTION_ID = 'FAKE-prod-sheet-id-for-proposal-tests-0002'
FAKE_TOKEN = '123456789:FAKE_proposal_token_for_unit_tests_0000'
FAKE_CHAT = '555000111'
NOW = datetime(2026, 12, 9, 7, 0, tzinfo=JAKARTA)
MS_DEC8 = int(datetime(2026, 12, 8, 10, 0, tzinfo=JAKARTA).timestamp() * 1000)
CODE_IN_MESSAGE = re.compile(r'setuju (\d+) ([A-Z0-9]{4})')


def sha(value): return hashlib.sha256(value.encode('utf-8')).hexdigest()
def mid(n): return f'{n:032x}'


def rec(company='Contoh Alpha', position='Engineer', status='Applied', applied_date='2026-12-01', **fields):
    return {'company': company, 'position': position, 'status': status, 'applied_date': applied_date, **fields}


def ex(n, company='Contoh Alpha', role='Engineer', status='Rejected', applied='2026-12-01', evidence='kami tidak melanjutkan proses lamaran Anda', flags=(), version=2):
    return {'message_id': mid(n), 'extractor_id': 'EX_TEST', 'extractor_version': version, 'status_hint': status, 'company': company, 'role': role,
            'applied_on': applied, 'evidence': evidence, 'evidence_source': 'body', 'source': 'plain', 'flags': list(flags), 'created_at': '2026-12-08T10:00:00+07:00'}


class FakeTelegram:
    def __init__(self): self.sent, self.fail, self.created = [], False, []
    def factory(self, token, chat_id=None):
        service = self
        class Client:
            def send(self, text):
                if service.fail: raise reminder.TelegramError('http', 500)
                service.sent.append(text)
        service.created.append((token, chat_id))
        return Client()


class Case(unittest.TestCase):
    ENV = {'CAREERPILOT_TOOL_ENV': 'TEST', 'CAREERPILOT_TEST_SPREADSHEET_ID': FAKE_TEST_ID, 'CAREERPILOT_SPREADSHEET_ID': FAKE_PRODUCTION_ID}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mail = self.root / 'mail'
        self.secrets = self.root / 'secrets' / 'telegram.env'
        self.secrets.parent.mkdir()
        self.secrets.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n{reminder.CHAT_VARIABLE}={FAKE_CHAT}\n')
        self.telegram, self.records, self.sheet, self.built, self.clock = FakeTelegram(), [rec()], None, 0, NOW
        self.restrict = Mock()
        self.codes = None
        self.log_file = self.root / 'proposals.log'
        for p in (patch.object(proposals, 'LOG_FILE', self.log_file), patch.object(worker, 'TEST_ID_SHA256', sha(FAKE_TEST_ID)),
                  patch.object(worker, 'PRODUCTION_ID_SHA256', sha(FAKE_PRODUCTION_ID)), patch.object(worker, 'ENV_FILE', Path('nonexistent.env'))):
            p.start(); self.addCleanup(p.stop)
        self.use_env(fresh=True, **self.ENV)

    def use_env(self, fresh=False, **values):
        env = {k: v for k, v in os.environ.items() if not (fresh and k.startswith('CAREERPILOT_'))}
        env.update(values)
        patcher = patch.dict('os.environ', env, clear=True); patcher.start(); self.addCleanup(patcher.stop)

    def manager(self, target):
        self.built += 1
        self.sheet = fake_sheets.FakeSheets(fake_sheets.grid(self.records))
        return ApplicationManager(self.sheet, 'fake')

    def next_code(self):
        return next(self.codes) if self.codes else proposals.new_code()

    def deps(self, **over):
        args = dict(directory=self.mail, manager_factory=self.manager, telegram_factory=self.telegram.factory, secrets_file=lambda: self.secrets,
                    restrict=self.restrict, now=lambda: self.clock, code_factory=self.next_code)
        args.update(over)
        return proposals.Deps(**args)

    def go(self, *argv, **over):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = proposals.main(list(argv), self.deps(**over))
        self.last_output = out.getvalue()
        return code, out.getvalue()

    def write(self, name, rows):
        self.mail.mkdir(parents=True, exist_ok=True)
        (self.mail / name).write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')

    def extractions(self, *rows, triage=True):
        self.write('extractions.jsonl', rows)
        if triage:
            self.write('triage.jsonl', [{'message_id': r['message_id'], 'internal_date_ms': MS_DEC8, 'label': 'PROGRESS', 'rule_id': 'X'} for r in rows])

    def load(self, name='proposals.jsonl'):
        path = self.mail / name
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.is_file() else []

    def send(self): return self.go('--run', '--send')

    def disk_text(self):
        text = ''.join(p.read_text(encoding='utf-8', errors='replace') for p in self.mail.rglob('*') if p.is_file()) if self.mail.exists() else ''
        return text + (self.log_file.read_text(encoding='utf-8') if self.log_file.is_file() else '')

    def codes_sent(self):
        return [m.group(2) for t in self.telegram.sent for m in [CODE_IN_MESSAGE.search(t)] if m]


# ---------------------------------------------------------------- matching table (pure functions)

# (extraction company, role, applied_on, tracker company, position, applied_date, should the row match)
MATCH_CASES = [
    ('Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('CONTOH ALPHA', 'engineer', None, 'contoh alpha', 'ENGINEER', None, True),
    ('PT Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh Alpha', 'Engineer', None, 'PT Contoh Alpha Tbk', 'Engineer', None, True),
    ('Contoh Alpha, Inc.', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh Alpha Ltd', 'Engineer', None, 'Contoh Alpha LLC', 'Engineer', None, True),
    ('Contoh Alpha Co., Ltd.', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh Alpha Corp', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('CV Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('P.T. Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh-Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh   Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Ｃｏｎｔｏｈ Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),       # fullwidth letters, NFKC
    ('Contoh Alpha', 'Engineer', None, 'Contoh Beta', 'Engineer', None, False),
    ('Contoh Alpha', 'Engineer', None, 'Contoh Alphabet', 'Engineer', None, False),
    # bracketed alias: either name is accepted
    ('Contoh Rintis Utama Indonesia (CRU Indonesia)', 'Engineer', None, 'CRU Indonesia', 'Engineer', None, True),
    ('CRU Indonesia', 'Engineer', None, 'PT Contoh Rintis Utama Indonesia (CRU Indonesia)', 'Engineer', None, True),
    ('Contoh Rintis Utama Indonesia', 'Engineer', None, 'PT Contoh Rintis Utama Indonesia (CRU Indonesia)', 'Engineer', None, True),
    ('PT Contoh Rintis Utama Indonesia (CRU Indonesia)', 'Engineer', None, 'Contoh Rintis Utama Indonesia', 'Engineer', None, True),
    ('Contoh Rintis (CRU)', 'Engineer', None, 'CRU', 'Engineer', None, True),
    ('Contoh Rintis (CRU)', 'Engineer', None, 'Lain Sekali (XYZ)', 'Engineer', None, False),
    # token containment (2+ meaningful tokens in the shorter name)
    ('Contoh Rintis', 'Engineer', None, 'Contoh Rintis Utama Indonesia', 'Engineer', None, True),
    ('Contoh Rintis Utama Indonesia', 'Engineer', None, 'Contoh Rintis', 'Engineer', None, True),
    ('Contoh', 'Engineer', None, 'Contoh Rintis Utama', 'Engineer', None, False),                          # one token only: exact match required
    ('Contoh A', 'Engineer', None, 'Contoh Beta', 'Engineer', None, False),                                  # one-letter token is not meaningful
    ('Contoh Rintis Baru', 'Engineer', None, 'Contoh Rintis Utama', 'Engineer', None, False),
    ('', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, False),
    (None, 'Engineer', None, 'Contoh Alpha', 'Engineer', None, False),
    ('PT', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, False),                                       # nothing left after dropping legal forms
    # position
    ('Contoh Alpha', 'Software Engineer (Intern)', None, 'Contoh Alpha', 'Software Engineer', None, True),
    ('Contoh Alpha', 'Software Engineer', None, 'Contoh Alpha', 'Software Engineer (Intern)', None, True),
    ('Contoh Alpha', 'Software Engineer (Intern)', None, 'Contoh Alpha', 'Software Engineer Intern', None, True),
    ('Contoh Alpha', 'Data Analyst Intern', None, 'Contoh Alpha', 'Data Analyst', None, True),
    ('Contoh Alpha', 'Data Analyst', None, 'Contoh Alpha', 'Data Analyst Intern', None, True),
    ('Contoh Alpha', 'Data Analyst', None, 'Contoh Alpha', 'Backend Engineer', None, False),
    ('Contoh Alpha', 'Intern', None, 'Contoh Alpha', 'Internal Auditor', None, False),                       # contained only on token boundaries
    ('Contoh Alpha', 'Ｄａｔａ Analyst', None, 'Contoh Alpha', 'Data Analyst', None, True),
    ('Contoh Alpha', None, None, 'Contoh Alpha', 'Backend Engineer', None, True),                           # no role in the email: company and date decide
    ('Contoh Alpha', 'Engineer', None, 'Contoh Alpha', '', None, True),
    ('Contoh Alpha', 'Data  Analyst', None, 'Contoh Alpha', 'data-analyst', None, True),
    # applied date tolerance
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', '2026-12-01', True),
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', '2026-12-02', True),
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', '2026-12-03', True),                # exactly 2 days
    ('Contoh Alpha', 'Engineer', '2026-12-03', 'Contoh Alpha', 'Engineer', '2026-12-01', True),
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', '2026-12-04', False),               # 3 days
    ('Contoh Alpha', 'Engineer', '2026-12-04', 'Contoh Alpha', 'Engineer', '2026-12-01', False),
    ('Contoh Alpha', 'Engineer', '2026-12-31', 'Contoh Alpha', 'Engineer', '2027-01-02', True),
    ('Contoh Alpha', 'Engineer', '2026-12-31', 'Contoh Alpha', 'Engineer', '2027-01-03', False),
    ('Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', '2026-12-01', True),                      # empty on one side: ignored
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh Alpha', 'Engineer', None, 'Contoh Alpha', 'Engineer', None, True),
    ('Contoh Alpha', 'Engineer', 'bukan tanggal', 'Contoh Alpha', 'Engineer', '2026-12-01', True),
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', '2026-12-02T10:00:00+07:00', True),
    ('Contoh Alpha', 'Engineer', '2026-12-01', 'Contoh Alpha', 'Engineer', '2026-12-09T10:00:00+07:00', False),
]

# (current tracker status, new status, verdict, warning)
JUDGE_CASES = [
    ('Applied', 'Rejected', 'OK', None), ('Applied', 'Offer', 'OK', None), ('Interview', 'Rejected', 'OK', None), ('Technical Test', 'Rejected', 'OK', None),
    ('Assessment', 'Offer', 'OK', None), ('Screening', 'Rejected', 'OK', None), ('Final Interview', 'Offer', 'OK', None), ('On Hold', 'Rejected', 'OK', None),
    ('  applied ', 'Rejected', 'OK', None), ('INTERVIEW', 'Offer', 'OK', None),
    ('Draft', 'Rejected', 'OK', 'DRAFT'), ('Draft', 'Offer', 'OK', 'DRAFT'), ('draft', 'Rejected', 'OK', 'DRAFT'),
    ('Offer', 'Rejected', 'OK', 'OFFER_KE_REJECTED'),
    ('Rejected', 'Rejected', 'NOOP', None), ('Offer', 'Offer', 'NOOP', None), (' rejected', 'Rejected', 'NOOP', None),
    ('Rejected', 'Offer', 'BLOCKED', None), ('Accepted', 'Rejected', 'BLOCKED', None), ('Withdrawn', 'Offer', 'BLOCKED', None), ('Closed', 'Rejected', 'BLOCKED', None),
    ('', 'Rejected', 'BLOCKED', None), (None, 'Offer', 'BLOCKED', None), ('Lain-lain', 'Rejected', 'BLOCKED', None),
]


class MatchingTable(unittest.TestCase):
    def test_match_table(self):
        self.assertGreaterEqual(len(MATCH_CASES) + len(JUDGE_CASES), 60)
        for company, role, applied, t_company, t_position, t_applied, expected in MATCH_CASES:
            row = {'row': 5, 'company': t_company, 'position': t_position, 'status': 'Applied', 'applied_date': t_applied}
            got = proposals.find_rows({'company': company, 'role': role, 'applied_on': applied}, [row])
            self.assertEqual(bool(got), expected, (company, role, applied, t_company, t_position, t_applied))

    def test_judge_table(self):
        for current, new, verdict, warning in JUDGE_CASES:
            self.assertEqual(proposals.judge(current, new), (verdict, warning), (current, new))

    def test_company_names_and_forms(self):
        self.assertEqual(proposals.company_names('PT Rintis Utama Indonesia (CRU Indonesia)'), [('rintis', 'utama', 'indonesia'), ('cru', 'indonesia')])
        self.assertEqual(proposals.company_names('Contoh (Contoh Corp) Tbk'), [('contoh',), ('contoh',)])
        self.assertEqual(proposals.position_forms('Software Engineer (Intern)'), {'software engineer', 'software engineer intern'})

    def test_fingerprint_depends_on_every_column(self):
        base = {'row': 5, 'company': 'Contoh Alpha', 'position': 'Engineer', 'status': 'Applied', 'applied_date': '2026-12-01'}
        want = hashlib.sha256('5\x1fContoh Alpha\x1fEngineer\x1fApplied\x1f2026-12-01'.encode()).hexdigest()
        self.assertEqual(proposals.row_fingerprint(base), want)
        for key, value in (('row', 6), ('company', 'Contoh Beta'), ('position', 'Lead'), ('status', 'Interview'), ('applied_date', '2026-12-02')):
            self.assertNotEqual(proposals.row_fingerprint({**base, key: value}), want, key)

    def test_sanitize(self):
        self.assertEqual(proposals.sanitize('a\nb\t c\x00d​e\u0085f', 50), 'a b cde f')
        self.assertEqual(len(proposals.sanitize('x' * 500, 200)), 200)
        self.assertEqual(proposals.sanitize(None, 10), '')

    def test_code_alphabet_has_no_ambiguous_characters(self):
        self.assertFalse(set('0O1IL') & set(proposals.CODE_ALPHABET))
        for _ in range(200):
            self.assertRegex(proposals.new_code(), r'^[A-HJKMNP-Z2-9]{4}$')


# ---------------------------------------------------------------- flow

class FlowTests(Case):
    def test_dry_run_writes_nothing_sends_nothing_and_masks_the_code(self):
        self.extractions(ex(1))
        code, out = self.go('--run')
        self.assertEqual(code, 0)
        self.assertIn('setuju 1 XXXX', out)
        self.assertIn('Applied -> Rejected', out)
        self.assertIn('[TEST]', out)
        self.assertFalse(self.mail.joinpath('proposals.jsonl').exists() or self.mail.joinpath('proposals.lock').exists() or self.mail.joinpath('proposal_notes.jsonl').exists())
        self.assertEqual(self.telegram.sent, []); self.assertEqual(self.telegram.created, [])
        self.restrict.assert_not_called()
        self.assertFalse(self.log_file.exists())

    def test_dry_run_does_not_even_create_the_folder(self):
        code, _ = self.go('--run')
        self.assertEqual(code, 0); self.assertFalse(self.mail.exists())

    def test_send_stores_proposal_and_one_message(self):
        self.extractions(ex(1))
        code, out = self.send()
        self.assertEqual(code, 0)
        [p] = self.load()
        self.assertEqual((p['proposal_id'], p['state'], p['message_id'], p['new_status'], p['mode']), (1, 'sent', mid(1), 'Rejected', 'TEST'))
        self.assertEqual(p['tracker'], {'row': 5, 'company': 'Contoh Alpha', 'position': 'Engineer', 'status': 'Applied', 'applied_date': '2026-12-01'})
        self.assertEqual(p['row_fingerprint'], hashlib.sha256('5\x1fContoh Alpha\x1fEngineer\x1fApplied\x1f2026-12-01'.encode()).hexdigest())
        self.assertEqual((p['email_date'], p['failed_attempts'], p['flags'], p['warnings']), ('2026-12-08', 0, [], []))
        self.assertEqual((p['created_at'], p['expires_at']), ('2026-12-09T07:00:00+07:00', '2026-12-16T07:00:00+07:00'))
        self.assertTrue(p['sent_at'])
        [text] = self.telegram.sent
        self.assertTrue(text.startswith('[TEST] Usulan perubahan status #1'))
        self.assertIn('Perusahaan: Contoh Alpha', text); self.assertIn('Tanggal email: 2026-12-08', text); self.assertIn('tolak 1', text)
        self.assertIn('kami tidak melanjutkan proses lamaran Anda', text)
        self.assertTrue(p['code_salt'] and p['code_hash'])
        self.assertEqual(p['code_hash'], sha(p['code_salt'] + self.codes_sent()[0]))

    def test_the_real_code_is_never_on_disk_in_the_log_or_on_stdout(self):
        self.codes = iter(['K7M2', 'Q9X4', 'W3R8'])
        self.extractions(ex(1), ex(2, 'Contoh Beta'), ex(3, 'Contoh Gamma'))
        self.records = [rec(), rec('Contoh Beta'), rec('Contoh Gamma')]
        code, out = self.send()
        self.assertEqual(self.codes_sent(), ['K7M2', 'Q9X4', 'W3R8'])
        everything = self.disk_text() + out + self.go('--list')[1] + self.go('--show', '2')[1]
        for secret in ('K7M2', 'Q9X4', 'W3R8'):
            self.assertNotIn(secret, everything)
        self.assertTrue(self.log_file.is_file())

    def test_log_has_counts_only(self):
        self.extractions(ex(1, evidence='kutipan rahasia contoh'), ex(2, 'Contoh Tak Dikenal', status='Unknown', evidence=None))
        self.send()
        log = self.log_file.read_text(encoding='utf-8')
        for forbidden in ('Contoh', 'kutipan', mid(1), mid(2), 'Engineer'):
            self.assertNotIn(forbidden, log)
        self.assertIn('dikirim=1', log)

    def test_one_message_per_proposal_never_merged(self):
        self.records = [rec(f'Contoh P{n}') for n in range(3)]
        self.extractions(*[ex(n, f'Contoh P{n}') for n in range(3)])
        self.send()
        self.assertEqual(len(self.telegram.sent), 3)
        for text in self.telegram.sent:
            self.assertEqual(len(re.findall(r'setuju', text)), 1)
        self.assertEqual(len({t.splitlines()[0] for t in self.telegram.sent}), 3)

    def test_second_run_does_not_duplicate(self):
        self.extractions(ex(1))
        self.send(); before = self.load()
        self.assertEqual(self.send()[0], 0)
        self.assertEqual(self.load(), before); self.assertEqual(len(self.telegram.sent), 1)

    def test_failed_send_keeps_state_new_and_the_retry_uses_a_new_code(self):
        self.codes = iter(['AAAA', 'BBBB'])
        self.extractions(ex(1))
        self.telegram.fail = True
        self.assertEqual(self.send()[0], 3)
        [p] = self.load()
        self.assertEqual(p['state'], 'new'); self.assertEqual(p['code_hash'], sha(p['code_salt'] + 'AAAA')); self.assertIsNone(p['sent_at'])
        self.assertEqual(self.telegram.sent, [])
        self.telegram.fail = False
        self.assertEqual(self.send()[0], 0)
        [q] = self.load()
        self.assertEqual((q['proposal_id'], q['state']), (1, 'sent'))
        self.assertEqual(q['code_hash'], sha(q['code_salt'] + 'BBBB')); self.assertNotEqual(q['code_salt'], p['code_salt'])
        self.assertEqual(self.codes_sent(), ['BBBB'])
        self.assertNotIn('AAAA', self.disk_text())

    def test_hash_is_stored_before_the_message_leaves(self):
        self.extractions(ex(1))
        seen = []
        original = self.telegram.factory
        def factory(token, chat):
            client = original(token, chat)
            class Wrapped:
                def send(inner, text):
                    seen.append([p['state'] for p in self.load()])
                    client.send(text)
            return Wrapped()
        self.go('--run', '--send', telegram_factory=factory)
        self.assertEqual(seen, [['new']])

    def test_five_messages_per_run_the_rest_next_time(self):
        self.records = [rec(f'Contoh P{n}') for n in range(7)]
        self.extractions(*[ex(n, f'Contoh P{n}') for n in range(7)])
        self.send()
        self.assertEqual(len(self.telegram.sent), 5); self.assertEqual(len(self.load()), 5)
        self.assertIn('ditunda=2', self.last_output)
        self.send()
        self.assertEqual(len(self.telegram.sent), 7); self.assertEqual(len(self.load()), 7)
        self.send()
        self.assertEqual(len(self.telegram.sent), 7)

    def test_dry_run_shows_at_most_five(self):
        self.records = [rec(f'Contoh P{n}') for n in range(7)]
        self.extractions(*[ex(n, f'Contoh P{n}') for n in range(7)])
        _, out = self.go('--run')
        self.assertEqual(out.count('Usulan perubahan status'), 5); self.assertIn('ditunda=2', out)

    def test_warning_for_draft_and_offer_to_rejected(self):
        self.records = [rec('Contoh Draft', status='Draft'), rec('Contoh Tawaran', status='Offer')]
        self.extractions(ex(1, 'Contoh Draft'), ex(2, 'Contoh Tawaran'))
        self.send()
        draft, offer = self.telegram.sent
        self.assertIn('PERINGATAN: status saat ini Draft', draft); self.assertIn('PERINGATAN: status saat ini Offer', offer)
        self.assertEqual([p['warnings'] for p in self.load()], [['DRAFT'], ['OFFER_KE_REJECTED']])

    def test_noop_blocked_and_blocked_goes_to_notes(self):
        self.records = [rec('Contoh Sama', status='Rejected'), rec('Contoh Terbalik', status='Rejected')]
        self.extractions(ex(1, 'Contoh Sama'), ex(2, 'Contoh Terbalik', status='Offer', evidence='pleased to offer'))
        self.send()
        self.assertEqual(self.load(), [])
        self.assertIn('noop=1', self.last_output); self.assertIn('diblokir=1', self.last_output)
        [note] = self.telegram.sent
        self.assertIn('Contoh Terbalik', note); self.assertNotIn('Contoh Sama', note)

    def test_unmatched_ambiguous_and_unknown_become_one_summary_without_quotes(self):
        self.records = [rec('Contoh Kembar', position='Engineer'), rec('Contoh Kembar', position='Engineer')]
        self.extractions(ex(1, 'Contoh Tidak Ada', evidence='RAHASIA-KUTIPAN-1'), ex(2, 'Contoh Kembar', evidence='RAHASIA-KUTIPAN-2'),
                         ex(3, 'Contoh Samar', status='Unknown', evidence='RAHASIA-KUTIPAN-3'), ex(4, 'Contoh Konflik', flags=['conflict'], evidence='RAHASIA-KUTIPAN-4'))
        self.send()
        self.assertEqual(self.load(), [])
        [note] = self.telegram.sent
        self.assertIn('4 email perlu dicek sendiri', note)
        self.assertIn('Contoh Kembar | Engineer | lebih dari satu baris cocok (baris 5, 6)', note)
        for name in ('Contoh Tidak Ada', 'Contoh Samar', 'Contoh Konflik'):
            self.assertIn(name, note)
        self.assertNotIn('RAHASIA', note); self.assertNotRegex(note, r'setuju \d')
        self.assertEqual(len(self.load('proposal_notes.jsonl')), 4)

    def test_manual_notes_are_not_repeated(self):
        self.extractions(ex(1, 'Contoh Tidak Ada'))
        self.send(); self.send()
        self.assertEqual(len(self.telegram.sent), 1)
        self.extractions(ex(1, 'Contoh Tidak Ada'), ex(2, 'Contoh Lain Lagi'))
        self.send()
        self.assertEqual(len(self.telegram.sent), 2); self.assertNotIn('Contoh Tidak Ada', self.telegram.sent[1]); self.assertIn('Contoh Lain Lagi', self.telegram.sent[1])

    def test_failed_notes_message_is_retried(self):
        self.extractions(ex(1, 'Contoh Tidak Ada'))
        self.telegram.fail = True
        self.assertEqual(self.send()[0], 3); self.assertEqual(self.load('proposal_notes.jsonl'), [])
        self.telegram.fail = False
        self.send(); self.assertEqual(len(self.telegram.sent), 1)

    def test_a_noted_message_that_later_matches_becomes_a_proposal(self):
        self.records = []
        self.extractions(ex(1))
        self.send(); self.assertEqual(self.load(), [])
        self.records = [rec()]
        self.send()
        self.assertEqual([p['message_id'] for p in self.load()], [mid(1)])

    def test_flags_without_evidence_and_old_versions(self):
        self.extractions(ex(1, flags=['mismatch']), ex(2, 'Contoh Beta', evidence=''), ex(3, 'Contoh Gamma', version=1), ex(3, 'Contoh Gamma', status='Unknown', version=2))
        self.records = [rec(), rec('Contoh Beta'), rec('Contoh Gamma')]
        self.send()
        self.assertEqual(self.load(), [])
        self.assertIn('3 email perlu dicek sendiri', self.telegram.sent[0])

    def test_applied_conflict_flag_does_not_block(self):
        self.extractions(ex(1, flags=['applied_conflict'], applied=None))
        self.send()
        self.assertEqual(self.load()[0]['flags'], ['applied_conflict'])

    def test_one_proposal_per_row_and_status(self):
        self.extractions(ex(1), ex(2))
        self.send()
        self.assertEqual(len(self.load()), 1); self.assertIn('duplikat=1', self.last_output)
        self.extractions(ex(1), ex(2), ex(3))
        self.send()
        self.assertEqual(len(self.load()), 1); self.assertEqual(len(self.telegram.sent), 1)

    def test_same_row_other_status_is_a_separate_proposal(self):
        self.extractions(ex(1), ex(2, status='Offer', evidence='pleased to offer'))
        self.send()
        self.assertEqual(sorted(p['new_status'] for p in self.load()), ['Offer', 'Rejected'])

    def test_ambiguous_names_the_rows(self):
        self.records = [rec(position='Engineer A'), rec(position='Engineer A')]
        self.extractions(ex(1, role='Engineer A'))
        self.send()
        self.assertIn('baris 5, 6', self.telegram.sent[0]); self.assertEqual(self.load(), [])

    def test_matched_row_must_be_unique_among_candidates(self):
        self.records = [rec(position='Backend Engineer'), rec(position='Data Analyst')]
        self.extractions(ex(1, role='Data Analyst'))
        self.send()
        [p] = self.load(); self.assertEqual(p['tracker']['row'], 6)

    def test_expiry_on_send_and_a_new_proposal_for_the_same_row_afterwards(self):
        self.extractions(ex(1)); self.send()
        self.clock = NOW + timedelta(days=7, minutes=1)
        self.extractions(ex(1), ex(2)); self.send()
        states = {p['message_id']: p['state'] for p in self.load()}
        self.assertEqual(states, {mid(1): 'expired', mid(2): 'sent'})

    def test_not_expired_before_seven_days(self):
        self.extractions(ex(1)); self.send()
        self.clock = NOW + timedelta(days=6, hours=23); self.send()
        self.assertEqual(self.load()[0]['state'], 'sent')

    def test_stale_new_proposals_are_cancelled(self):
        self.extractions(ex(1)); self.telegram.fail = True; self.send()
        self.telegram.fail = False; self.records = [rec(status='Rejected')]
        self.send()
        self.assertEqual(self.load()[0]['state'], 'cancelled'); self.assertEqual(self.telegram.sent, [])

    def test_evidence_is_sanitized_in_store_and_message(self):
        self.extractions(ex(1, evidence='baris satu\nbaris dua\x00​\ttab ' + 'x' * 400))
        self.send()
        [p] = self.load()
        self.assertLessEqual(len(p['evidence']), 200); self.assertNotRegex(p['evidence'], r'[\x00-\x1f​]')
        quote = [l for l in self.telegram.sent[0].splitlines() if l.startswith('Kutipan')]
        self.assertEqual(len(quote), 1); self.assertTrue(quote[0].rstrip().endswith('"'))

    def test_email_date_falls_back_to_the_extraction_date(self):
        self.extractions(ex(1), triage=False)
        self.send()
        self.assertEqual(self.load()[0]['email_date'], '2026-12-08')

    def test_production_mode_has_no_test_prefix_and_accepts_any_company(self):
        self.use_env(CAREERPILOT_TOOL_ENV='PRODUCTION')
        self.records = [rec('PT Nyata Sekali')]
        self.extractions(ex(1, 'Nyata Sekali'))
        self.send()
        self.assertFalse(self.telegram.sent[0].startswith('[TEST]')); self.assertEqual(self.load()[0]['mode'], 'PRODUCTION')

    def test_test_mode_refuses_non_contoh_companies(self):
        self.records = [rec('PT Nyata Sekali'), rec()]
        self.extractions(ex(1, 'Nyata Sekali'), ex(2, 'Nyata Sekali', status='Unknown'))
        self.send()
        self.assertEqual(self.load(), []); self.assertEqual(self.telegram.sent, [])
        self.assertIn('bukan_contoh=2', self.last_output)

    def test_test_mode_cannot_match_a_non_contoh_tracker_row(self):
        self.records = [rec('Nyata Sekali')]
        self.extractions(ex(1, 'Contoh Nyata Sekali'))
        self.send()
        self.assertEqual(self.load(), [])


class SafetyTests(Case):
    def test_nothing_is_ever_written_to_the_sheet(self):
        self.records = [rec(), rec('Contoh Beta', status='Draft')]
        self.extractions(ex(1), ex(2, 'Contoh Beta'), ex(3, 'Contoh Tidak Ada'))
        self.go('--run'); self.send(); self.go('--list'); self.go('--cancel', '1'); self.go('--show', '2')
        self.assertEqual(self.sheet.writes, [])

    def test_manager_is_only_used_for_listing(self):
        class ReadOnly:
            def list_applications(inner, *a, **k): return [dict(rec(), row=5)]
            def __getattr__(inner, name): raise AssertionError(f'unexpected manager call: {name}')
        self.extractions(ex(1))
        self.assertEqual(self.go('--run', '--send', manager_factory=lambda target: ReadOnly())[0], 0)
        self.assertEqual(self.go('--run', manager_factory=lambda target: ReadOnly())[0], 0)

    def test_modules_imported_exclude_gmail_and_models(self):
        tree = ast.parse(Path(proposals.__file__).read_text(encoding='utf-8'))
        imported = {a.name.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {n.module.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(imported, {'argparse', 'getpass', 'hashlib', 'hmac', 'json', 'os', 're', 'secrets', 'sys', 'unicodedata', 'collections', 'datetime', 'pathlib',
                                        'careerpilot_reminder', 'careerpilot_tool_worker', 'application_manager'})
        done = subprocess.run([sys.executable, '-B', '-c', 'import sys, careerpilot_mail_proposals; print(sorted(m for m in sys.modules if m.split(".")[0] in '
                               '("careerpilot_mail_probe", "careerpilot_mail_collector", "careerpilot_mail_extract", "careerpilot_mail_triage", "anthropic", "openai")))'],
                              capture_output=True, text=True, cwd=str(Path(proposals.__file__).parent))
        self.assertEqual(done.stdout.strip(), '[]', done.stderr)

    def test_source_never_calls_a_sheet_write(self):
        source = Path(proposals.__file__).read_text(encoding='utf-8')
        for word in ('create_application', 'batchUpdate', 'write_service', 'parse_mode', 'gmail_get'):
            self.assertNotIn(word, source)
        self.assertEqual(source.count('update_application'), 1)          # D2: the one write goes through the worker's update path (write_status)

    def test_acl_is_applied_before_any_proposal_file_exists(self):
        self.extractions(ex(1), ex(2, 'Contoh Tidak Ada'))
        def check(folder):
            for name in ('proposals.jsonl', 'proposal_notes.jsonl', 'proposals.lock', 'proposals.jsonl.tmp'):
                self.assertFalse((Path(folder) / name).exists(), name)
        self.restrict.side_effect = check
        self.assertEqual(self.send()[0], 0)
        self.restrict.assert_called()

    def test_writes_are_atomic(self):
        self.extractions(ex(1))
        real = os.replace
        calls = []
        def spy(src, dst): calls.append((Path(src).name, Path(dst).name)); real(src, dst)
        with patch.object(proposals.os, 'replace', spy):
            self.send()
        self.assertIn(('proposals.jsonl.tmp', 'proposals.jsonl'), calls)
        self.assertFalse(list(self.mail.glob('*.tmp')))

    def test_only_one_process_at_a_time(self):
        self.extractions(ex(1)); self.mail.mkdir(exist_ok=True)
        with reminder.run_lock(self.mail / 'proposals.lock'):
            code, out = self.send()
        self.assertEqual(code, 0); self.assertIn('Proses lain', out)
        self.assertEqual(self.telegram.sent, []); self.assertFalse((self.mail / 'proposals.jsonl').exists())

    def test_corrupt_files_fail_closed(self):
        self.extractions(ex(1))
        for name, garbage in (('proposals.jsonl', '{not json\n'), ('proposals.jsonl', '{"proposal_id": 1}\n'), ('proposal_notes.jsonl', 'oops\n'), ('extractions.jsonl', '[1,2]\n')):
            self.mail.joinpath(name).write_text(garbage)
            self.assertEqual(self.send()[0], 1, name)
            self.assertEqual(self.go('--run')[0], 1, name)
            self.assertEqual(self.telegram.sent, [])
            self.assertEqual(self.mail.joinpath(name).read_text(), garbage)
            self.mail.joinpath(name).unlink()
            self.extractions(ex(1))

    def test_unreadable_proposal_listing_also_fails(self):
        self.mail.mkdir(); (self.mail / 'proposals.jsonl').write_text('nonsense')
        self.assertEqual(self.go('--list')[0], 1); self.assertEqual(self.go('--show', '1')[0], 1); self.assertEqual(self.go('--cancel', '1')[0], 1)

    def test_duplicate_proposal_ids_fail_closed(self):
        self.extractions(ex(1)); self.send()
        [p] = self.load(); self.write('proposals.jsonl', [p, p])
        self.assertEqual(self.go('--list')[0], 1)

    def test_tracker_header_change_fails_closed(self):
        self.extractions(ex(1))
        def broken(target):
            resource = fake_sheets.grid(self.records)
            resource['sheets'][0]['data'][0]['rowData'][0]['values'][1] = {'effectiveValue': {'stringValue': 'Role'}}
            return ApplicationManager(fake_sheets.FakeSheets(resource), 'fake')
        code, out = self.go('--run', '--send', manager_factory=broken)
        self.assertEqual(code, 2); self.assertIn('struktur tracker', out)
        self.assertFalse(self.mail.joinpath('proposals.jsonl').exists()); self.assertEqual(self.telegram.sent, [])

    def test_tracker_rows_missing_columns_fail_closed(self):
        self.extractions(ex(1))
        class Odd:
            def list_applications(inner): return [{'row': 5, 'company': 'Contoh Alpha', 'position': 'Engineer'}]
        code, out = self.go('--run', '--send', manager_factory=lambda t: Odd())
        self.assertEqual(code, 2); self.assertEqual(self.telegram.sent, []); self.assertFalse(self.mail.joinpath('proposals.jsonl').exists())

    def test_unclear_mode_fails_closed_before_anything(self):
        self.use_env(CAREERPILOT_TOOL_ENV='')
        self.extractions(ex(1))
        code, out = self.send()
        self.assertEqual(code, 1); self.assertEqual(self.built, 0); self.assertEqual(self.telegram.created, [])
        self.assertFalse(self.mail.joinpath('proposals.jsonl').exists())
        self.use_env(CAREERPILOT_TOOL_ENV='STAGING')
        self.assertEqual(self.send()[0], 1); self.assertEqual(self.built, 0)

    def test_missing_secrets_fail_closed(self):
        self.extractions(ex(1)); self.secrets.unlink()
        self.assertEqual(self.send()[0], 1); self.assertEqual(self.built, 0)

    def test_telegram_failure_does_not_print_the_token(self):
        self.extractions(ex(1)); self.telegram.fail = True
        _, out = self.send()
        self.assertNotIn(FAKE_TOKEN, out + self.disk_text())

    def test_unexpected_error_prints_only_the_class(self):
        self.extractions(ex(1))
        class Boom:
            def list_applications(inner): raise RuntimeError('SECRET-DETAIL contoh')
        code, out = self.go('--run', manager_factory=lambda t: Boom())
        self.assertEqual(code, 4); self.assertNotIn('SECRET-DETAIL', out + self.log_file.read_text())

    def test_usage_errors(self):
        for argv in (['--send'], ['--run', '--list'], ['--show', 'abc'], ['--show', '0'], ['--cancel', '-3'], ['--list', '--send'], []):
            with self.assertRaises(SystemExit) as raised:
                self.go(*argv)
            self.assertEqual(raised.exception.code, 64, argv)


class VerifyTests(Case):
    def setUp(self):
        super().setUp()
        self.codes = iter(['K7M2'])
        self.extractions(ex(1)); self.send()

    def verify(self, code): return proposals.verify_code(self.deps(), 1, code)
    def state(self): return self.load()[0]['state']

    def test_right_code(self):
        self.assertEqual(self.verify('K7M2'), 'OK'); self.assertEqual(self.state(), 'sent'); self.assertEqual(self.load()[0]['failed_attempts'], 0)

    def test_case_and_spaces_are_forgiven(self):
        self.assertEqual(self.verify(' k7m2 '), 'OK')

    def test_wrong_code_is_counted(self):
        self.assertEqual(self.verify('AAAA'), 'SALAH'); self.assertEqual(self.load()[0]['failed_attempts'], 1)
        self.assertEqual(self.verify(''), 'SALAH'); self.assertEqual(self.verify(None), 'SALAH'); self.assertEqual(self.verify('K7M2K'), 'SALAH')
        self.assertEqual(self.load()[0]['failed_attempts'], 4); self.assertEqual(self.state(), 'sent')

    def test_five_wrong_codes_lock_and_the_right_code_no_longer_works(self):
        for n in range(4):
            self.assertEqual(self.verify('AAAA'), 'SALAH')
        self.assertEqual(self.verify('AAAA'), 'TERKUNCI'); self.assertEqual(self.state(), 'locked')
        self.assertEqual(self.verify('K7M2'), 'TERKUNCI'); self.assertEqual(self.load()[0]['failed_attempts'], 5)

    def test_four_wrong_then_right_still_works(self):
        for n in range(4): self.verify('AAAA')
        self.assertEqual(self.verify('K7M2'), 'OK')

    def test_wrong_state_is_refused(self):
        for state in ('new', 'applied', 'declined', 'cancelled', 'expired'):
            rows = self.load(); rows[0]['state'] = state; self.write('proposals.jsonl', rows)
            self.assertEqual(self.verify('K7M2'), 'STATE_SALAH', state)
            self.assertEqual(self.load()[0]['failed_attempts'], 0)

    def test_expired_proposal_is_refused_and_marked(self):
        self.clock = NOW + timedelta(days=7, seconds=1)
        self.assertEqual(self.verify('K7M2'), 'KEDALUWARSA'); self.assertEqual(self.state(), 'expired')
        self.assertEqual(self.verify('K7M2'), 'STATE_SALAH')

    def test_valid_until_the_last_moment(self):
        self.clock = NOW + timedelta(days=7)
        self.assertEqual(self.verify('K7M2'), 'OK')

    def test_unknown_id(self):
        self.assertEqual(proposals.verify_code(self.deps(), 99, 'K7M2'), 'TIDAK_ADA')

    def test_comparison_is_constant_time(self):
        with patch.object(proposals.hmac, 'compare_digest', wraps=proposals.hmac.compare_digest) as spy:
            self.verify('K7M2'); self.verify('AAAA')
        self.assertEqual(spy.call_count, 2)

    def test_read_proposal_has_fingerprint_but_no_code_material(self):
        p = proposals.read_proposal(self.deps(), 1)
        self.assertNotIn('code_hash', p); self.assertNotIn('code_salt', p)
        self.assertEqual(p['row_fingerprint'], proposals.row_fingerprint(dict(rec(), row=5)))
        self.assertIsNone(proposals.read_proposal(self.deps(), 7))

    def test_set_state_rules(self):
        proposals.set_state(self.deps(), 1, 'declined', ('sent',))
        self.assertEqual(self.state(), 'declined')
        with self.assertRaises(proposals.ProposalError): proposals.set_state(self.deps(), 1, 'applied', ('sent',))
        with self.assertRaises(proposals.ProposalError): proposals.set_state(self.deps(), 5, 'applied', ('sent',))

    def test_verify_does_not_touch_sheets_or_telegram(self):
        built, sent = self.built, len(self.telegram.sent)
        self.verify('K7M2'); self.verify('AAAA')
        self.assertEqual((self.built, len(self.telegram.sent)), (built, sent))


class CommandTests(Case):
    def setUp(self):
        super().setUp()
        self.extractions(ex(1)); self.send()

    def test_list_and_show_without_code(self):
        code, out = self.go('--list')
        self.assertEqual(code, 0)
        self.assertIn('#1 | Contoh Alpha | Applied -> Rejected | sent | 0 jam', out)
        self.clock = NOW + timedelta(days=3)
        self.assertIn('| 3 hari', self.go('--list')[1])
        code, out = self.go('--show', '1')
        self.assertEqual(code, 0)
        for text in ('perusahaan: Contoh Alpha', 'baris: 5', 'status: Applied -> Rejected', 'tanggal email: 2026-12-08', 'salah kode: 0', 'kutipan: kami tidak'):
            self.assertIn(text, out)
        p = self.load()[0]
        for secret in (p['code_hash'], p['code_salt'], self.codes_sent()[0]):
            self.assertNotIn(secret, out)
        self.assertNotIn(self.codes_sent()[0], self.go('--list')[1])

    def test_show_unknown_id(self):
        self.assertEqual(self.go('--show', '9')[0], 1)

    def test_cancel(self):
        code, out = self.go('--cancel', '1')
        self.assertEqual(code, 0); self.assertEqual(self.load()[0]['state'], 'cancelled')
        self.assertEqual(self.go('--cancel', '1')[0], 1)
        self.assertEqual(self.go('--cancel', '8')[0], 1)
        self.assertEqual(proposals.verify_code(self.deps(), 1, self.codes_sent()[0]), 'STATE_SALAH')

    def test_cancel_refuses_finished_states(self):
        rows = self.load(); rows[0]['state'] = 'applied'; self.write('proposals.jsonl', rows)
        self.assertEqual(self.go('--cancel', '1')[0], 1); self.assertEqual(self.load()[0]['state'], 'applied')

    def test_a_cancelled_message_is_not_proposed_again(self):
        self.go('--cancel', '1'); self.send()
        self.assertEqual(len(self.load()), 1); self.assertEqual(len(self.telegram.sent), 1)


class DemoAndDirectoryTests(Case):
    def setUp(self):
        super().setUp()
        self.records = [rec('Contoh Alpha', status='Applied'), rec('Contoh Beta', 'Analyst', 'Interview'), rec('Contoh Gamma', 'Designer', 'Technical Test'),
                        rec('Contoh Delta', status='Draft'), rec('PT Nyata Sekali')]
        self.demo = self.root / 'mail-demo'

    def test_make_demo_creates_fake_files_then_the_flow_works_end_to_end(self):
        self.restrict.side_effect = lambda folder: self.assertFalse((Path(folder) / 'extractions.jsonl').exists())
        code, out = self.go('--make-demo', str(self.demo))
        self.assertEqual(code, 0); self.restrict.assert_called()
        rows = [json.loads(l) for l in (self.demo / 'extractions.jsonl').read_text().splitlines()]
        self.assertEqual([r['status_hint'] for r in rows], ['Rejected', 'Offer', 'Rejected', 'Rejected', 'Unknown'])
        self.assertTrue(all(r['company'].startswith('Contoh ') for r in rows))
        self.assertEqual(self.sheet.writes, [])
        self.restrict.side_effect = None
        self.use_env(CAREERPILOT_MAIL_DIR=str(self.demo))
        self.assertEqual(self.go('--run', directory=None)[0], 0)
        self.assertIn('usulan', self.last_output.lower())
        self.go('--run', '--send', directory=None)
        self.assertEqual(len(self.load_from(self.demo)), 3)
        self.assertEqual(len(self.telegram.sent), 4)                                       # three proposals + one summary of manual notes
        self.assertIn('Contoh Tanpa Baris Demo', self.telegram.sent[-1])
        self.assertFalse(self.mail.exists())                                              # nothing leaked into the other folder

    def load_from(self, folder): return [json.loads(l) for l in (folder / 'proposals.jsonl').read_text().splitlines()]

    def test_make_demo_only_in_test_mode(self):
        self.use_env(CAREERPILOT_TOOL_ENV='PRODUCTION')
        self.assertEqual(self.go('--make-demo', str(self.demo))[0], 1)
        self.assertFalse(self.demo.exists())

    def test_make_demo_only_in_a_demo_named_folder(self):
        for name in ('mail', 'real-mail', 'x'):
            self.assertEqual(self.go('--make-demo', str(self.root / name))[0], 1)
            self.assertFalse((self.root / name).exists())

    def test_make_demo_does_not_overwrite(self):
        self.assertEqual(self.go('--make-demo', str(self.demo))[0], 0)
        before = (self.demo / 'extractions.jsonl').read_text()
        self.assertEqual(self.go('--make-demo', str(self.demo))[0], 1)
        self.assertEqual((self.demo / 'extractions.jsonl').read_text(), before)

    def test_make_demo_needs_usable_rows(self):
        self.records = [rec('Contoh Delta', status='Draft'), rec('PT Nyata Sekali')]
        self.assertEqual(self.go('--make-demo', str(self.demo))[0], 1); self.assertFalse(self.demo.exists())

    def test_env_directory_must_be_a_demo_folder(self):
        self.use_env(CAREERPILOT_MAIL_DIR=str(self.root / 'real'))
        with self.assertRaises(proposals.ProposalError): proposals.mail_dir()
        with self.assertRaises(probe.MailError): probe.mail_dir()
        self.assertEqual(self.go('--run', directory=None)[0], 1)
        self.use_env(CAREERPILOT_MAIL_DIR=str(self.root / 'x-DEMO'))
        self.assertEqual(proposals.mail_dir(), (self.root / 'x-DEMO').resolve()); self.assertEqual(probe.mail_dir(), (self.root / 'x-DEMO').resolve())

    def test_default_directory_without_env(self):
        self.use_env(LOCALAPPDATA=str(self.root / 'local'))
        self.assertEqual(proposals.mail_dir(), self.root / 'local' / 'careerpilot-mail')
        self.assertEqual(probe.mail_dir(), self.root / 'local' / 'careerpilot-mail')


if __name__ == '__main__':
    unittest.main()
