"""Offline tests for careerpilot_reminder: fake Sheets, fake Telegram, temp state files, no network."""
import contextlib
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch

import careerpilot_reminder as reminder
import careerpilot_tool_worker as worker
import fake_sheets
from application_manager import ApplicationManager, JAKARTA, ManagerError

FAKE_TEST_ID = 'FAKE-test-sheet-id-for-reminder-tests-0001'
FAKE_PRODUCTION_ID = 'FAKE-prod-sheet-id-for-reminder-tests-0002'
FAKE_TOKEN = '123456789:FAKE_reminder_token_for_unit_tests_0000'
FAKE_CHAT = '555000111'
TODAY = date(2026, 12, 9)


def sha(value): return hashlib.sha256(value.encode('utf-8')).hexdigest()
def d(n): return (TODAY + timedelta(days=n)).isoformat()
def rec(company, position='Engineer', status='Interview', **fields):
    return {'company': company, 'position': position, 'status': status, **fields}


class FakeTelegramService:
    def __init__(self): self.sent, self.fail, self.chats, self.created = [], False, set(), []
    def factory(self, token, chat_id=None):
        service = self
        class Client:
            def send(self, text):
                if service.fail: raise reminder.TelegramError('http', 500)
                service.sent.append(text)
            def private_chat_ids(self): return set(service.chats)
        service.created.append((token, chat_id))
        return Client()


