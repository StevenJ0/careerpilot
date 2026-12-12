"""Deterministic Telegram reminders for CareerPilot (no AI model involved).

One run reads the sheet (read-only), applies fixed rules to the status/date pairs and sends at most
one summary message. Default is --dry-run: print what WOULD be sent. --send actually sends.
Design: DESAIN_REMINDER.md. Fail-closed like the worker: CAREERPILOT_TOOL_ENV (process env) and the
pinned spreadsheet hashes are checked by the worker's own functions before any client is built.

Secrets (bot token, chat id) live only in a file outside the project and outside the Hermes
profile; this module never prints, logs or stores them anywhere else.
Exit codes: 0 ok (including "nothing to send"), 1 configuration, 2 Google Sheets, 3 Telegram,
4 unexpected, 64 usage.
"""
import argparse
import getpass
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import namedtuple
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from dotenv import dotenv_values

import careerpilot_tool_worker as worker
from application_manager import ApplicationManager, CLOSED_STATUSES, JAKARTA, ManagerError, normalize

PROJECT = Path(__file__).resolve().parent
SECRETS_VARIABLE = 'CAREERPILOT_REMINDER_SECRETS'
TOKEN_VARIABLE = 'CAREERPILOT_REMINDER_BOT_TOKEN'
CHAT_VARIABLE = 'CAREERPILOT_REMINDER_CHAT_ID'
Paths = namedtuple('Paths', 'sent lock state log')
DEFAULT_PATHS = Paths(*(PROJECT / name for name in (
    '.careerpilot-reminder-sent.jsonl', '.careerpilot-reminder.lock',
    '.careerpilot-reminder-state.json', '.careerpilot-reminder.log')))

# Days before the target date on which a reminder is due. Dates are date-only (no clock time).
OFFSETS = {'interview_date': (3, 1, 0), 'test_deadline': (3, 1, 0), 'test_start': (1, 0), 'follow_up_date': (0,)}
KIND_ORDER = {kind: n for n, kind in enumerate(OFFSETS)}
# Status -> the dates that matter for it (mirrors the sheet's Next date formula). Any open status
# additionally gets follow_up_date. Closed statuses get nothing.
STATUS_DATES = {'interview': ('interview_date',), 'final interview': ('interview_date',),
                'technical test': ('test_start', 'test_deadline'), 'assessment': ('test_start', 'test_deadline')}
LABELS = {'interview_date': 'Interview', 'test_start': 'Mulai tes', 'test_deadline': 'Deadline tes', 'follow_up_date': 'Follow-up'}
DAY_NAMES = ('Senin', 'Selasa', 'Rabu', 'Kamis', 'Jumat', 'Sabtu', 'Minggu')
MAX_LINES = 10
RETENTION_DAYS = 60
FAILURE_ALERT_AFTER = 3
FAILURES = {'config': ('konfigurasi', 1), 'sheets': ('Google Sheets', 2), 'telegram': ('Telegram', 3), 'unexpected': ('tak terduga', 4)}
ISO_DATE = re.compile(r'\d{4}-\d{2}-\d{2}', re.ASCII)
TOKEN_FORMAT = re.compile(r'\d{5,}:[A-Za-z0-9_-]{20,}', re.ASCII)
CHAT_FORMAT = re.compile(r'-?\d{1,20}', re.ASCII)

Item = namedtuple('Item', 'key row company position kind target days offset')


class LockBusy(Exception):
    pass


class TelegramError(Exception):
    """Carries only a safe label and an HTTP status: Telegram URLs contain the token."""
    def __init__(self, label, status=None):
        super().__init__(label)
        self.label, self.status = label, status


# ---------------------------------------------------------------- rules (pure functions)

