# CareerPilot

CareerPilot tracks job applications from Telegram. A message to a Telegram bot goes through the Hermes Agent gateway to a plugin, which calls a worker script that reads and writes one Google Sheet. A separate pipeline reads recruitment emails from Gmail (read-only), turns progress emails into proposed status changes, and applies a change only after you reply with a one-time code. A daily reminder script sends upcoming interview, test and follow-up dates to Telegram.

## Status and limits

- Windows only. The code uses `msvcrt` file locks, `icacls` and Task Scheduler.
- One user, one spreadsheet, one Gmail account. There is no multi-user support.
- The Telegram side depends on [Hermes Agent](https://hermes-agent.nousresearch.com). The plugin was written against Hermes 0.23.1. Without Hermes you can still run `application_manager.py`, the reminder and the email scripts.
- Personal project. The tests run offline. The author has also run the real path (Sheets, Gmail, Telegram) by hand in TEST and PRODUCTION. Older verification notes, in Indonesian, are in [docs/development-notes.md](docs/development-notes.md).
- The bot persona file (`SOUL.md`) and the Hermes configuration are outside this repository.
- No license has been chosen.

## How it works

```
Telegram -> Hermes gateway -> hermes_plugin -> careerpilot_tool_worker.py -> application_manager.py -> Google Sheets

Gmail (read-only) -> collector -> triage -> extract -> proposals -> Telegram message with a code
                                                           ^
                       reply "setuju <n> <code>" -> apply tool -> Google Sheets

careerpilot_reminder.py -> Google Sheets (read-only) -> Telegram
```

The plugin registers eight tools in the `careerpilot` toolset: list, find, create, update, summary, upcoming deadlines, apply email proposal and decline email proposal. Each call starts `careerpilot_tool_worker.py` in the project `.venv`, sends one JSON request on stdin and reads one JSON reply. The worker uses `application_manager.py`, which talks to the Sheets API with a service account.

The email pipeline stages are separate scripts that share a queue in a local data folder. `careerpilot_mail_cycle.py` runs the four stages in order and stops at the first failure. The email pipeline is deterministic code; no language model reads the emails.

## Safety model

- Gmail access uses the `gmail.readonly` scope only. The code calls `messages.list` and `messages.get`.
- Email text is treated as untrusted. Evidence quoted in a proposal is sanitized and length-limited.
- A proposal carries a 4-character approval code. Only a random salt and a SHA-256 hash are stored. The code exists in memory and in the Telegram message. A proposal expires after 7 days, and 5 wrong codes lock it until the owner runs `--reopen`.
- `CAREERPILOT_TOOL_ENV` must be `TEST` or `PRODUCTION`. Any other value, or a missing one, makes the worker, the reminder and the cycle runner refuse to run; the worker answers `CONFIGURATION_ERROR`. The value is read from the process environment, not from `.env`.
- The code stores SHA-256 hashes of the TEST and PRODUCTION spreadsheet IDs. An ID whose hash does not match the active mode is rejected.
- In TEST mode the worker only touches rows whose company starts with `Contoh `.
- The values of `offer_salary` and `recruiter_contact` are replaced with the string `[tersembunyi]` in every tool result when they are filled, and stay empty when they are empty. The model never sees the real values.
- For this profile, Hermes automatic background writes are turned off with `hermes -p careerpilot config set auxiliary.background_review.enabled false`.
- Tools have no spreadsheet ID parameter. Unknown arguments are rejected.

## Requirements

- Windows 10 or 11, PowerShell.
- Python 3.12 (developed on 3.12.4). Hermes runs on its own Python; the worker uses the project `.venv`.
- A Google service account with access to the spreadsheet (Editor for writes).
- For email: a Google OAuth desktop client with the Gmail API enabled.
- For Telegram: a bot token and your chat id.

Dependencies are in `requirements.txt`: google-api-python-client, google-auth, google-auth-httplib2, httplib2, python-dotenv.

## Setup

1. Create the environment and install dependencies.

   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item .env.example .env
   ```

2. Edit `.env`. It is ignored by git. Variable names:

   | Variable | Purpose |
   |---|---|
   | `CAREERPILOT_SPREADSHEET_ID` | Production spreadsheet, for example `<SPREADSHEET_ID>` |
   | `CAREERPILOT_TEST_SPREADSHEET_ID` | Test spreadsheet, used when `CAREERPILOT_TOOL_ENV=TEST` |
   | `GOOGLE_APPLICATION_CREDENTIALS` | Optional path to the service account JSON; the default is under `%LOCALAPPDATA%\hermes\profiles\careerpilot\credentials\` |

   Process environment variables override `.env`. Keep the service account file outside the project.

3. Share the spreadsheet with the service account. The sheet must have the layout `application_manager.py` expects; headers are checked on every read.

4. Set the mode in the environment of the process that runs the scripts. For the Hermes gateway, `CAREERPILOT_TOOL_ENV` is set in the script that launches the gateway.

   ```powershell
   $env:CAREERPILOT_TOOL_ENV = 'TEST'
   .\.venv\Scripts\python.exe -B careerpilot_tool_worker.py --selfcheck
   ```

5. Install the plugin by copying `hermes_plugin\plugin.yaml` and `hermes_plugin\__init__.py` to the `plugins\careerpilot` folder of the Hermes profile, then check it with `hermes -p careerpilot plugins doctor careerpilot`. Copy the files again after every plugin change.

6. Reminder (optional). `--setup-token` and `--setup-chat-id` read values from hidden input and store them in `%LOCALAPPDATA%\careerpilot-reminder\telegram.env`.

7. Email (optional). Put `client_secret.json` in `%LOCALAPPDATA%\careerpilot-mail\`, then run `careerpilot_mail_probe.py --authorize`. The token is saved as `token.json` in the same folder.

## Usage

Tracker CLI. `create` and `update` accept `--dry-run`.

```powershell
.\.venv\Scripts\python.exe application_manager.py list --status Applied
.\.venv\Scripts\python.exe application_manager.py find --company "Contoh Corp" --position "Backend Intern"
.\.venv\Scripts\python.exe application_manager.py summary
.\.venv\Scripts\python.exe application_manager.py deadlines --days 7
.\.venv\Scripts\python.exe application_manager.py create --company "Contoh Corp" --position "Backend Intern" --dry-run
.\.venv\Scripts\python.exe application_manager.py update --company "Contoh Corp" --status Interview --interview-date 2026-12-10 --dry-run
```

Reminder. The default is `--dry-run`, which prints the message and sends nothing.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --dry-run --today 2026-12-09
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --send
.\.venv\Scripts\python.exe -B careerpilot_reminder.py --print-task-script
```

Gmail probe.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --status
.\.venv\Scripts\python.exe -B careerpilot_mail_probe.py --search --days 30 --max 10
```

Email pipeline, one stage at a time.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_collector.py --init
.\.venv\Scripts\python.exe -B careerpilot_mail_collector.py --run
.\.venv\Scripts\python.exe -B careerpilot_mail_triage.py --triage
.\.venv\Scripts\python.exe -B careerpilot_mail_extract.py --extract
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --run          # dry run
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --run --send   # store and send to Telegram
.\.venv\Scripts\python.exe -B careerpilot_mail_proposals.py --apply 3      # asks for the code with getpass
```

Email pipeline, all stages. `--cycle` without `--send` runs proposals as a dry run.

```powershell
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --preflight
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --cycle
.\.venv\Scripts\python.exe -B careerpilot_mail_cycle.py --status
```

`register_mail_cycle_task.ps1 -Mode TEST|PRODUCTION` registers a Task Scheduler job named `CareerPilot_MailCycle`. It runs the cycle every 3 hours from 07:00 to 22:00. `PRODUCTION` adds `--send` to the cycle command; `TEST` does not. `-Unregister` removes the job. Nothing in the project runs this script for you.

`survey_progress_emails.py` prints structure statistics of progress emails, with no subjects or bodies. `--no-body` skips fetching bodies from Gmail.

## Tests

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover
.\.venv\Scripts\python.exe -m pip check
```

661 tests, all offline. They use fake Sheets, Gmail and Telegram objects, and need no network, credentials or `.env`. `test_connection.py` is a manual check against real Sheets and does nothing when imported by the test runner.

## Project layout

| File | Role |
|---|---|
| `application_manager.py` | Sheets access and CLI: list, find, summary, deadlines, create, update |
| `careerpilot_tool_worker.py` | JSON worker called by the plugin; mode and spreadsheet checks, TEST sandbox |
| `hermes_plugin/` | Hermes plugin: tool schemas, handler, sensitive-column filter |
| `careerpilot_reminder.py` | Daily Telegram reminder |
| `careerpilot_mail_probe.py` | Gmail OAuth and read-only probe |
| `careerpilot_mail_collector.py` | Stage A: fetches new message headers into a queue |
| `careerpilot_mail_triage.py` | Stage B: labels queue items from metadata |
| `careerpilot_mail_extract.py` | Stage C: reads the body of PROGRESS emails and extracts fields |
| `careerpilot_mail_proposals.py` | Stage D: builds proposals, sends codes, applies or declines |
| `careerpilot_mail_cycle.py` | Stage E: runs stages A to D in order |
| `survey_progress_emails.py` | Structure statistics of progress emails |
| `register_mail_cycle_task.ps1` | Registers the Task Scheduler job |
| `fake_sheets.py` | In-memory Sheets API used by tests |
| `test_*.py` | Unit and integration tests |
| `DESAIN_REMINDER.md` | Design notes for the reminder (Indonesian) |
| `docs/development-notes.md` | Stage-by-stage development notes (Indonesian) |

Detailed notes on each stage, error codes and verification status are in [docs/development-notes.md](docs/development-notes.md).