class ReminderCase(unittest.TestCase):
    ENV = {'CAREERPILOT_TOOL_ENV': 'TEST', 'CAREERPILOT_TEST_SPREADSHEET_ID': FAKE_TEST_ID,
           'CAREERPILOT_SPREADSHEET_ID': FAKE_PRODUCTION_ID}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.paths = reminder.Paths(root / 'sent.jsonl', root / 'run.lock', root / 'state.json', root / 'run.log')
        self.secrets = root / 'secrets' / 'telegram.env'
        self.secrets.parent.mkdir()
        self.secrets.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n{reminder.CHAT_VARIABLE}={FAKE_CHAT}\n')
        self.telegram = FakeTelegramService()
        self.records, self.sheet, self.targets, self.manager_error = [], None, [], None
        self.clock = datetime(2026, 12, 9, 7, 0, tzinfo=JAKARTA)
        self.log_stream = io.StringIO()
        self.logger = logging.Logger('reminder-test'); self.logger.addHandler(logging.StreamHandler(self.log_stream))
        self.logger.setLevel(logging.INFO)
        self.deps = reminder.Deps(paths=self.paths, logger=self.logger, now=lambda: self.clock, manager_factory=self.manager,
                                  telegram_factory=self.telegram.factory, secrets_file=lambda: self.secrets,
                                  restrict=Mock(), read_secret=lambda prompt: FAKE_TOKEN, confirm=lambda prompt: 'YA')
        patches = [patch.object(worker, 'TEST_ID_SHA256', sha(FAKE_TEST_ID)),
                   patch.object(worker, 'PRODUCTION_ID_SHA256', sha(FAKE_PRODUCTION_ID)),
                   patch.object(worker, 'ENV_FILE', Path('nonexistent.env'))]
        for p in patches: p.start(); self.addCleanup(p.stop)
        self.use_env(**self.ENV)

    def use_env(self, **values):
        env = {k: v for k, v in os.environ.items() if not k.startswith('CAREERPILOT_')}
        env.update(values)
        patcher = patch.dict('os.environ', env, clear=True); patcher.start(); self.addCleanup(patcher.stop)

    def manager(self, target):
        self.targets.append(target)
        if self.manager_error: raise self.manager_error
        self.sheet = fake_sheets.FakeSheets(fake_sheets.grid(self.records))
        return ApplicationManager(self.sheet, 'fake')

    def go(self, send=True, today=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = reminder.run(send, self.deps, today)
        return code, out.getvalue()

    def day(self, n): self.clock = datetime(2026, 12, 9, 7, 0, tzinfo=JAKARTA) + timedelta(days=n)
    def logs(self): return self.log_stream.getvalue()
    def sent_lines(self): return self.paths.sent.read_text().splitlines() if self.paths.sent.is_file() else []


class RuleTests(ReminderCase):
    def due(self, record):
        return [(i.kind, i.offset, i.days) for i in reminder.collect([{**record, 'row': 5}], TODAY, 'TEST', 'abcd1234')[0]]

    def test_offset_table_per_kind(self):
        cases = {  # kind -> (status, {days until target: the offset that is due})
            'interview_date': ('Interview', {0: 0, 1: 1, 2: 3, 3: 3}),
            'test_deadline': ('Technical Test', {0: 0, 1: 1, 2: 3, 3: 3}),
            'test_start': ('Assessment', {0: 0, 1: 1}),
            'follow_up_date': ('Applied', {0: 0}),
        }
        for kind, (status, expected) in cases.items():
            for days in range(-2, 7):
                with self.subTest(kind=kind, days=days):
                    got = self.due(rec('Contoh A', status=status, **{kind: d(days)}))
                    self.assertEqual(got, [(kind, expected[days], days)] if days in expected else [])

    def test_final_interview_and_both_test_dates(self):
        self.assertEqual(self.due(rec('Contoh A', status='Final Interview', interview_date=d(1))), [('interview_date', 1, 1)])
        got = self.due(rec('Contoh A', status='Technical Test', test_start=d(1), test_deadline=d(3)))
        self.assertEqual(sorted(got), [('test_deadline', 3, 3), ('test_start', 1, 1)])

    def test_dates_only_count_for_their_status(self):
        everything = {k: d(0) for k in ('interview_date', 'test_start', 'test_deadline', 'follow_up_date')}
        for status in ('Applied', 'Screening', 'Offer', 'On Hold', 'Draft', ''):
            kinds = {k for k, *_ in self.due(rec('Contoh A', status=status, **everything))}
            self.assertEqual(kinds, {'follow_up_date'}, status)
        self.assertEqual({k for k, *_ in self.due(rec('Contoh A', status='Interview', **everything))}, {'interview_date', 'follow_up_date'})
        self.assertEqual({k for k, *_ in self.due(rec('Contoh A', status='Assessment', **everything))}, {'test_start', 'test_deadline', 'follow_up_date'})

    def test_closed_statuses_never_trigger(self):
        everything = {k: d(0) for k in ('interview_date', 'test_start', 'test_deadline', 'follow_up_date')}
        for status in ('Accepted', 'Rejected', 'Withdrawn', 'Closed', 'REJECTED', '  closed '):
            self.assertEqual(self.due(rec('Contoh A', status=status, **everything)), [], status)

    def test_invalid_or_blank_dates_are_skipped_and_counted(self):
        items, invalid = reminder.collect([{**rec('Contoh A', interview_date='bukan tanggal', follow_up_date=''), 'row': 5}], TODAY, 'TEST', 'abcd1234')
        self.assertEqual((items, invalid), ([], 1))

    def test_message_text(self):
        self.records = [rec('Contoh A', 'Backend', interview_date=d(0)), rec('Contoh B', 'QA', status='Technical Test', test_deadline=d(1)),
                        rec('Contoh C', 'PM', interview_date=d(3))]
        self.go()
        lines = self.telegram.sent[0].split('\n')
        self.assertEqual(lines[0], f'[TEST] CareerPilot - {reminder.DAY_NAMES[TODAY.weekday()]}, {TODAY.isoformat()}')
        self.assertEqual(lines[1], 'HARI INI - Interview: Contoh A (Backend). Jam belum tercatat, cek email/undangan.')
        self.assertEqual(lines[2], f'BESOK - Deadline tes: Contoh B (QA), {d(1)}')
        self.assertEqual(lines[3], f'H-3 - Interview: Contoh C (PM), {d(3)}')

    def test_time_note_only_for_interview_on_the_day(self):
        self.records = [rec('Contoh A', status='Technical Test', test_deadline=d(0)), rec('Contoh B', interview_date=d(1))]
        self.go(); self.assertNotIn('Jam belum tercatat', self.telegram.sent[0])

    def test_message_uses_only_whitelisted_fields(self):
        secrets = ('SALARY-999', 'RECRUITER-X', 'NOTE-Y', 'URL-Z', 'ACTION-W')
        self.records = [rec('Contoh A', interview_date=d(0), offer_salary=secrets[0], recruiter_contact=secrets[1],
                            notes=secrets[2], source_url='https://' + secrets[3], next_action=secrets[4])]
        shown = self.go(send=False)[1]
        self.go()
        for secret in secrets:
            self.assertNotIn(secret, self.telegram.sent[0]); self.assertNotIn(secret, shown)


class SandboxAndModeTests(ReminderCase):
    def test_test_mode_sees_only_contoh_rows_and_prefixes_every_message(self):
        self.records = [rec('Real Corp', interview_date=d(0)), rec('Contohan Corp', interview_date=d(0)),
                        rec('CONTOH   shopee', 'Designer', interview_date=d(0))]
        self.go()
        self.assertEqual(len(self.telegram.sent), 1)
        text = self.telegram.sent[0]
        self.assertTrue(text.startswith('[TEST] '))
        self.assertIn('CONTOH shopee', text)
        self.assertNotIn('Real Corp', text); self.assertNotIn('Contohan', text)

    def test_production_has_no_filter_and_no_prefix(self):
        self.use_env(**{**self.ENV, 'CAREERPILOT_TOOL_ENV': 'PRODUCTION'})
        self.records = [rec('Real Corp', interview_date=d(0)), rec('Contoh A', interview_date=d(0))]
        self.go(); text = self.telegram.sent[0]
        self.assertFalse(text.startswith('[TEST]')); self.assertIn('Real Corp', text); self.assertIn('Contoh A', text)
        self.assertEqual(self.targets, [FAKE_PRODUCTION_ID])

    def test_test_mode_targets_the_test_sheet(self):
        self.go(send=False); self.assertEqual(self.targets, [FAKE_TEST_ID])

    def test_missing_mode_fails_closed_before_any_client_or_message(self):
        self.use_env(CAREERPILOT_TEST_SPREADSHEET_ID=FAKE_TEST_ID)
        for send in (False, True):
            code, out = self.go(send)
            self.assertEqual(code, 1); self.assertIn('CAREERPILOT_TOOL_ENV', out)
        self.assertEqual((self.targets, self.telegram.sent, self.telegram.created), ([], [], []))

    def test_invalid_mode_or_wrong_hash_is_rejected_without_echo(self):
        for env, variable, echoed in (({**self.ENV, 'CAREERPILOT_TOOL_ENV': 'STAGING-X1'}, 'CAREERPILOT_TOOL_ENV', 'STAGING-X1'),
                                      ({**self.ENV, 'CAREERPILOT_TEST_SPREADSHEET_ID': FAKE_PRODUCTION_ID}, 'CAREERPILOT_TEST_SPREADSHEET_ID', FAKE_PRODUCTION_ID),
                                      ({k: v for k, v in self.ENV.items() if k != 'CAREERPILOT_TEST_SPREADSHEET_ID'}, 'CAREERPILOT_TEST_SPREADSHEET_ID', None)):
            self.use_env(**env)
            code, out = self.go(False)
            self.assertEqual(code, 1); self.assertIn(variable, out)
            if echoed: self.assertNotIn(echoed, out + self.logs())
        self.assertEqual(self.targets, [])

    def test_send_needs_secrets_but_dry_run_does_not(self):
        self.secrets.unlink()
        self.records = [rec('Contoh A', interview_date=d(0))]
        code, out = self.go(True)
        self.assertEqual(code, 1); self.assertEqual(self.targets, []); self.assertIn('--setup-token', out)
        code, out = self.go(False)
        self.assertEqual(code, 0); self.assertIn('HARI INI', out)

    def test_chat_not_configured_is_named_without_values(self):
        self.secrets.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n')
        code, out = self.go(True)
        self.assertEqual(code, 1); self.assertIn(reminder.CHAT_VARIABLE, out); self.assertNotIn(FAKE_TOKEN, out + self.logs())

    def test_the_default_manager_checks_it_got_the_verified_target(self):
        with patch.object(reminder.ApplicationManager, 'from_env') as from_env:
            from_env.return_value = Mock(spreadsheet_id='something-else')
            with self.assertRaises(ManagerError): reminder.default_manager(FAKE_TEST_ID)
            from_env.return_value = Mock(spreadsheet_id=FAKE_TEST_ID)
            self.assertIs(reminder.default_manager(FAKE_TEST_ID), from_env.return_value)
            from_env.assert_called_with(spreadsheet_id=FAKE_TEST_ID)

    def test_the_day_follows_utc_plus_7_not_utc(self):
        self.records = [rec('Contoh A', interview_date='2026-12-09')]
        self.clock = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)      # already the 9th in Jakarta
        self.go(); self.assertIn('HARI INI', self.telegram.sent[0])