def parse_iso(value):
    if not isinstance(value, str) or not ISO_DATE.fullmatch(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def kinds_for(status):
    status = normalize(status)
    if status in CLOSED_STATUSES:
        return ()
    return STATUS_DATES.get(status, ()) + ('follow_up_date',)


def clean(value):
    return ' '.join(str(value or '').split())[:80]


def idempotency_key(mode, fingerprint8, record, kind, target, offset):
    person = hashlib.sha256((normalize(record.get('company')) + '\x1f' + normalize(record.get('position'))).encode('utf-8')).hexdigest()[:12]
    return '|'.join((mode, fingerprint8, str(record['row']), person, kind, target.isoformat(), str(offset)))


def collect(records, today, mode, fingerprint8):
    """Reminders due today. Per date, only the tightest offset that has already arrived is due
    (catch-up: after a missed day the earlier offset is skipped, not sent as well)."""
    items, invalid = [], 0
    for record in records:
        for kind in kinds_for(record.get('status')):
            raw = record.get(kind)
            if not raw:
                continue
            target = parse_iso(raw)
            if target is None:
                invalid += 1
                continue
            days = (target - today).days
            arrived = [offset for offset in OFFSETS[kind] if offset >= days]
            if days < 0 or not arrived:
                continue
            offset = min(arrived)
            items.append(Item(idempotency_key(mode, fingerprint8, record, kind, target, offset), record['row'],
                              clean(record.get('company')), clean(record.get('position')), kind, target, days, offset))
    items.sort(key=lambda i: (i.days, i.row, KIND_ORDER[i.kind]))
    return items, invalid


def prefix(mode):
    return '[TEST] ' if mode == 'TEST' else ('' if mode == 'PRODUCTION' else '[?] ')


def describe(item):
    when = 'HARI INI' if item.days == 0 else 'BESOK' if item.days == 1 else f'H-{item.days}'
    line = f'{when} - {LABELS[item.kind]}: {item.company}'
    if item.position:
        line += f' ({item.position})'
    if item.days > 0:
        line += f', {item.target.isoformat()}'
    elif item.kind == 'interview_date':
        line += '. Jam belum tercatat, cek email/undangan.'
    return line


def format_message(shown, extra, today, mode):
    lines = [f'{prefix(mode)}CareerPilot - {DAY_NAMES[today.weekday()]}, {today.isoformat()}']
    lines += [describe(item) for item in shown]
    if extra:
        lines.append(f'+{extra} lagi (muncul di ringkasan berikutnya)')
    return '\n'.join(lines)


# ---------------------------------------------------------------- state: sent-log, failures, lock

def key_target(key):
    parts = key.split('|')
    return parse_iso(parts[5]) if len(parts) == 7 else None


def load_sent(path):
    keys, bad = set(), 0
    try:
        lines = Path(path).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return keys, bad
    for line in lines:
        try:
            key = json.loads(line)['key']
            if not isinstance(key, str):
                raise ValueError
            keys.add(key)
        except (ValueError, KeyError, TypeError):
            bad += 1
    return keys, bad


def prune_sent(path, today):
    """Drop entries whose target date is more than RETENTION_DAYS ago (called under the lock)."""
    path = Path(path)
    if not path.is_file():
        return 0
    kept, dropped = [], 0
    for line in path.read_text(encoding='utf-8').splitlines():
        try:
            target = key_target(json.loads(line)['key'])
        except (ValueError, KeyError, TypeError):
            target = None
        if target is not None and (today - target).days > RETENTION_DAYS:
            dropped += 1
        else:
            kept.append(line)
    if dropped:
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(''.join(line + '\n' for line in kept), encoding='utf-8', newline='\n')
        os.replace(temporary, path)
    return dropped


def append_sent(path, items, now, mode):
    stamp = now.isoformat(timespec='seconds')
    with open(path, 'a', encoding='utf-8', newline='\n') as handle:
        for item in items:
            handle.write(json.dumps({'key': item.key, 'sent_at': stamp, 'mode': mode}, ensure_ascii=True) + '\n')
        handle.flush()
        os.fsync(handle.fileno())


def load_state(path):
    try:
        state = json.loads(Path(path).read_text(encoding='utf-8'))
        return {'consecutive_failures': int(state['consecutive_failures']), 'alert_sent': bool(state['alert_sent'])}
    except (OSError, ValueError, KeyError, TypeError):
        return {'consecutive_failures': 0, 'alert_sent': False}


def save_state(path, state):
    temporary = Path(path).with_name(Path(path).name + '.tmp')
    temporary.write_text(json.dumps(state), encoding='utf-8', newline='\n')
    os.replace(temporary, path)


@contextmanager
def run_lock(path):
    """Non-blocking: a second run that finds the lock taken sends nothing."""
    import msvcrt
    with open(path, 'a+b') as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b'0'); lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise LockBusy() from None
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


