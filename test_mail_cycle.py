"""Offline tests for stage E (careerpilot_mail_cycle + register_mail_cycle_task.ps1): fake subprocesses, fake Telegram, temp folders."""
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

import careerpilot_mail_cycle as cycle
import careerpilot_reminder as reminder
from application_manager import JAKARTA

START = datetime(2026, 12, 9, 8, 0, tzinfo=JAKARTA)
SECRET_WORDS = ('SUBJEK-RAHASIA', 'rina.secret', 'ya29.TOKENRAHASIA', 'KODE-K7M2', 'EVIDENCE-RAHASIA')
SECRET_OUT = 'Gagal: invalid_grant SUBJEK-RAHASIA rina.secret@jobs.example.invalid ya29.TOKENRAHASIA KODE-K7M2 EVIDENCE-RAHASIA'
OK = cycle.Result(0, 'baru=0 duplikat_dilewati=0 gagal=0')
PS1 = Path(cycle.__file__).with_name('register_mail_cycle_task.ps1')


class FakeTelegram:
    def __init__(self): self.sent, self.fail = [], False
    def factory(self, token, chat):
        outer = self
        class Sender:
            def send(self, text):
                if outer.fail: raise reminder.TelegramError('http', 500)
                outer.sent.append(text)
        return Sender()


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / 'careerpilot-mail'
        self.env = patch.dict(os.environ, {'CAREERPILOT_TOOL_ENV': 'TEST', 'CAREERPILOT_MAIL_DIR': ''}); self.env.start(); self.addCleanup(self.env.stop)
        patch.object(reminder, 'load_secrets', return_value=('T', '1')).start(); self.addCleanup(patch.stopall)
        self.addCleanup(self.close_log)
        self.results, self.calls, self.telegram, self.now, self.clock_value = {}, [], FakeTelegram(), START, 1_000_000.0
        self.restrict = Mock()

    def close_log(self):
        import logging
        for handler in list(logging.getLogger('careerpilot_mail_cycle').handlers):
            handler.close(); logging.getLogger('careerpilot_mail_cycle').removeHandler(handler)

    def run_fake(self, argv, timeout):
        name = Path(argv[2]).stem.replace('careerpilot_mail_', '')
        self.calls.append((name, list(argv[3:]), timeout))
        return self.results.get(name, OK)

    def deps(self, **over):
        args = dict(directory=self.base, python='PY', run=self.run_fake, now=lambda: self.now, clock=lambda: self.clock_value, restrict=self.restrict,
                    telegram_factory=self.telegram.factory, secrets_file=lambda: 'unused')
        return cycle.Deps(**{**args, **over})

    def go(self, *argv, **over):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cycle.main(list(argv), self.deps(**over))
        self.output = out.getvalue() + err.getvalue()
        return code

    def status(self): return json.loads((self.base / 'cycle_status.json').read_text(encoding='utf-8'))
    def log(self): return (self.base / 'careerpilot_mail_cycle.log').read_text(encoding='utf-8')
    def breaks(self, stage='collector', out='boom', code=1): self.results[stage] = cycle.Result(code, out)
    def cycle_n(self, n):
        for _ in range(n): self.go('--cycle'); self.now += timedelta(hours=3)