class SendLogTests(ReminderCase):
    def setUp(self):
        super().setUp(); self.records = [rec('Contoh A', 'Backend', interview_date=d(1))]

    def test_second_run_sends_nothing(self):
        self.assertEqual(self.go()[0], 0); self.assertEqual(self.go()[0], 0)
        self.assertEqual(len(self.telegram.sent), 1); self.assertEqual(len(self.sent_lines()), 1)

    def test_run_only_sends_when_there_is_something(self):
        self.records = [rec('Contoh A', interview_date=d(9))]
        code, out = self.go(); self.assertEqual((code, self.telegram.sent), (0, [])); self.assertIn('Tidak ada', out)
        self.assertFalse(self.paths.sent.exists())

    def test_every_offset_is_sent_exactly_once_across_days(self):
        self.records = [rec('Contoh A', interview_date=d(3))]
        for n in range(4):
            self.day(n); self.go(); self.go()
        self.assertEqual([t.split('\n')[1].split(' - ')[0] for t in self.telegram.sent], ['H-3', 'BESOK', 'HARI INI'])

    def test_key_has_no_company_name_and_is_stable(self):
        self.go(); entry = json.loads(self.sent_lines()[0])
        self.assertEqual(set(entry), {'key', 'sent_at', 'mode'}); self.assertEqual(entry['mode'], 'TEST')
        self.assertNotIn('Contoh', self.sent_lines()[0]); self.assertNotIn('Backend', self.sent_lines()[0])
        self.assertTrue(entry['key'].startswith(f'TEST|{worker.fingerprint(FAKE_TEST_ID)[:8]}|5|'))
        self.assertTrue(entry['key'].endswith(f'|interview_date|{d(1)}|1'))

    def test_keys_differ_by_mode_and_sheet(self):
        base = {'row': 5, 'company': 'X', 'position': 'Y'}
        keys = {reminder.idempotency_key('TEST', 'aaaaaaaa', base, 'interview_date', TODAY, 1),
                reminder.idempotency_key('PRODUCTION', 'aaaaaaaa', base, 'interview_date', TODAY, 1),
                reminder.idempotency_key('TEST', 'bbbbbbbb', base, 'interview_date', TODAY, 1)}
        self.assertEqual(len(keys), 3)

    def test_catch_up_sends_only_the_tightest_due_offset(self):
        self.records = [rec('Contoh A', interview_date=d(5))]
        self.day(4); self.go()                                              # computer was off while H-3 passed
        self.assertEqual(len(self.telegram.sent), 1); self.assertIn('BESOK', self.telegram.sent[0])
        self.assertEqual(len(self.sent_lines()), 1); self.assertIn('|1"', self.sent_lines()[0])
        self.go(); self.assertEqual(len(self.telegram.sent), 1)
        self.day(5); self.go(); self.assertEqual(len(self.telegram.sent), 2); self.assertIn('HARI INI', self.telegram.sent[1])

    def test_catch_up_inside_the_first_window_reports_real_days(self):
        self.records = [rec('Contoh A', interview_date=d(5))]
        self.day(3); self.go(); self.assertIn('H-2', self.telegram.sent[0])

    def test_changed_date_gets_a_fresh_schedule(self):
        self.go(); self.assertEqual(len(self.telegram.sent), 1)             # target d(1), offset 1
        self.records = [rec('Contoh A', 'Backend', interview_date=d(4))]       # moved later
        self.day(1); self.go(); self.assertEqual(len(self.telegram.sent), 2); self.assertIn('H-3', self.telegram.sent[1])
        self.go(); self.assertEqual(len(self.telegram.sent), 2)

    def test_date_moved_to_today_is_reminded_again(self):
        self.go(); self.records = [rec('Contoh A', 'Backend', interview_date=d(0))]
        self.go(); self.assertEqual(len(self.telegram.sent), 2); self.assertIn('HARI INI', self.telegram.sent[1])

    def test_status_turning_closed_stops_reminders(self):
        self.records = [rec('Contoh A', interview_date=d(3))]
        self.go(); self.assertEqual(len(self.telegram.sent), 1)
        self.records = [rec('Contoh A', status='Rejected', interview_date=d(3))]
        for n in (1, 2, 3): self.day(n); self.go()
        self.assertEqual(len(self.telegram.sent), 1)

    def test_status_closed_before_first_reminder_sends_nothing(self):
        self.records = [rec('Contoh A', status='Withdrawn', interview_date=d(1))]
        self.go(); self.assertEqual(self.telegram.sent, [])

    def test_status_change_to_another_pair_changes_the_kind(self):
        self.records = [rec('Contoh A', status='Technical Test', interview_date=d(1))]
        self.go(); self.assertEqual(self.telegram.sent, [])                 # interview_date is irrelevant for Technical Test

    def test_a_different_application_in_the_same_row_is_not_suppressed(self):
        self.go()
        self.records = [rec('Contoh Z', 'Other', interview_date=d(1))]
        self.go(); self.assertEqual(len(self.telegram.sent), 2); self.assertIn('Contoh Z', self.telegram.sent[1])

    def test_overflow_lines_are_not_recorded_and_follow_later(self):
        self.records = [rec(f'Contoh C{n:02d}', interview_date=d(0)) for n in range(12)]
        self.go()
        first = self.telegram.sent[0].split('\n')
        self.assertEqual(len(first), 1 + reminder.MAX_LINES + 1); self.assertIn('+2 lagi', first[-1])
        self.assertEqual(len(self.sent_lines()), reminder.MAX_LINES)
        self.go(); self.assertEqual(len(self.telegram.sent), 2); self.assertIn('Contoh C10', self.telegram.sent[1])
        self.go(); self.assertEqual(len(self.telegram.sent), 2)

    def test_prune_removes_only_old_targets_and_bad_lines_are_tolerated(self):
        base = {'company': 'X', 'position': 'Y'}
        old = reminder.idempotency_key('TEST', 'aaaaaaaa', {**base, 'row': 5}, 'interview_date', TODAY - timedelta(days=61), 0)
        recent = reminder.idempotency_key('TEST', 'aaaaaaaa', {**base, 'row': 6}, 'interview_date', TODAY - timedelta(days=10), 0)
        self.paths.sent.write_text('\n'.join([json.dumps({'key': old}), json.dumps({'key': recent}), 'not json', '']), encoding='utf-8')
        self.go()
        text = self.paths.sent.read_text()
        self.assertNotIn(old, text); self.assertIn(recent, text); self.assertIn('not json', text)
        self.assertIn('log_rusak=1', self.logs())

    def test_dry_run_prints_but_sends_and_records_nothing(self):
        code, out = self.go(send=False)
        self.assertEqual(code, 0); self.assertIn('BESOK - Interview: Contoh A (Backend)', out); self.assertIn('TIDAK dikirim', out)
        self.assertEqual(self.telegram.sent, []); self.assertEqual(self.telegram.created, [])
        self.assertFalse(self.paths.sent.exists()); self.assertFalse(self.paths.state.exists())
        self.assertEqual(self.go(send=False)[1], out)

    def test_dry_run_respects_what_was_already_sent(self):
        self.go(); self.assertIn('Tidak ada', self.go(send=False)[1])

    def test_default_cli_mode_is_dry_run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out): self.assertEqual(reminder.main([], self.deps), 0)
        self.assertEqual(self.telegram.sent, []); self.assertIn('TIDAK dikirim', out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(reminder.main(['--send'], self.deps), 0)
        self.assertEqual(len(self.telegram.sent), 1)

    def test_today_option_is_dry_run_only(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out): reminder.main(['--today', d(0)], self.deps)
        self.assertIn('BESOK', out.getvalue())
        for argv in (['--send', '--today', d(0)], ['--today', 'besok'], ['--setup-chat', '--today', d(0)], ['--setup-chat-id', '--today', d(0)]):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised: reminder.main(argv, self.deps)
            self.assertEqual(raised.exception.code, 64)

    def test_second_process_holding_the_lock_sends_nothing(self):
        with reminder.run_lock(self.paths.lock):
            code, out = self.go()
        self.assertEqual((code, self.telegram.sent), (0, [])); self.assertIn('sedang berjalan', out)
        self.go(); self.assertEqual(len(self.telegram.sent), 1)             # lock released: the next run works


class FailureTests(ReminderCase):
    def setUp(self):
        super().setUp(); self.records = [rec('Contoh A', interview_date=d(1))]

    def fail_runs(self, n):
        return [self.go()[0] for _ in range(n)]

    def test_telegram_failure_records_nothing_and_next_run_retries(self):
        self.telegram.fail = True
        self.assertEqual(self.go()[0], 3); self.assertEqual(self.sent_lines(), [])
        self.telegram.fail = False
        self.assertEqual(self.go()[0], 0); self.assertEqual(len(self.telegram.sent), 1); self.assertEqual(len(self.sent_lines()), 1)

    def test_sheets_failure_sends_nothing_and_leaks_no_detail(self):
        self.manager_error = RuntimeError('SECRET-DETAIL https://api.telegram.org/bot' + FAKE_TOKEN)
        code, out = self.go()
        self.assertEqual(code, 2); self.assertEqual(self.telegram.sent, [])
        for text in (out, self.logs()): self.assertNotIn('SECRET-DETAIL', text); self.assertNotIn(FAKE_TOKEN, text)

    def test_alert_after_three_consecutive_failures_only_once(self):
        self.manager_error = ManagerError('api_error', 'boom')
        self.assertEqual(self.fail_runs(2), [2, 2]); self.assertEqual(self.telegram.sent, [])
        self.fail_runs(1)
        self.assertEqual(len(self.telegram.sent), 1)
        alert = self.telegram.sent[0]
        self.assertTrue(alert.startswith('[TEST] ')); self.assertIn('3 kali beruntun', alert); self.assertIn('Google Sheets', alert)
        for secret in (FAKE_TOKEN, FAKE_CHAT, FAKE_TEST_ID, 'Contoh', 'boom'): self.assertNotIn(secret, alert)
        self.fail_runs(3); self.assertEqual(len(self.telegram.sent), 1)

    def test_success_resets_the_counter_and_the_alert(self):
        self.manager_error = ManagerError('api_error', 'x')
        self.fail_runs(3); self.assertEqual(len(self.telegram.sent), 1)
        self.manager_error = None
        self.assertEqual(self.go()[0], 0)                                   # the real reminder; state reset
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertEqual(reminder.load_state(self.paths.state), {'consecutive_failures': 0, 'alert_sent': False})
        self.manager_error = ManagerError('api_error', 'x')
        self.fail_runs(2); self.assertEqual(len(self.telegram.sent), 2)
        self.fail_runs(1); self.assertEqual(len(self.telegram.sent), 3)

    def test_two_failures_then_success_never_alerts(self):
        self.manager_error = ManagerError('api_error', 'x'); self.fail_runs(2)
        self.manager_error = None; self.go()
        self.manager_error = ManagerError('api_error', 'x'); self.fail_runs(2)
        self.assertEqual(len(self.telegram.sent), 1)                        # only the real reminder

    def test_alert_that_cannot_be_sent_is_retried_on_the_next_failure(self):
        self.manager_error = ManagerError('api_error', 'x'); self.telegram.fail = True
        self.fail_runs(3); self.assertFalse(reminder.load_state(self.paths.state)['alert_sent'])
        self.telegram.fail = False; self.fail_runs(1)
        self.assertEqual(len(self.telegram.sent), 1); self.assertTrue(reminder.load_state(self.paths.state)['alert_sent'])

    def test_telegram_failures_count_too(self):
        self.telegram.fail = True; self.fail_runs(3)
        self.assertEqual(reminder.load_state(self.paths.state)['consecutive_failures'], 3)

    def test_configuration_failures_count_and_alert_when_secrets_exist(self):
        self.use_env(CAREERPILOT_TEST_SPREADSHEET_ID=FAKE_TEST_ID)         # no mode
        self.fail_runs(3)
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertTrue(self.telegram.sent[0].startswith('[?] ')); self.assertIn('konfigurasi', self.telegram.sent[0])

    def test_dry_run_failures_are_not_counted(self):
        self.manager_error = ManagerError('api_error', 'x')
        for _ in range(4): self.assertEqual(self.go(send=False)[0], 2)
        self.assertFalse(self.paths.state.exists()); self.assertEqual(self.telegram.sent, [])

    def test_alert_in_production_has_no_test_prefix(self):
        self.use_env(**{**self.ENV, 'CAREERPILOT_TOOL_ENV': 'PRODUCTION'})
        self.manager_error = ManagerError('api_error', 'x'); self.fail_runs(3)
        self.assertFalse(self.telegram.sent[0].startswith('[TEST]'))


class SafetyTests(ReminderCase):
    def test_no_write_ever_reaches_the_sheet(self):
        self.records = [rec('Contoh A', interview_date=d(1))]
        self.go(); self.go(send=False)
        self.assertEqual(self.sheet.writes, [])

    def test_source_has_no_write_path(self):
        source = Path(reminder.__file__).read_text(encoding='utf-8')
        for word in ('create_application', 'update_application', 'write=True', 'write_service', 'batchUpdate', 'BASE_SCOPE'):
            self.assertNotIn(word, source, word)

    def test_logs_and_state_never_hold_secrets_or_names(self):
        self.records = [rec('Contoh A', 'Backend', interview_date=d(1))]
        self.go(); self.telegram.fail = True; self.day(1); self.records = [rec('Contoh B', 'QA', interview_date=d(0))]; self.go()
        everything = self.logs() + ''.join(p.read_text() for p in (self.paths.sent, self.paths.state) if p.is_file())
        for secret in (FAKE_TOKEN, FAKE_CHAT, FAKE_TEST_ID, FAKE_PRODUCTION_ID, 'Contoh', 'Backend', 'QA'):
            self.assertNotIn(secret, everything, secret)
        self.assertIn('row=5 jenis=interview_date offset=1', self.logs())

    def test_telegram_errors_carry_no_url_or_token(self):
        def opener_url_error(request, timeout):
            raise urllib.error.URLError(f'cannot reach {request.full_url}')
        def opener_http(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, 'Unauthorized', {}, None)
        for opener, label, status in ((opener_url_error, 'URLError', None), (opener_http, 'http', 401)):
            with self.assertRaises(reminder.TelegramError) as raised:
                reminder.Telegram(FAKE_TOKEN, FAKE_CHAT, opener).send('hi')
            error = raised.exception
            self.assertEqual((error.label, error.status), (label, status))
            self.assertNotIn(FAKE_TOKEN, str(error)); self.assertIsNone(error.__cause__); self.assertTrue(error.__suppress_context__)

    def test_telegram_request_shape(self):
        seen = {}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true, "result": []}'
        def opener(request, timeout):
            seen.update(url=request.full_url, body=json.loads(request.data), timeout=timeout); return Response()
        reminder.Telegram(FAKE_TOKEN, FAKE_CHAT, opener).send('halo')
        self.assertEqual(seen['url'], f'https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage')
        self.assertEqual(seen['body'], {'chat_id': FAKE_CHAT, 'text': 'halo', 'disable_web_page_preview': True}); self.assertEqual(seen['timeout'], 20)
        class NotOk(Response):
            def read(self): return b'{"ok": false}'
        with self.assertRaises(reminder.TelegramError): reminder.Telegram(FAKE_TOKEN, FAKE_CHAT, lambda r, timeout: NotOk()).send('x')

    def test_no_new_dependency(self):
        source = Path(reminder.__file__).read_text(encoding='utf-8')
        for name in ('requests', 'httpx', 'aiohttp', 'telegram', 'keyring'):
            self.assertNotRegex(source, rf'(?m)^\s*(import|from)\s+{name}\b')