# ---------------------------------------------------------------- secrets and Telegram

def config_error(message):
    return ManagerError('configuration_error', message)


def inside(path, root):
    return path == root or root in path.parents


def secrets_path():
    configured = os.environ.get(SECRETS_VARIABLE, '').strip()
    if configured:
        path = Path(os.path.expandvars(configured)).expanduser()
    elif os.environ.get('LOCALAPPDATA'):
        path = Path(os.environ['LOCALAPPDATA']) / 'careerpilot-reminder' / 'telegram.env'
    else:
        raise config_error(f'Missing required configuration: {SECRETS_VARIABLE}.')
    path = path.resolve()
    forbidden = [PROJECT]
    if os.environ.get('LOCALAPPDATA'):
        forbidden.append((Path(os.environ['LOCALAPPDATA']) / 'hermes').resolve())
    if any(inside(path, root) for root in forbidden):
        raise config_error(f'Invalid configuration: {SECRETS_VARIABLE} must be outside the project and the Hermes profile.')
    return path


def load_secrets(path):
    if not Path(path).is_file():
        raise config_error('Missing required configuration: reminder secrets file (run --setup-token first).')
    values = dotenv_values(path)
    token, chat = (values.get(TOKEN_VARIABLE) or '').strip(), (values.get(CHAT_VARIABLE) or '').strip()
    if not token:
        raise config_error(f'Missing required configuration: {TOKEN_VARIABLE}.')
    if not chat:
        raise config_error(f'Missing required configuration: {CHAT_VARIABLE} (run --setup-chat).')
    if not CHAT_FORMAT.fullmatch(chat):
        raise config_error(f'Invalid configuration: {CHAT_VARIABLE}.')
    return token, chat


def restrict_to_current_user(directory):
    """Only the current Windows user keeps access to the secrets folder (and the files in it)."""
    user = os.environ.get('USERNAME', '')
    if not user:
        raise config_error('Cannot restrict the secrets folder: USERNAME is not set; nothing was saved.')
    done = subprocess.run(['icacls', str(directory), '/inheritance:r', '/grant:r', f'{user}:(OI)(CI)F'],
                          capture_output=True, text=True, timeout=30, shell=False)
    if done.returncode != 0:
        raise config_error('Cannot restrict access to the secrets folder; nothing was saved.')


def write_secret(path, name, value, restrict):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    restrict(path.parent)                      # before any secret touches the disk
    values = {k: v for k, v in (dotenv_values(path).items() if path.is_file() else []) if v}
    values[name] = value
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(''.join(f'{k}={v}\n' for k, v in values.items()), encoding='utf-8', newline='\n')
    os.replace(temporary, path)


