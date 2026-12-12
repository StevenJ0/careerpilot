"""CareerPilot email intelligence, stage E: the cycle runner. No model, no email content, no new Telegram client.

--cycle [--send]: collector -> triage -> extract -> proposals, each as a subprocess of the project's .venv python (isolation + timeout),
stopping at the first stage that fails. --send is passed to the proposals stage only. --status / --preflight only read.
The runner keeps a small status file and a size-rotated log in the mail data folder. Both hold times, stage names, exit codes,
counts and an error CATEGORY: never stage output, email text, codes, tokens or secret paths (stage output is classified in memory, then dropped).
Exit codes: 0 ok (also: another cycle holds the lock), 1 configuration, 2 a stage failed, 4 unexpected, 64 usage.
"""
import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import careerpilot_mail_collector as collector
import careerpilot_mail_probe as probe
import careerpilot_reminder as reminder
import careerpilot_tool_worker as worker
from application_manager import JAKARTA, ManagerError

PROJECT = Path(__file__).resolve().parent
PYTHON = PROJECT / '.venv' / 'Scripts' / 'python.exe'
TASK_NAME, REMINDER_TASK = 'CareerPilot_MailCycle', 'CareerPilot_Reminder'
STAGE_TIMEOUT, STALE_LOCK, ALERT_AFTER, FRESH_HOURS = 600, 3600, 3, 6
STAGES = (('collector', 'careerpilot_mail_collector.py', ('--run',)), ('triage', 'careerpilot_mail_triage.py', ('--triage',)),
          ('extract', 'careerpilot_mail_extract.py', ('--extract',)), ('proposals', 'careerpilot_mail_proposals.py', ('--run',)))
ADVICE = {'AUTH_EXPIRED': 'otorisasi Gmail perlu diperbarui di komputer', 'NETWORK': 'periksa koneksi internet komputer',
          'TIMEOUT': 'tahap berjalan terlalu lama; periksa komputer dan log siklus', 'STAGE_ERROR': 'periksa log siklus di komputer'}
AUTH_WORDS = ('invalid_grant', 'otorisasi', 'belum ada token', 'token.json tidak terbaca', 'scope token berbeda')
NETWORK_WORDS = ('gaierror', 'timeouterror', 'connectionerror', 'connectionreseterror', 'connectionrefusederror', 'connectionabortederror', 'sslerror',
                 'urlerror', 'remotedisconnected', 'incompleteread', 'badstatusline', 'oserror', 'http_5', 'http_429')
DEFAULT_STATUS = {'last_success_at': None, 'consecutive_failures': 0, 'last_failed_stage': None, 'last_error_category': None, 'alert_sent': False, 'last_run_at': None}
Result = namedtuple('Result', 'code out')                     # code None = timed out