class SecretsTests(ReminderCase):
    def test_default_secrets_path_is_outside_project_and_hermes(self):
        local = Path(self.tmp.name) / 'Local'; local.mkdir()
        self.use_env(LOCALAPPDATA=str(local))
        self.assertEqual(reminder.secrets_path(), (local / 'careerpilot-reminder' / 'telegram.env').resolve())

    def test_secrets_inside_project_or_hermes_profile_are_refused(self):
        local = Path(self.tmp.name) / 'Local'; local.mkdir()
        for bad in (reminder.PROJECT / 'telegram.env', reminder.PROJECT / 'sub' / 'x.env', local / 'hermes' / 'profiles' / 'careerpilot' / '.env'):
            self.use_env(LOCALAPPDATA=str(local), **{reminder.SECRETS_VARIABLE: str(bad)})
            with self.assertRaises(ManagerError) as raised: reminder.secrets_path()
            self.assertIn(reminder.SECRETS_VARIABLE, str(raised.exception)); self.assertNotIn(str(bad), str(raised.exception))

    def test_secrets_variable_overrides_the_default(self):
        other = Path(self.tmp.name) / 'elsewhere.env'
        self.use_env(**{reminder.SECRETS_VARIABLE: str(other)})
        self.assertEqual(reminder.secrets_path(), other.resolve())

    def test_setup_token_hides_input_and_never_prints_the_token(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        self.deps.secrets_file = lambda: target
        order = []
        self.deps.restrict = lambda folder: order.append(('restrict', Path(folder), target.exists()))
        self.deps.read_secret = lambda prompt: order.append(('prompt', prompt)) or FAKE_TOKEN
        out = io.StringIO()
        with contextlib.redirect_stdout(out): code = reminder.main(['--setup-token'], self.deps)
        self.assertEqual((code, out.getvalue()), (0, 'token tersimpan\n'))
        self.assertEqual(order[1], ('restrict', target.parent, False))      # folder locked down before the file exists
        self.assertEqual(reminder.dotenv_values(target)[reminder.TOKEN_VARIABLE], FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN, out.getvalue() + self.logs())

    def test_setup_token_uses_getpass_by_default(self):
        self.assertIs(reminder.Deps().read_secret, reminder.getpass.getpass)

    def test_setup_token_rejects_a_bad_format_without_echo(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        self.deps.secrets_file = lambda: target; self.deps.read_secret = lambda prompt: 'not-a-token'
        out = io.StringIO()
        with contextlib.redirect_stdout(out): code = reminder.main(['--setup-token'], self.deps)
        self.assertEqual(code, 1); self.assertFalse(target.exists()); self.assertNotIn('not-a-token', out.getvalue())

    def test_setup_token_saves_nothing_if_the_folder_cannot_be_restricted(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        def refuse(folder): raise ManagerError('configuration_error', 'Cannot restrict access to the secrets folder; nothing was saved.')
        self.deps.secrets_file = lambda: target; self.deps.restrict = refuse
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(reminder.main(['--setup-token'], self.deps), 1)
        self.assertFalse(target.exists())

    def chat_setup(self, target):
        self.deps.secrets_file = lambda: target
        out = io.StringIO()
        with contextlib.redirect_stdout(out): code = reminder.main(['--setup-chat'], self.deps)
        return code, out.getvalue()

    def chat_id_setup(self, target, answer):
        self.deps.secrets_file = lambda: target; self.deps.read_secret = lambda prompt: answer
        out = io.StringIO()
        with contextlib.redirect_stdout(out): code = reminder.main(['--setup-chat-id'], self.deps)
        return code, out.getvalue()

    def test_setup_chat_id_saves_a_number_silently_with_the_same_acl_step(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        calls = []
        self.deps.restrict = lambda folder: calls.append((Path(folder), target.exists()))
        for chat in ('987654321', '-1001234567890', ' 42 '):
            code, out = self.chat_id_setup(target, chat)
            self.assertEqual((code, out), (0, 'chat tersimpan\n'))
            self.assertEqual(reminder.dotenv_values(target)[reminder.CHAT_VARIABLE], chat.strip())
        self.assertEqual(calls[0], (target.parent, False))                     # folder locked down before the file exists
        self.assertEqual(len(calls), 3)

    def test_setup_chat_id_keeps_the_token_and_contacts_nobody(self):
        target = Path(self.tmp.name) / 'telegram.env'
        target.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n')
        self.chat_id_setup(target, '123')
        values = reminder.dotenv_values(target)
        self.assertEqual((values[reminder.TOKEN_VARIABLE], values[reminder.CHAT_VARIABLE]), (FAKE_TOKEN, '123'))
        self.assertEqual(self.telegram.created, [])

    def test_setup_chat_id_rejects_non_numbers_without_echo_or_file(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        for bad in ('', 'abc', '12ab', '1.5', '--5', '12 34', '@username', '١٢٣'):
            code, out = self.chat_id_setup(target, bad)
            self.assertEqual(code, 1, bad); self.assertFalse(target.exists(), bad)
            if bad.strip(): self.assertNotIn(bad, out)

    def test_setup_chat_id_never_prints_the_id_and_uses_hidden_input(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        prompts = []
        self.deps.secrets_file = lambda: target; self.deps.read_secret = lambda prompt: prompts.append(prompt) or FAKE_CHAT
        out = io.StringIO()
        with contextlib.redirect_stdout(out): reminder.main(['--setup-chat-id'], self.deps)
        self.assertNotIn(FAKE_CHAT, out.getvalue() + self.logs()); self.assertEqual(len(prompts), 1)

    def test_setup_chat_id_saves_nothing_if_the_folder_cannot_be_restricted(self):
        target = Path(self.tmp.name) / 'new' / 'telegram.env'
        def refuse(folder): raise ManagerError('configuration_error', 'Cannot restrict access to the secrets folder; nothing was saved.')
        self.deps.restrict = refuse
        self.assertEqual(self.chat_id_setup(target, '123')[0], 1); self.assertFalse(target.exists())

    def test_setup_chat_without_yes_is_cancelled_and_never_calls_telegram(self):
        target = Path(self.tmp.name) / 'telegram.env'
        target.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n'); self.telegram.chats = {int(FAKE_CHAT)}
        for answer in ('', 'ya', 'y', 'tidak', 'YA!', 'no', None):
            self.deps.confirm = lambda prompt, a=answer: a
            code, out = self.chat_setup(target)
            self.assertEqual(code, 1, answer); self.assertIn('PERINGATAN', out); self.assertIn('--setup-chat-id', out); self.assertIn('Dibatalkan', out)
        self.assertEqual(self.telegram.created, []); self.assertNotIn(reminder.CHAT_VARIABLE, target.read_text())

    def test_setup_chat_default_confirmation_is_a_prompt_that_defaults_to_cancel(self):
        self.assertIs(reminder.Deps().confirm, input)
        target = Path(self.tmp.name) / 'telegram.env'
        target.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n')
        self.deps.confirm = lambda prompt: ''                                  # just pressing Enter
        self.assertEqual(self.chat_setup(target)[0], 1); self.assertEqual(self.telegram.created, [])

    def test_help_explains_the_single_bot_choice(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit): reminder.main(['--help'], self.deps)
        text = ' '.join(out.getvalue().split())
        for needle in ('--setup-chat-id', '--setup-chat', 'HTTP 409', 'Hermes', 'getUpdates'): self.assertIn(needle, text)

    def test_setup_chat_saves_the_chat_without_printing_it_and_keeps_the_token(self):
        target = Path(self.tmp.name) / 'telegram.env'
        target.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n'); self.telegram.chats = {int(FAKE_CHAT)}
        code, out = self.chat_setup(target)
        self.assertEqual(code, 0); self.assertTrue(out.startswith('PERINGATAN')); self.assertTrue(out.endswith('\nchat tersimpan\n'))
        self.assertNotIn(FAKE_CHAT, out)
        values = reminder.dotenv_values(target)
        self.assertEqual((values[reminder.TOKEN_VARIABLE], values[reminder.CHAT_VARIABLE]), (FAKE_TOKEN, FAKE_CHAT))
        self.assertEqual(self.telegram.created, [(FAKE_TOKEN, None)])

    def test_setup_chat_refuses_zero_or_several_chats_and_missing_token(self):
        target = Path(self.tmp.name) / 'telegram.env'
        code, out = self.chat_setup(target); self.assertEqual(code, 1); self.assertIn('--setup-token', out)
        target.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n')
        code, out = self.chat_setup(target); self.assertEqual(code, 1); self.assertIn('Start', out)
        self.telegram.chats = {111, 222}
        code, out = self.chat_setup(target); self.assertEqual(code, 1); self.assertNotIn('111', out); self.assertNotIn('222', out)
        self.assertNotIn(reminder.CHAT_VARIABLE, target.read_text())

    def test_private_chat_ids_ignores_groups_and_junk(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({'ok': True, 'result': [
                {'message': {'chat': {'id': 7, 'type': 'private'}}}, {'message': {'chat': {'id': -9, 'type': 'group'}}}, {'edited': 1}, 'junk']}).encode()
        self.assertEqual(reminder.Telegram(FAKE_TOKEN, None, lambda r, timeout: Response()).private_chat_ids(), {7})

    def test_chat_id_format_is_validated_on_load(self):
        self.secrets.write_text(f'{reminder.TOKEN_VARIABLE}={FAKE_TOKEN}\n{reminder.CHAT_VARIABLE}=abc\n')
        with self.assertRaises(ManagerError) as raised: reminder.load_secrets(self.secrets)
        self.assertIn(reminder.CHAT_VARIABLE, str(raised.exception)); self.assertNotIn('abc', str(raised.exception))


class TaskScriptTests(unittest.TestCase):
    def test_script_is_printed_not_registered(self):
        with patch.object(reminder.subprocess, 'run') as run, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(reminder.main(['--print-task-script']), 0)
        run.assert_not_called()
        script = out.getvalue()
        for needle in ('Register-ScheduledTask', '-StartWhenAvailable', "'07:00'", '-AtLogOn', '-Daily', '--send', 'careerpilot_reminder.py',
                       "ValidateSet('TEST','PRODUCTION')", 'CAREERPILOT_TOOL_ENV=$Mode', '-MultipleInstances IgnoreNew', '-RestartCount 2'):
            self.assertIn(needle, script)
        self.assertNotIn('@@', script)
        self.assertIn(str(reminder.PROJECT), script)

    def test_printing_creates_no_files(self):
        before = {p.name for p in reminder.PROJECT.iterdir()}
        with contextlib.redirect_stdout(io.StringIO()): reminder.main(['--print-task-script'])
        self.assertEqual({p.name for p in reminder.PROJECT.iterdir()}, before)


if __name__ == '__main__':
    unittest.main()