class StageTests(Case):
    def test_four_stages_run_in_order_in_a_subprocess_with_a_timeout(self):
        self.assertEqual(self.go('--cycle'), 0)
        self.assertEqual([c[0] for c in self.calls], ['collector', 'triage', 'extract', 'proposals'])
        self.assertEqual([c[1] for c in self.calls], [['--run'], ['--triage'], ['--extract'], ['--run']])
        self.assertEqual({c[2] for c in self.calls}, {600})
        self.assertEqual(self.status()['last_success_at'], START.isoformat(timespec='seconds')); self.assertEqual(self.status()['consecutive_failures'], 0)

    def test_stops_at_the_first_failure(self):
        for stage, ran in (('collector', 1), ('triage', 2), ('extract', 3), ('proposals', 4)):
            self.calls.clear(); self.results = {stage: cycle.Result(3, 'x')}
            self.assertEqual(self.go('--cycle'), 2, stage); self.assertEqual(len(self.calls), ran, stage)
            self.assertEqual(self.status()['last_failed_stage'], stage)

    def test_send_goes_to_the_proposals_stage_only(self):
        self.go('--cycle', '--send')
        self.assertEqual({c[0]: c[1] for c in self.calls}, {'collector': ['--run'], 'triage': ['--triage'], 'extract': ['--extract'], 'proposals': ['--run', '--send']})
        self.calls.clear(); self.go('--cycle')
        self.assertNotIn('--send', [a for c in self.calls for a in c[1]])

    def test_send_without_cycle_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            cycle.main(['--status', '--send'], self.deps())
        self.assertEqual(caught.exception.code, 64)

    def test_a_timeout_is_a_failure_of_that_stage(self):
        self.results['triage'] = cycle.Result(None, '')
        self.assertEqual(self.go('--cycle'), 2); self.assertEqual(len(self.calls), 2)
        self.assertEqual((self.status()['last_failed_stage'], self.status()['last_error_category']), ('triage', 'TIMEOUT')); self.assertIn('exit=timeout', self.log())

    def test_run_command_really_times_out_and_does_not_hang(self):
        self.assertEqual(cycle.run_command([sys.executable, '-c', 'import time; time.sleep(30)'], 1), cycle.Result(None, ''))
        self.assertEqual(cycle.run_command([sys.executable, '-c', 'print("hai")'], 30), cycle.Result(0, 'hai\n'))
        self.assertEqual(cycle.run_command(['perintah-yang-tidak-ada-xyz'], 5).code, -1)

    def test_error_categories(self):
        cases = {'Gagal: Otorisasi tidak berlaku lagi (invalid_grant). Jalankan --authorize ulang.': 'AUTH_EXPIRED', 'Gagal: gaierror': 'NETWORK', 'Gagal: http_503': 'NETWORK',
                 'Gagal: state.json rusak': 'STAGE_ERROR', '': 'STAGE_ERROR'}
        for out, category in cases.items(): self.assertEqual(cycle.classify(1, out), category, out)
        self.assertEqual(cycle.classify(None, 'invalid_grant'), 'TIMEOUT')