def run_command(argv, timeout):
    """Subprocess with captured output; the caller decides what (if anything) of the output may be kept."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, cwd=PROJECT,
                              shell=False, stdin=subprocess.DEVNULL, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    except subprocess.TimeoutExpired:
        return Result(None, '')
    except OSError:
        return Result(-1, '')
    return Result(done.returncode, (done.stdout or '') + (done.stderr or ''))


class Deps:
    """Everything with side effects, replaceable in tests."""
    def __init__(self, directory=None, python=PYTHON, run=run_command, now=None, clock=time.time, restrict=reminder.restrict_to_current_user,
                 telegram_factory=reminder.Telegram, secrets_file=reminder.secrets_path, logger=None, local=None):
        self.directory, self.python, self.run, self.clock, self.restrict = directory, python, run, clock, restrict
        self.now = now or (lambda: datetime.now(JAKARTA))
        self.telegram_factory, self.secrets_file, self.logger = telegram_factory, secrets_file, logger
        self.local = Path(local or os.environ.get('LOCALAPPDATA', ''))


# ---------------------------------------------------------------- pure helpers

def stage_commands(python, send):
    """The four subprocess command lines. --send reaches the proposals stage only."""
    return [(name, [str(python), '-B', str(PROJECT / script), *args, *(('--send',) if send and name == 'proposals' else ())]) for name, script, args in STAGES]


def classify(code, out):
    """Error category from the exit code and the stage output; the output itself is never kept."""
    if code is None:
        return 'TIMEOUT'
    text = out.lower()
    if any(word in text for word in AUTH_WORDS):
        return 'AUTH_EXPIRED'
    return 'NETWORK' if any(word in text for word in NETWORK_WORDS) else 'STAGE_ERROR'


def check_mode():
    """TEST or PRODUCTION from the process environment; anything else fails closed. PRODUCTION never accepts a demo folder."""
    mode = worker.operator_mode()
    if mode == 'PRODUCTION' and os.environ.get('CAREERPILOT_MAIL_DIR', '').strip():
        raise ManagerError('configuration_error', 'CAREERPILOT_MAIL_DIR tidak boleh dipakai di PRODUCTION.')
    return mode


def data_dir(deps):
    try:
        return Path(deps.directory or probe.mail_dir())
    except probe.MailError as error:
        raise ManagerError('configuration_error', f'Folder data ditolak ({error.label}).') from None


# ---------------------------------------------------------------- status file, log, lock

def load_status(base):
    try:
        data = json.loads((base / 'cycle_status.json').read_text(encoding='utf-8'))
        status = {key: data[key] for key in DEFAULT_STATUS}
        if (type(status['consecutive_failures']) is int and status['consecutive_failures'] >= 0 and type(status['alert_sent']) is bool
                and all(status[k] is None or isinstance(status[k], str) for k in ('last_success_at', 'last_failed_stage', 'last_error_category', 'last_run_at'))):
            return status
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return dict(DEFAULT_STATUS)


def save_status(base, status):
    path = base / 'cycle_status.json'
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(status), encoding='utf-8', newline='\n')
    os.replace(temporary, path)


def configure_logging(base):
    logger = logging.getLogger('careerpilot_mail_cycle')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
    handler = RotatingFileHandler(base / 'careerpilot_mail_cycle.log', maxBytes=512 * 1024, backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    logger.addHandler(handler)
    return logger


@contextmanager
def cycle_lock(path, clock, stale=STALE_LOCK):
    """Exclusive file. A lock older than `stale` seconds is taken over (its owner crashed).
    shortcut: two runners taking over the same stale lock in one instant may both run; each stage still has its own lock. Upgrade only if that ever shows in the log."""
    for _ in range(2):
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                age = clock() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age <= stale:
                raise reminder.LockBusy() from None
            path.unlink(missing_ok=True)
    else:
        raise reminder.LockBusy()
    os.close(handle)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- Telegram (the existing sender)

def notify(deps, logger, text):
    """True if sent. A failure is logged (class name only) and retried by the next cycle; never looped."""
    try:
        token, chat = reminder.load_secrets(deps.secrets_file())
        deps.telegram_factory(token, chat).send(text)
        return True
    except Exception as error:
        logger.error('telegram gagal kelas=%s', type(error).__name__)
        return False


def settle(deps, logger, base, status, mode, failure):
    """Counts consecutive failures, alerts once (>= 3, until it was delivered) and says "pulih" once after recovery."""
    now = deps.now().isoformat(timespec='seconds')
    status['last_run_at'] = now
    head = reminder.prefix(mode)
    if failure is None:
        recovered = status['alert_sent']
        status.update(last_success_at=now, consecutive_failures=0, last_failed_stage=None, last_error_category=None)
        if recovered and notify(deps, logger, f'{head}CareerPilot siklus email pulih: berjalan normal lagi.'):
            recovered = False
        status['alert_sent'] = recovered                       # a "pulih" that could not be delivered is retried on the next success
    else:
        stage, category = failure
        status.update(consecutive_failures=status['consecutive_failures'] + 1, last_failed_stage=stage, last_error_category=category)
        if status['consecutive_failures'] >= ALERT_AFTER and not status['alert_sent']:
            text = (f'{head}CareerPilot siklus email gagal {status["consecutive_failures"]} kali beruntun.\nMode: {mode}\nTahap: {stage}\nPenyebab: {category}\n'
                    f'Sukses terakhir: {status["last_success_at"] or "belum pernah"}\nSaran: {ADVICE[category]}.')
            status['alert_sent'] = notify(deps, logger, text)
    save_status(base, status)


# ---------------------------------------------------------------- commands

def cycle(deps, send):
    try:
        mode = check_mode()
        base = data_dir(deps)
        base.mkdir(parents=True, exist_ok=True)
        deps.restrict(base)                                  # before any status, log or lock file exists
    except ManagerError as error:
        print(f'Gagal: {error}')
        return 1
    logger = deps.logger or configure_logging(base)
    try:
        with cycle_lock(base / 'cycle.lock', deps.clock):
            status, failure = load_status(base), None
            logger.info('mulai mode=%s send=%s', mode, int(send))
            for name, argv in stage_commands(deps.python, send):
                started = deps.clock()
                result = deps.run(argv, STAGE_TIMEOUT)
                if result.code == 0:
                    logger.info('tahap=%s status=ok exit=0 detik=%.0f', name, deps.clock() - started)
                    continue
                failure = (name, classify(result.code, result.out))
                logger.error('tahap=%s status=gagal exit=%s kategori=%s detik=%.0f', name, 'timeout' if result.code is None else result.code, failure[1], deps.clock() - started)
                break
            settle(deps, logger, base, status, mode, failure)
            logger.info('selesai hasil=%s gagal_beruntun=%d alert=%d', 'ok' if failure is None else 'gagal', status['consecutive_failures'], int(status['alert_sent']))
    except reminder.LockBusy:
        logger.info('siklus lain sedang berjalan; keluar')
        print('Siklus lain sedang berjalan; tidak ada yang dijalankan.')
        return 0
    except Exception as error:
        logger.error('error tak terduga kelas=%s', type(error).__name__)
        print('Gagal: kesalahan tak terduga (lihat log siklus).')
        return 4
    if failure:
        print(f'Siklus gagal di tahap {failure[0]} ({failure[1]}).')
        return 2
    print('Siklus selesai: semua tahap berhasil.' + (' (proposals dikirim)' if send else ' (proposals dry-run)'))
    return 0


def show_status(deps):
    try:
        mode = check_mode()
        status = load_status(data_dir(deps))
    except ManagerError as error:
        print(f'Gagal: {error}')
        return 1
    print(f'mode: {mode}')
    print(f'sukses terakhir: {status["last_success_at"] or "belum pernah"}')
    print(f'gagal beruntun: {status["consecutive_failures"]}')
    print(f'tahap gagal terakhir: {status["last_failed_stage"] or "-"} ({status["last_error_category"] or "-"})')
    print(f'alert terkirim: {"ya" if status["alert_sent"] else "tidak"}')
    return 0


# ---------------------------------------------------------------- preflight (reads only; sends nothing)

def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_text(path):
    try:
        return Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None


def check_gmail(deps, mode):
    result = deps.run([str(deps.python), '-B', str(PROJECT / 'careerpilot_mail_probe.py'), '--status'], 90)
    if result.code == 0:
        return 'PASS', 'token Gmail ada, scope gmail.readonly, refresh berhasil'
    return 'FAIL', f'probe --status gagal ({classify(result.code, result.out)})'


def check_folder(deps, base):
    if not base.is_dir():
        return 'FAIL', 'folder data tidak ada'
    user = os.environ.get('USERNAME', '').lower()
    out = deps.run(['icacls', str(base)], 30)
    text = out.out.replace(str(base), '')
    principals = [line.split(':(')[0].strip().lower() for line in text.splitlines() if ':(' in line]
    if out.code == 0 and user and principals and all(p == user or p.endswith('\\' + user) for p in principals):
        return 'PASS', 'folder data ada, hanya pengguna saat ini yang punya akses'
    return 'FAIL', 'hak akses folder data tidak terbatas ke pengguna saat ini'


def check_collector(deps, base, mode):
    probe_deps = probe.Deps(directory=base)
    try:
        state, queue = collector.load_state(probe_deps), collector.load_queue(probe_deps)
    except probe.MailError as error:
        return 'FAIL', f'state/antrean collector bermasalah ({error.label})'
    test_proposals = 0
    for line in (read_text(base / 'proposals.jsonl') or '').splitlines():
        try:
            test_proposals += json.loads(line).get('mode') == 'TEST'
        except (ValueError, AttributeError):
            pass
    if mode == 'PRODUCTION' and (queue or test_proposals):
        return 'WARN', f'PRODUCTION tetapi folder berisi data lama/uji (antrean={len(queue)}, usulan TEST={test_proposals})'
    return 'PASS', f'state ada, antrean={len(queue)}, gagal beruntun collector={state["failures"]}'


def check_plugin(deps):
    installed = deps.local / 'hermes' / 'profiles' / 'careerpilot' / 'plugins' / 'careerpilot' / '__init__.py'
    try:
        same = sha256(installed) == sha256(PROJECT / 'hermes_plugin' / '__init__.py')
    except OSError:
        return 'FAIL', 'plugin di profil Hermes tidak terbaca'
    return ('PASS', 'SHA-256 plugin profil sama dengan proyek') if same else ('FAIL', 'SHA-256 plugin profil BERBEDA dari proyek (salin ulang)')


def check_gateway(deps, mode):
    seen = []
    for name in ('Hermes_Gateway.vbs', 'Hermes_Gateway.cmd'):
        text = read_text(deps.local / 'hermes' / 'gateway-service' / name)
        found = re.findall(r'CAREERPILOT_TOOL_ENV["\s)]*=\s*"?([A-Za-z]+)', text or '')
        seen.append(found[-1].upper() if found else None)
    if all(value == mode for value in seen):
        return 'PASS', f'Hermes_Gateway.vbs dan .cmd memakai CAREERPILOT_TOOL_ENV={mode}'
    return 'FAIL', f'CAREERPILOT_TOOL_ENV di gateway (.vbs={seen[0] or "tidak ada"}, .cmd={seen[1] or "tidak ada"}) tidak sama dengan mode {mode}'


def check_soul(deps, mode):
    text = read_text(deps.local / 'hermes' / 'profiles' / 'careerpilot' / 'SOUL.md')
    line = next((l for l in (text or '').splitlines() if l.startswith('Current operating mode:')), None)
    if line is None:
        return 'FAIL', 'SOUL.md: baris "Current operating mode:" tidak ditemukan'
    labelled_test = '[TEST]' in line
    if labelled_test == (mode == 'TEST'):
        return 'PASS', f'label mode di SOUL.md konsisten dengan {mode}'
    return 'FAIL', f'label mode di SOUL.md ({"[TEST]" if labelled_test else "bukan [TEST]"}) tidak sesuai mode {mode}'


def task_info(deps, name):
    script = (f"$t = Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue; if (-not $t) {{ 'NONE' }} else "
              "{ $i = $t | Get-ScheduledTaskInfo; \"$($i.LastTaskResult)\" }")
    out = deps.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script], 60)
    return out.out.strip().splitlines()[-1].strip() if out.code == 0 and out.out.strip() else None


def check_tasks(deps):
    results = []
    cycle_result = task_info(deps, TASK_NAME)
    if cycle_result is None:
        results.append(('WARN', f'status tugas {TASK_NAME} tidak terbaca'))
    elif cycle_result == 'NONE':
        results.append(('FAIL', f'tugas {TASK_NAME} belum terdaftar'))
    elif cycle_result == '0':
        results.append(('PASS', f'tugas {TASK_NAME} terdaftar, run terakhir berhasil (0)'))
    elif cycle_result == '267011':
        results.append(('WARN', f'tugas {TASK_NAME} terdaftar tetapi belum pernah berjalan'))
    else:
        results.append(('FAIL', f'tugas {TASK_NAME} terdaftar, hasil run terakhir {cycle_result}'))
    reminder_result = task_info(deps, REMINDER_TASK)
    results.append(('PASS', f'tugas {REMINDER_TASK} terdaftar') if reminder_result not in (None, 'NONE') else
                   ('FAIL', f'tugas {REMINDER_TASK} tidak terdaftar') if reminder_result == 'NONE' else ('WARN', f'status tugas {REMINDER_TASK} tidak terbaca'))
    return results


def check_fresh(deps, base):
    last = load_status(base)['last_success_at']
    try:
        age = deps.now() - datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return 'WARN', 'belum ada siklus yang sukses'
    return ('PASS', f'sukses terakhir {age.total_seconds() / 3600:.1f} jam lalu') if age < timedelta(hours=FRESH_HOURS) else \
        ('WARN', f'sukses terakhir {age.total_seconds() / 3600:.1f} jam lalu (> {FRESH_HOURS} jam)')


def check_hermes(deps):
    exe = deps.local / 'hermes' / 'bin' / 'hermes.exe'
    if not exe.is_file():
        return [('WARN', 'hermes.exe tidak ditemukan; toggle profil tidak dicek')]
    toggle = deps.run([str(exe), '-p', 'careerpilot', 'config', 'get', 'auxiliary.background_review.enabled'], 60)
    curator = deps.run([str(exe), '-p', 'careerpilot', 'curator', 'status'], 60)
    return [('PASS', 'auxiliary.background_review.enabled = false') if toggle.code == 0 and toggle.out.strip().lower() == 'false' else
            ('FAIL', 'auxiliary.background_review.enabled bukan false (review/nudge otomatis masih aktif)'),
            ('PASS', 'skill job-application-tracking terkunci') if curator.code == 0 and re.search(r'locked \(\d+\):[^\n]*\bjob-application-tracking\b', curator.out) else
            ('FAIL', 'skill job-application-tracking tidak terkunci')]


def preflight(deps):
    try:
        mode = check_mode()
    except ManagerError as error:
        print(f'FAIL mode: {error}')
        print('BELUM SIAP: 1 FAIL')
        return 1
    results = [('mode', ('PASS', f'mode {mode}' + (', CAREERPILOT_MAIL_DIR tidak dipakai' if mode == 'PRODUCTION' else '')))]
    try:
        base = data_dir(deps)
    except ManagerError as error:
        results.append(('folder data', ('FAIL', str(error))))
        base = None
    if base is not None:
        results += [('Gmail', check_gmail(deps, mode)), ('folder data', check_folder(deps, base)), ('collector', check_collector(deps, base, mode))]
    results += [('plugin', check_plugin(deps)), ('gateway', check_gateway(deps, mode)), ('SOUL.md', check_soul(deps, mode))]
    results += [('jadwal', r) for r in check_tasks(deps)]
    if base is not None:
        results.append(('siklus', check_fresh(deps, base)))
    results += [('hermes', r) for r in check_hermes(deps)]
    for name, (level, detail) in results:
        print(f'{level} {name}: {detail}')
    failures = sum(level == 'FAIL' for _, (level, _) in results)
    print('SIAP' if not failures else f'BELUM SIAP: {failures} FAIL')
    return 1 if failures else 0


# ---------------------------------------------------------------- CLI

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'{self.prog}: error: {message}', file=sys.stderr)
        raise SystemExit(64)


def main(argv=None, deps=None):
    parser = Parser(description='CareerPilot email cycle runner (tahap E): collector, triage, extract, proposals.')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--cycle', action='store_true', help='jalankan keempat tahap; berhenti di tahap pertama yang gagal')
    group.add_argument('--status', action='store_true', help='status siklus (tanpa rahasia)')
    group.add_argument('--preflight', action='store_true', help='cek kesiapan (hanya membaca; tidak mengirim apa pun)')
    parser.add_argument('--send', action='store_true', help='dengan --cycle: tahap proposals mengirim ke Telegram (default dry-run)')
    args = parser.parse_args(argv)
    if args.send and not args.cycle:
        parser.error('--send hanya untuk --cycle')
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    deps = deps or Deps()
    if args.cycle:
        return cycle(deps, args.send)
    return show_status(deps) if args.status else preflight(deps)


if __name__ == '__main__':
    raise SystemExit(main())