class Telegram:
    def __init__(self, token, chat_id=None, opener=urllib.request.urlopen):
        self.token, self.chat_id, self.opener = token, chat_id, opener

    def call(self, method, payload):
        request = urllib.request.Request(f'https://api.telegram.org/bot{self.token}/{method}',
                                         data=json.dumps(payload).encode('utf-8'),
                                         headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with self.opener(request, timeout=20) as response:
                body = json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as error:
            raise TelegramError('http', error.code) from None
        except Exception as error:             # URLError text can carry the URL; keep only the class
            raise TelegramError(type(error).__name__) from None
        if not isinstance(body, dict) or body.get('ok') is not True:
            raise TelegramError('not_ok')
        return body.get('result')

    def send(self, text):
        self.call('sendMessage', {'chat_id': self.chat_id, 'text': text, 'disable_web_page_preview': True})

    def private_chat_ids(self):
        ids = set()
        for update in self.call('getUpdates', {'timeout': 0, 'allowed_updates': ['message']}) or []:
            chat = (update.get('message') or {}).get('chat') if isinstance(update, dict) else None
            if isinstance(chat, dict) and chat.get('type') == 'private' and isinstance(chat.get('id'), int):
                ids.add(chat['id'])
        return ids


# ---------------------------------------------------------------- run

def default_manager(target):
    manager = ApplicationManager.from_env(spreadsheet_id=target)    # read-only service unless write is requested
    if manager.spreadsheet_id != target:
        raise config_error('Invalid configuration: spreadsheet target changed during client setup.')
    return manager


class Deps:
    """Everything with side effects, replaceable in tests."""
    def __init__(self, paths=DEFAULT_PATHS, logger=None, now=None, manager_factory=default_manager,
                 telegram_factory=Telegram, secrets_file=secrets_path, restrict=restrict_to_current_user,
                 read_secret=getpass.getpass, confirm=input):
        self.paths, self.now, self.manager_factory = paths, now or (lambda: datetime.now(JAKARTA)), manager_factory
        self.telegram_factory, self.secrets_file, self.restrict, self.read_secret = telegram_factory, secrets_file, restrict, read_secret
        self.confirm = confirm
        self.logger = logger or logging.getLogger('careerpilot_reminder')


def record_success(deps):
    if Path(deps.paths.state).is_file() and load_state(deps.paths.state) != {'consecutive_failures': 0, 'alert_sent': False}:
        save_state(deps.paths.state, {'consecutive_failures': 0, 'alert_sent': False})


def record_failure(deps, mode, category):
    label = FAILURES[category][0]
    state = load_state(deps.paths.state)
    state['consecutive_failures'] += 1
    save_state(deps.paths.state, state)
    deps.logger.error('gagal penyebab=%s berturut=%d', label, state['consecutive_failures'])
    if state['consecutive_failures'] >= FAILURE_ALERT_AFTER and not state['alert_sent']:
        try:                                     # same path as normal messages; best effort
            token, chat = load_secrets(deps.secrets_file())
            deps.telegram_factory(token, chat).send(
                f'{prefix(mode)}CareerPilot reminder gagal {state["consecutive_failures"]} kali beruntun '
                f'(penyebab: {label}). Cek komputer dan log reminder.')
            state['alert_sent'] = True
            save_state(deps.paths.state, state)
            deps.logger.info('peringatan kegagalan terkirim')
        except Exception as error:
            deps.logger.error('peringatan kegagalan tidak terkirim: %s', type(error).__name__)


def failed(deps, send, mode, category):
    if send:
        record_failure(deps, mode, category)
    else:
        deps.logger.error('gagal penyebab=%s (dry-run, tidak dihitung)', FAILURES[category][0])
    return FAILURES[category][1]


def run(send, deps, today=None):
    """One reminder run; returns the exit code."""
    if not send:
        return run_once(False, deps, today)
    try:
        with run_lock(deps.paths.lock):
            return run_once(True, deps, today)
    except LockBusy:
        deps.logger.info('run lain sedang berjalan; tidak mengirim')
        print('Run lain sedang berjalan; tidak mengirim apa pun.')
        return 0


def run_once(send, deps, today):
    mode, stage = None, 'config'
    try:
        mode = worker.operator_mode()
        target = worker.target_spreadsheet_id(mode)
        telegram = deps.telegram_factory(*load_secrets(deps.secrets_file())) if send else None
        stage = 'sheets'
        records = deps.manager_factory(target).list_applications()
        if mode == 'TEST':
            records = worker.test_rows(records)
        now = deps.now()
        today = today or now.astimezone(JAKARTA).date()
        if send:
            prune_sent(deps.paths.sent, today)
        sent, bad = load_sent(deps.paths.sent)
        items, invalid = collect(records, today, mode, worker.fingerprint(target)[:8])
        pending = [item for item in items if item.key not in sent]
        deps.logger.info('mode=%s send=%s kandidat=%d baru=%d tanggal_tak_valid=%d log_rusak=%d',
                         mode, send, len(items), len(pending), invalid, bad)
        if not pending:
            print('Tidak ada pengingat baru.')
            if send:
                record_success(deps)
            return 0
        shown = pending[:MAX_LINES]
        text = format_message(shown, len(pending) - len(shown), today, mode)
        if not send:
            print(text)
            print('\n(dry-run: pesan di atas TIDAK dikirim; pakai --send untuk mengirim)')
            return 0
        stage = 'telegram'
        telegram.send(text)
        append_sent(deps.paths.sent, shown, now, mode)
        for item in shown:
            deps.logger.info('terkirim row=%d jenis=%s offset=%d', item.row, item.kind, item.offset)
        record_success(deps)
        print(f'Terkirim: {len(shown)} pengingat.')
        return 0
    except ManagerError as error:
        category = 'config' if stage == 'config' or error.code == 'configuration_error' else 'sheets'
        print(f'Gagal ({FAILURES[category][0]}): {error}' if category == 'config' else 'Gagal membaca Google Sheets.')
        return failed(deps, send, mode, category)
    except TelegramError as error:
        deps.logger.error('telegram %s status=%s', error.label, error.status)
        print('Gagal mengirim ke Telegram.')
        return failed(deps, send, mode, 'telegram')
    except Exception as error:
        category = 'sheets' if stage == 'sheets' else 'unexpected'
        deps.logger.error('error %s tahap=%s', type(error).__name__, stage)
        print('Gagal membaca Google Sheets.' if category == 'sheets' else 'Gagal: kesalahan tak terduga (lihat log).')
        return failed(deps, send, mode, category)


# ---------------------------------------------------------------- setup commands

def setup_token(deps):
    try:
        path = deps.secrets_file()
        token = (deps.read_secret('Token bot (input tersembunyi): ') or '').strip()
        if not TOKEN_FORMAT.fullmatch(token):
            raise config_error('Invalid token format; nothing was saved.')
        write_secret(path, TOKEN_VARIABLE, token, deps.restrict)
    except ManagerError as error:
        print(f'Gagal: {error}')
        return 1
    print('token tersimpan')
    return 0


CHAT_WARNING = (
    'PERINGATAN: --setup-chat memakai getUpdates. Jika token ini dipakai bot yang sedang berjalan (mis. Hermes),\n'
    'perintah ini bisa bentrok (HTTP 409) dan mengonsumsi update milik bot itu.\n'
    'Lebih aman: pakai --setup-chat-id (tanpa menghubungi Telegram). Untuk chat pribadi, chat ID = user ID Telegram kamu.')


def setup_chat_id(deps):
    try:
        path = deps.secrets_file()
        chat = (deps.read_secret('Chat ID (input tersembunyi): ') or '').strip()
        if not CHAT_FORMAT.fullmatch(chat):
            raise config_error('Invalid chat ID: it must be a whole number (a leading minus is allowed for groups); nothing was saved.')
        write_secret(path, CHAT_VARIABLE, str(int(chat)), deps.restrict)
    except ManagerError as error:
        print(f'Gagal: {error}')
        return 1
    print('chat tersimpan')
    return 0


def setup_chat(deps):
    print(CHAT_WARNING)
    if (deps.confirm('Ketik YA untuk lanjut dengan getUpdates (default: batal): ') or '').strip() != 'YA':
        print('Dibatalkan. Tidak ada yang dihubungi atau disimpan. Pakai --setup-chat-id.')
        return 1
    try:
        path = deps.secrets_file()
        values = dotenv_values(path) if Path(path).is_file() else {}
        token = (values.get(TOKEN_VARIABLE) or '').strip()
        if not token:
            raise config_error(f'Missing required configuration: {TOKEN_VARIABLE} (run --setup-token first).')
        chats = deps.telegram_factory(token).private_chat_ids()
        if not chats:
            raise config_error('No chat found: press Start in the bot, then run --setup-chat again; nothing was saved.')
        if len(chats) > 1:
            raise config_error('More than one chat wrote to the bot; nothing was saved. Use a fresh bot token.')
        write_secret(path, CHAT_VARIABLE, str(next(iter(chats))), deps.restrict)
    except ManagerError as error:
        print(f'Gagal: {error}')
        return 1
    except TelegramError as error:
        print(f'Gagal menghubungi Telegram ({error.label}).')
        return 3
    print('chat tersimpan')
    return 0


# Printed for the owner, never executed here. @@PROJECT@@ / @@PYTHON@@ are replaced when printing.
TASK_SCRIPT = r'''# CareerPilot reminder: register the scheduled task. Run once in PowerShell as the owner.
param([ValidateSet('TEST','PRODUCTION')][string]$Mode = 'TEST')
$project = '@@PROJECT@@'
$python  = '@@PYTHON@@'
$folder  = Join-Path $env:LOCALAPPDATA 'careerpilot-reminder'
New-Item -ItemType Directory -Force -Path $folder | Out-Null
# Task Scheduler cannot set environment variables, so a small wrapper does (like Hermes_Gateway.cmd).
$wrapper = Join-Path $folder 'run_reminder.cmd'
@(
  '@echo off',
  "set `"CAREERPILOT_TOOL_ENV=$Mode`"",
  "cd /d `"$project`"",
  "`"$python`" -B careerpilot_reminder.py --send",
  'exit /b %ERRORLEVEL%'
) | Set-Content -Path $wrapper -Encoding ASCII
$action   = New-ScheduledTaskAction -Execute $wrapper -WorkingDirectory $project
$triggers = @((New-ScheduledTaskTrigger -Daily -At '07:00'), (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"))
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable -MultipleInstances IgnoreNew `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName 'CareerPilot_Reminder' -Action $action -Trigger $triggers -Settings $settings `
  -Description "CareerPilot reminder ($Mode)" -Force
# Remove later with: Unregister-ScheduledTask -TaskName 'CareerPilot_Reminder' -Confirm:$false
'''


def task_script():
    python = PROJECT / '.venv' / 'Scripts' / 'python.exe'
    return TASK_SCRIPT.replace('@@PROJECT@@', str(PROJECT)).replace('@@PYTHON@@', str(python))


# ---------------------------------------------------------------- CLI

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'{self.prog}: error: {message}', file=sys.stderr)
        raise SystemExit(64)