class AlertTests(Case):
    def test_exactly_three_in_a_row_send_exactly_one_alert(self):
        self.breaks(out='Gagal: invalid_grant')
        self.cycle_n(2); self.assertEqual(self.telegram.sent, []); self.assertEqual(self.status()['consecutive_failures'], 2)
        self.cycle_n(1); self.assertEqual(len(self.telegram.sent), 1); self.assertTrue(self.status()['alert_sent'])
        self.cycle_n(3); self.assertEqual(len(self.telegram.sent), 1); self.assertEqual(self.status()['consecutive_failures'], 6)

    def test_alert_text(self):
        self.breaks(out='Gagal: invalid_grant'); self.cycle_n(3)
        [text] = self.telegram.sent
        for part in ('[TEST]', 'Mode: TEST', 'Tahap: collector', 'Penyebab: AUTH_EXPIRED', 'Sukses terakhir: belum pernah', 'otorisasi Gmail perlu diperbarui di komputer'):
            self.assertIn(part, text)
        self.results = {}; self.go('--cycle'); self.breaks(out='x'); self.cycle_n(3)
        self.assertIn('Sukses terakhir: 2026-12-09T', self.telegram.sent[-1] if len(self.telegram.sent) > 1 else '')

    def test_a_success_after_two_failures_sends_nothing(self):
        self.breaks(); self.cycle_n(2); self.results = {}; self.go('--cycle')
        self.assertEqual(self.telegram.sent, []); self.assertEqual(self.status()['consecutive_failures'], 0)

    def test_recovery_message_once_and_the_counter_resets(self):
        self.breaks(); self.cycle_n(3); self.results = {}
        self.go('--cycle')
        self.assertEqual(len(self.telegram.sent), 2); self.assertIn('pulih', self.telegram.sent[1])
        self.assertEqual((self.status()['consecutive_failures'], self.status()['alert_sent']), (0, False))
        self.go('--cycle'); self.assertEqual(len(self.telegram.sent), 2)
        self.breaks(); self.cycle_n(3); self.assertEqual(len(self.telegram.sent), 3)                 # a new streak can alert again

    def test_a_failed_alert_is_retried_on_the_next_cycle_and_never_looped(self):
        self.breaks(); self.telegram.fail = True; self.cycle_n(3)
        self.assertFalse(self.status()['alert_sent']); self.assertIn('telegram gagal kelas=TelegramError', self.log())
        self.telegram.fail = False; self.cycle_n(1)
        self.assertEqual(len(self.telegram.sent), 1); self.assertTrue(self.status()['alert_sent']); self.cycle_n(1); self.assertEqual(len(self.telegram.sent), 1)

    def test_a_failed_recovery_message_is_retried_on_the_next_success(self):
        self.breaks(); self.cycle_n(3); self.results = {}; self.telegram.fail = True
        self.go('--cycle'); self.assertTrue(self.status()['alert_sent']); self.assertEqual(self.status()['consecutive_failures'], 0)
        self.telegram.fail = False; self.go('--cycle')
        self.assertEqual(len(self.telegram.sent), 2); self.assertIn('pulih', self.telegram.sent[1]); self.assertFalse(self.status()['alert_sent'])

    def test_missing_telegram_secrets_do_not_break_the_cycle(self):
        reminder.load_secrets.side_effect = reminder.ManagerError('configuration_error', 'x')
        self.breaks(); self.cycle_n(3)
        self.assertEqual(self.status()['consecutive_failures'], 3); self.assertFalse(self.status()['alert_sent'])


class SafetyTests(Case):
    def test_no_stage_output_reaches_the_log_status_alert_or_terminal(self):
        self.breaks(out=SECRET_OUT); self.cycle_n(3)
        self.results = {}; self.results['triage'] = cycle.Result(0, SECRET_OUT); self.go('--cycle'); self.go('--status')
        everything = self.log() + (self.base / 'cycle_status.json').read_text() + ''.join(self.telegram.sent) + self.output
        for word in SECRET_WORDS: self.assertNotIn(word, everything, word)
        self.assertNotIn('rina', everything.lower())

    def test_log_lines_hold_only_the_allowed_fields(self):
        self.breaks('extract', SECRET_OUT); self.go('--cycle')
        for line in self.log().splitlines():
            self.assertRegex(line, r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (mulai mode=TEST send=0|tahap=\w+ status=(ok|gagal) exit=\S+( kategori=[A-Z_]+)? detik=\d+|selesai hasil=(ok|gagal) gagal_beruntun=\d+ alert=[01])$')

    def test_log_rotates_by_size(self):
        self.base.mkdir(parents=True)
        handler = cycle.configure_logging(self.base).handlers[0]
        self.assertEqual((handler.maxBytes, handler.backupCount), (512 * 1024, 3))
        self.assertEqual(handler.baseFilename, str(self.base / 'careerpilot_mail_cycle.log'))

    def test_the_folder_is_restricted_before_files_are_written(self):
        order = []
        self.restrict.side_effect = lambda path: order.append(('restrict', list(path.iterdir()) if path.exists() else None))
        self.go('--cycle')
        self.assertEqual(order, [('restrict', [])]); self.restrict.assert_called_once_with(self.base)

    def test_status_file_is_written_atomically(self):
        with patch.object(cycle.os, 'replace', wraps=os.replace) as replace:
            self.go('--cycle')
        self.assertTrue(any(str(c.args[1]).endswith('cycle_status.json') for c in replace.call_args_list))
        self.assertFalse(list(self.base.glob('*.tmp')))

    def test_a_damaged_status_file_starts_from_zero(self):
        self.base.mkdir(parents=True); (self.base / 'cycle_status.json').write_text('{kaput', encoding='utf-8')
        self.assertEqual(self.go('--cycle'), 0); self.assertEqual(self.status()['consecutive_failures'], 0)

    def test_status_command_prints_the_fields_and_nothing_secret(self):
        self.breaks(out=SECRET_OUT); self.cycle_n(3); self.assertEqual(self.go('--status'), 0)
        for part in ('mode: TEST', 'sukses terakhir: belum pernah', 'gagal beruntun: 3', 'tahap gagal terakhir: collector (AUTH_EXPIRED)', 'alert terkirim: ya'):
            self.assertIn(part, self.output)
        self.assertEqual(len(self.calls), 3)                                           # --status runs no stage

    def test_unexpected_error_is_exit_4_without_details(self):
        self.go('--cycle', run=Mock(side_effect=RuntimeError(SECRET_OUT)))
        self.assertEqual(self.go('--cycle', run=Mock(side_effect=RuntimeError(SECRET_OUT))), 4)
        for word in SECRET_WORDS: self.assertNotIn(word, self.log() + self.output)
        self.assertFalse((self.base / 'cycle.lock').exists())


class LockTests(Case):
    def test_a_held_lock_means_a_quiet_exit_and_no_stage(self):
        self.base.mkdir(parents=True); lock = self.base / 'cycle.lock'; lock.write_text('0')
        os.utime(lock, (self.clock_value - 60, self.clock_value - 60))
        self.assertEqual(self.go('--cycle'), 0); self.assertEqual(self.calls, []); self.assertTrue(lock.exists())
        self.assertFalse((self.base / 'cycle_status.json').exists())

    def test_a_stale_lock_is_taken_over(self):
        self.base.mkdir(parents=True); lock = self.base / 'cycle.lock'; lock.write_text('0')
        for age, ran in ((3599, 0), (3601, 4)):
            self.calls.clear(); lock.write_text('0'); os.utime(lock, (self.clock_value - age, self.clock_value - age))
            self.assertEqual(self.go('--cycle'), 0); self.assertEqual(len(self.calls), ran, age)

    def test_the_lock_is_released_after_success_and_after_failure(self):
        self.go('--cycle'); self.assertFalse((self.base / 'cycle.lock').exists())
        self.breaks(); self.go('--cycle'); self.assertFalse((self.base / 'cycle.lock').exists())

    def test_two_cycles_never_overlap(self):
        inner, inner_calls = [], []
        def run(argv, timeout):
            if not inner: inner.append(cycle.cycle(self.deps(run=lambda *a: inner_calls.append(a) or OK), False))     # arrives while the first holds the lock
            return OK
        self.assertEqual(self.go('--cycle', run=run), 0)
        self.assertEqual((inner, inner_calls), ([0], []))


class ModeTests(Case):
    def test_missing_or_unknown_mode_fails_closed_and_touches_nothing(self):
        for value in (None, '', '  ', 'STAGING', 'PROD'):
            with self.subTest(value=value):
                env = {k: v for k, v in os.environ.items() if k != 'CAREERPILOT_TOOL_ENV'}
                if value is not None: env['CAREERPILOT_TOOL_ENV'] = value
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(self.go('--cycle', '--send'), 1)
                self.assertEqual(self.calls, []); self.assertEqual(self.telegram.sent, []); self.assertFalse(self.base.exists()); self.restrict.assert_not_called()

    def test_production_refuses_a_mail_dir_override(self):
        with patch.dict(os.environ, {'CAREERPILOT_TOOL_ENV': 'PRODUCTION', 'CAREERPILOT_MAIL_DIR': str(Path(self.tmp.name) / 'demo-x')}):
            for command in ('--cycle', '--status', '--preflight'):
                self.assertEqual(self.go(command), 1, command)
        self.assertEqual(self.calls, []); self.assertFalse(self.base.exists())

    def test_test_mode_with_a_non_demo_mail_dir_is_refused_by_the_existing_rule(self):
        with patch.dict(os.environ, {'CAREERPILOT_MAIL_DIR': str(Path(self.tmp.name) / 'bukan')}):
            self.assertEqual(self.go('--cycle', directory=None), 1)
        self.assertEqual(self.calls, [])

    def test_production_mode_alert_has_no_test_prefix(self):
        with patch.dict(os.environ, {'CAREERPILOT_TOOL_ENV': 'production'}):
            self.breaks(); self.cycle_n(3)
        self.assertTrue(self.telegram.sent[0].startswith('CareerPilot siklus email gagal 3 kali beruntun.\nMode: PRODUCTION'))


class SchedulerScriptTests(unittest.TestCase):
    @staticmethod
    def powershell(command):
        return subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', command], capture_output=True, text=True, timeout=120).stdout.strip()

    def test_script_parses_without_running(self):
        out = self.powershell(f"$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('{PS1}',[ref]$t,[ref]$e); $e.Count")
        self.assertEqual(out, '0')

    def test_send_is_added_only_for_production(self):
        text = PS1.read_text(encoding='utf-8')
        function = re.search(r'function Get-CycleArguments.*?\n}\n', text, re.S).group(0)         # only this function is run, never the registration
        self.assertEqual(self.powershell(function + " Get-CycleArguments 'TEST'"), '--cycle')
        self.assertEqual(self.powershell(function + " Get-CycleArguments 'PRODUCTION'"), '--cycle --send')
        self.assertEqual(self.powershell(function + " Get-CycleArguments 'lain'"), '--cycle')

    def test_task_settings_follow_the_owner_decisions(self):
        text = PS1.read_text(encoding='utf-8')
        for part in ("'CareerPilot_MailCycle'", "[ValidateSet('TEST','PRODUCTION')][string]$Mode = 'TEST'", '[switch]$Unregister', "-At '07:00'", '-Hours 3', '-Hours 15',
                     '-StartWhenAvailable', '-AllowStartIfOnBatteries', '-DontStopIfGoingOnBatteries', '-MultipleInstances IgnoreNew', '-Minutes 30', '-Hidden',
                     '-LogonType Interactive', '-Force', 'CAREERPILOT_TOOL_ENV', 'Unregister-ScheduledTask'):
            self.assertIn(part, text)
        self.assertEqual(text.count("'--cycle --send'"), 1)                                           # the only place --send is chosen
        self.assertNotIn('Start-ScheduledTask', text)

    def test_stage_commands_builder(self):
        plain, sending = cycle.stage_commands('PY', False), cycle.stage_commands('PY', True)
        self.assertEqual([n for n, _ in plain], ['collector', 'triage', 'extract', 'proposals'])
        self.assertEqual([a for n, argv in sending for a in argv if a == '--send'], ['--send']); self.assertEqual(sending[-1][1][-1], '--send')
        self.assertNotIn('--send', [a for _, argv in plain for a in argv])


class PreflightCase(Case):
    """A complete fake machine: Hermes folders, plugin copy, gateway files, SOUL.md, data folder, and a command table."""
    def setUp(self):
        super().setUp()
        self.local = Path(self.tmp.name) / 'local'
        hermes = self.local / 'hermes'
        (hermes / 'gateway-service').mkdir(parents=True); (hermes / 'bin').mkdir(); (hermes / 'bin' / 'hermes.exe').write_bytes(b'x')
        plugin = hermes / 'profiles' / 'careerpilot' / 'plugins' / 'careerpilot'; plugin.mkdir(parents=True)
        (plugin / '__init__.py').write_bytes((Path(cycle.PROJECT) / 'hermes_plugin' / '__init__.py').read_bytes())
        (hermes / 'gateway-service' / 'Hermes_Gateway.vbs').write_text('env.Item("CAREERPILOT_TOOL_ENV") = "TEST"\n')
        (hermes / 'gateway-service' / 'Hermes_Gateway.cmd').write_text('set "CAREERPILOT_TOOL_ENV=TEST"\n')
        (hermes / 'profiles' / 'careerpilot' / 'SOUL.md').write_text('x\nCurrent operating mode: [TEST] fiktif\n')
        self.base.mkdir(parents=True)
        (self.base / 'state.json').write_text(json.dumps({'cursor_ms': 0, 'processed': [], 'last_run_ms': None, 'failures': 0}))
        (self.base / 'cycle_status.json').write_text(json.dumps({**cycle.DEFAULT_STATUS, 'last_success_at': (START - timedelta(hours=1)).isoformat(timespec='seconds')}))
        user = os.environ.get('USERNAME', 'pemilik')
        self.table = {'probe': cycle.Result(0, 'token: ada'), 'icacls': cycle.Result(0, f'{self.base} LAPTOP\\{user}:(OI)(CI)(F)\n\nSuccessfully processed 1 files'),
                      'task_cycle': cycle.Result(0, '0'), 'task_reminder': cycle.Result(0, '0'), 'toggle': cycle.Result(0, 'false\n'),
                      'curator': cycle.Result(0, 'locked (1): job-application-tracking  (the agent cannot change these)')}

    def command(self, argv, timeout):
        text = ' '.join(map(str, argv))
        if 'careerpilot_mail_probe' in text: return self.table['probe']
        if argv[0] == 'icacls': return self.table['icacls']
        if argv[0] == 'powershell': return self.table['task_cycle' if 'CareerPilot_MailCycle' in text else 'task_reminder']
        if 'curator' in text: return self.table['curator']
        return self.table['toggle']

    def preflight(self, **over):
        code = self.go('--preflight', run=self.command, local=self.local, **over)
        return code, self.output

    def only(self, level, key):
        return [l for l in self.output.splitlines() if l.startswith(level + ' ') and key in l]


class PreflightTests(PreflightCase):
    def test_everything_fine_is_siap(self):
        code, out = self.preflight()
        self.assertEqual((code, out.strip().splitlines()[-1]), (0, 'SIAP')); self.assertNotIn('FAIL', out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith('PASS')]), 12)

    def test_each_check_can_fail(self):
        user = os.environ.get('USERNAME', 'pemilik')
        cases = {
            'Gmail': lambda s: s.table.update(probe=cycle.Result(1, 'Gagal: invalid_grant')),
            'folder data': lambda s: s.table.update(icacls=cycle.Result(0, f'{s.base} BUILTIN\\Users:(OI)(CI)(RX)\n LAPTOP\\{user}:(OI)(CI)(F)')),
            'collector': lambda s: (s.base / 'state.json').unlink(),
            'plugin': lambda s: (s.local / 'hermes/profiles/careerpilot/plugins/careerpilot/__init__.py').write_text('beda'),
            'gateway': lambda s: (s.local / 'hermes/gateway-service/Hermes_Gateway.cmd').write_text('set "CAREERPILOT_TOOL_ENV=PRODUCTION"\n'),
            'SOUL.md': lambda s: (s.local / 'hermes/profiles/careerpilot/SOUL.md').write_text('Current operating mode: tanpa label\n'),
            'jadwal': lambda s: s.table.update(task_cycle=cycle.Result(0, 'NONE')),
            'hermes': lambda s: s.table.update(toggle=cycle.Result(0, 'true')),
        }
        for key, mutate in cases.items():
            with self.subTest(key=key):
                self.setUp(); mutate(self)
                code, out = self.preflight()
                self.assertEqual(code, 1, out); self.assertTrue(self.only('FAIL', key), out); self.assertIn('BELUM SIAP: 1 FAIL', out)

    def test_more_fail_paths(self):
        for name, mutate, key in (('reminder task', lambda s: s.table.update(task_reminder=cycle.Result(0, 'NONE')), 'CareerPilot_Reminder'),
                                  ('last result', lambda s: s.table.update(task_cycle=cycle.Result(0, '2')), 'hasil run terakhir 2'),
                                  ('not locked', lambda s: s.table.update(curator=cycle.Result(0, 'locked (0): -')), 'terkunci'),
                                  ('vbs mismatch', lambda s: (s.local / 'hermes/gateway-service/Hermes_Gateway.vbs').write_text('kosong'), 'gateway'),
                                  ('no soul', lambda s: (s.local / 'hermes/profiles/careerpilot/SOUL.md').unlink(), 'Current operating mode'),
                                  ('no plugin', lambda s: (s.local / 'hermes/profiles/careerpilot/plugins/careerpilot/__init__.py').unlink(), 'plugin'),
                                  ('open acl', lambda s: s.table.update(icacls=cycle.Result(0, f'{s.base} Everyone:(F)')), 'hak akses')):
            with self.subTest(name):
                self.setUp(); mutate(self); code, out = self.preflight()
                self.assertEqual(code, 1); self.assertIn(key, out)

    def test_warnings_do_not_block(self):
        self.setUp(); (self.local / 'hermes/bin/hermes.exe').unlink()
        code, out = self.preflight(); self.assertEqual(code, 0); self.assertTrue(self.only('WARN', 'hermes.exe'))
        self.setUp(); self.table['task_cycle'] = cycle.Result(0, '267011')
        code, out = self.preflight(); self.assertEqual(code, 0); self.assertTrue(self.only('WARN', 'belum pernah berjalan'))
        self.setUp(); (self.base / 'cycle_status.json').write_text(json.dumps({**cycle.DEFAULT_STATUS, 'last_success_at': (START - timedelta(hours=7)).isoformat()}))
        code, out = self.preflight(); self.assertEqual(code, 0); self.assertTrue(self.only('WARN', 'siklus'))
        self.setUp(); (self.base / 'cycle_status.json').unlink()
        code, out = self.preflight(); self.assertEqual(code, 0); self.assertTrue(self.only('WARN', 'belum ada siklus'))

    def test_production_with_old_or_test_data_warns(self):
        self.setUp()
        (self.base / 'queue.jsonl').write_text(json.dumps({'message_id': 'a', 'internal_date_ms': 1}) + '\n')
        (self.local / 'hermes/gateway-service/Hermes_Gateway.cmd').write_text('set "CAREERPILOT_TOOL_ENV=PRODUCTION"\n')
        (self.local / 'hermes/gateway-service/Hermes_Gateway.vbs').write_text('env.Item("CAREERPILOT_TOOL_ENV") = "PRODUCTION"\n')
        (self.local / 'hermes/profiles/careerpilot/SOUL.md').write_text('Current operating mode: PRODUCTION nyata\n')
        with patch.dict(os.environ, {'CAREERPILOT_TOOL_ENV': 'PRODUCTION'}):
            code, out = self.preflight()
        self.assertEqual(code, 0, out); self.assertTrue(self.only('WARN', 'data lama/uji')); self.assertNotIn('FAIL', out)

    def test_preflight_sends_nothing_and_writes_nothing(self):
        before = {p: p.read_bytes() for p in self.base.iterdir()}
        self.preflight()
        self.assertEqual(self.telegram.sent, []); self.assertEqual({p: p.read_bytes() for p in self.base.iterdir()}, before)
        self.restrict.assert_not_called()
        self.assertFalse((self.base / 'careerpilot_mail_cycle.log').exists())

    def test_preflight_output_has_no_secrets(self):
        self.table['probe'] = cycle.Result(1, SECRET_OUT); self.table['toggle'] = cycle.Result(0, SECRET_OUT)
        code, out = self.preflight()
        for word in SECRET_WORDS: self.assertNotIn(word, out)
        self.assertIn('AUTH_EXPIRED', out)

    def test_bad_mode_is_a_single_fail(self):
        with patch.dict(os.environ, {'CAREERPILOT_TOOL_ENV': 'XYZ'}):
            code, out = self.preflight()
        self.assertEqual(code, 1); self.assertTrue(out.strip().endswith('BELUM SIAP: 1 FAIL'))


if __name__ == '__main__':
    unittest.main()