def build_parser():
    parser = Parser(description='CareerPilot reminder (default: --dry-run).',
                    epilog='One bot for everything: the owner may reuse the Hermes bot token (pasted by hand with --setup-token; this code never reads '
                           'the Hermes profile). sendMessage is safe next to Hermes polling, but getUpdates is not: it can fail with HTTP 409 and consume '
                           'Hermes updates. So store the chat id with --setup-chat-id (for a private chat it equals your Telegram user id).')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--dry-run', action='store_true', help='print the message, send nothing (default)')
    group.add_argument('--send', action='store_true', help='send via Telegram and record in the sent-log')
    group.add_argument('--setup-token', action='store_true', help='store the bot token (hidden input)')
    group.add_argument('--setup-chat-id', action='store_true', help='store the chat id you type (hidden input); no Telegram call. Recommended')
    group.add_argument('--setup-chat', action='store_true', help='find the chat id via getUpdates after you pressed Start; asks for YES; UNSAFE if the token belongs to a running bot such as Hermes')
    group.add_argument('--print-task-script', action='store_true', help='print the PowerShell script that registers the scheduled task')
    parser.add_argument('--today', help='dry-run only: pretend today is YYYY-MM-DD')
    return parser


def configure_logging(paths):
    logger = logging.getLogger('careerpilot_reminder')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(paths.log, maxBytes=200_000, backupCount=4, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    return logger


def main(argv=None, deps=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    today = None
    if args.today:
        today = parse_iso(args.today)
        if today is None or args.send or args.setup_token or args.setup_chat or args.setup_chat_id or args.print_task_script:
            parser.error('--today needs YYYY-MM-DD and is only allowed with --dry-run')
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    if args.print_task_script:
        print(task_script())
        return 0
    deps = deps or Deps(logger=configure_logging(DEFAULT_PATHS))
    if args.setup_token:
        return setup_token(deps)
    if args.setup_chat_id:
        return setup_chat_id(deps)
    if args.setup_chat:
        return setup_chat(deps)
    return run(args.send, deps, today)


if __name__ == '__main__':
    raise SystemExit(main())
