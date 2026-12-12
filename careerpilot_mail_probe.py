"""Gmail read-only feasibility probe for CareerPilot. Nothing is extracted, stored or written beyond token.json.

Standard library only (urllib + http.server): OAuth desktop/loopback flow with PKCE, scope
gmail.readonly and nothing else. The only Gmail calls are GET messages.list and GET messages.get
(format=metadata, headers From/Subject/Date); `gmail_get` refuses every other path, so no write
method can be reached. Files live in %LOCALAPPDATA%\\careerpilot-mail (outside the project and the
Hermes profile): client_secret.json (read, never printed) and token.json (folder locked to the
current user before the token is written). No logging; output goes to the terminal only.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from datetime import datetime
from email.utils import parseaddr
from http.server import BaseHTTPRequestHandler, HTTPServer

from application_manager import JAKARTA
from careerpilot_reminder import restrict_to_current_user

SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
# Fixed Google endpoints: never taken from client_secret.json, so secrets cannot be sent elsewhere.
AUTH_URI = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URI = 'https://oauth2.googleapis.com/token'
REVOKE_URI = 'https://oauth2.googleapis.com/revoke'
GMAIL_API = 'https://gmail.googleapis.com/gmail/v1/'
# The only Gmail paths this module can ever call (both are GET): messages.list and messages.get.
GMAIL_ALLOWED_PATH = re.compile(r'users/me/messages(/[0-9a-fA-F]{8,32})?')
HEADERS = ('From', 'Subject', 'Date')
SEARCH_HEADERS = ('From', 'Subject', 'Date', 'List-Unsubscribe', 'Authentication-Results')
LIST_SIZE = 5
# Gmail query parameters this module may send. Everything else is refused in gmail_get. `fields` only
# narrows the response (so snippet/body never even arrive) and must be one of the fixed strings below.
GMAIL_LIST_PARAMS = {'q', 'maxResults', 'fields', 'pageToken'}
GMAIL_GET_PARAMS = {'format', 'metadataHeaders', 'fields'}
GMAIL_LIST_FIELDS = {'messages/id', 'messages/id,resultSizeEstimate', 'messages/id,nextPageToken'}
PAGE_TOKEN = re.compile(r'[A-Za-z0-9_-]{1,512}')      # opaque Gmail paging token: URL-safe characters only
GMAIL_GET_FIELDS = {'payload/headers', 'internalDate,payload/headers'}
# The ONE body-reading request (stage C1): a single message, only text parts' data (attachments carry no data in this projection), fixed string.
BODY_FIELDS = ('id,internalDate,payload(mimeType,body(data,size),parts(mimeType,filename,body(data,size),'
               'parts(mimeType,filename,body(data,size),parts(mimeType,filename,body(data,size)))))')
MAX_RESULTS = 50
MAX_QUERY = 1000
KEYWORDS = ('interview', 'wawancara', 'lamaran', 'melamar', 'application', 'applied', 'assessment', '"coding test"',
            'rekrutmen', 'recruitment', 'kandidat', 'candidate', '"terima kasih telah melamar"', '"thank you for applying"',
            'unfortunately', '"tidak melanjutkan"', 'offer', 'penawaran')
SEARCH_DAYS, SEARCH_MAX = 90, 30
REFRESH_MARGIN = 60
LABEL = re.compile(r'[A-Za-z_]{1,40}')


class MailError(Exception):
    """Only a short safe label: never a response body, token or URL."""
    def __init__(self, label):
        super().__init__(label)
        self.label = label


def mail_dir():
    configured = os.environ.get('CAREERPILOT_MAIL_DIR', '').strip()      # demo runs only (same rule as careerpilot_mail_proposals.mail_dir)
    if configured:
        if os.environ.get('CAREERPILOT_TOOL_ENV', '').strip().upper() == 'PRODUCTION':
            raise MailError('demo_dir_di_produksi')
        path = Path(os.path.expandvars(configured)).expanduser()
        if 'demo' not in path.name.lower():
            raise MailError('direktori_env_ditolak')
        return path.resolve()
    base = os.environ.get('LOCALAPPDATA')
    if not base:
        raise MailError('LOCALAPPDATA_tidak_ada')
    return Path(base) / 'careerpilot-mail'


class Connection:
    """One keep-alive HTTPS connection per host, reused for every call of a run (sequential, no threads).

    A GET is retried once on a fresh connection if the reused one went stale; POST is never retried.
    Errors carry only a short label: never a response body, URL or token.
    """
    def __init__(self, factory=http.client.HTTPSConnection):
        self.factory, self.pool = factory, {}

    def close(self):
        for connection in self.pool.values():
            connection.close()
        self.pool.clear()

    def __call__(self, method, url, headers=None, form=None):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != 'https':
            raise MailError('bukan_https')
        body = urllib.parse.urlencode(form).encode('utf-8') if form is not None else None
        headers = {**(headers or {}), **({'Content-Type': 'application/x-www-form-urlencoded'} if body else {})}
        target = parts.path + ('?' + parts.query if parts.query else '')
        for attempt in (0, 1):
            connection = self.pool.get(parts.netloc)
            if connection is None:
                connection = self.pool[parts.netloc] = self.factory(parts.netloc, timeout=20)
            try:
                connection.request(method, target, body=body, headers=headers)
                response = connection.getresponse()
                raw, status = response.read(), response.status
                break
            except Exception as error:
                connection.close()
                self.pool.pop(parts.netloc, None)
                stale = isinstance(error, (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, http.client.CannotSendRequest))
                if attempt == 0 and stale and method == 'GET':
                    continue
                raise MailError(type(error).__name__) from None
        if status >= 400:
            try:
                code = json.loads(raw).get('error')
            except Exception:
                code = None
            raise MailError(code if isinstance(code, str) and LABEL.fullmatch(code) else f'http_{status}') from None
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise MailError('respons_tidak_valid') from None


class Deps:
    def __init__(self, directory=None, http=None, now=time.time, restrict=restrict_to_current_user,
                 open_browser=webbrowser.open, clock=time.monotonic):
        self.directory, self.http, self.now, self.restrict = directory, http or Connection(), now, restrict
        self.open_browser, self.clock = open_browser, clock

    @property
    def token_file(self): return Path(self.directory or mail_dir()) / 'token.json'
    @property
    def client_file(self): return Path(self.directory or mail_dir()) / 'client_secret.json'


# ---------------------------------------------------------------- files

def load_client(deps):
    try:
        installed = json.loads(deps.client_file.read_text(encoding='utf-8'))['installed']
        client_id, client_secret = installed['client_id'], installed['client_secret']
        if not (isinstance(client_id, str) and client_id and isinstance(client_secret, str) and client_secret):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise MailError('client_secret_tidak_valid') from None
    return client_id, client_secret


def load_token(deps):
    try:
        token = json.loads(deps.token_file.read_text(encoding='utf-8'))
        if not (isinstance(token['refresh_token'], str) and isinstance(token['access_token'], str)
                and isinstance(token['scope'], str) and isinstance(token['expires_at'], (int, float))):
            raise ValueError
        return token
    except FileNotFoundError:
        raise MailError('belum_ada_token') from None
    except (OSError, ValueError, KeyError, TypeError):
        raise MailError('token_tidak_terbaca') from None


def save_token(deps, token):
    path = deps.token_file
    path.parent.mkdir(parents=True, exist_ok=True)
    deps.restrict(path.parent)                  # folder locked down before any token touches the disk
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(token), encoding='utf-8', newline='\n')
    os.replace(temporary, path)


def check_scope(granted):
    """Runtime guard: the scope must be exactly gmail.readonly, nothing more."""
    if set(str(granted).split()) != {SCOPE}:
        raise MailError('scope_berbeda')


# ---------------------------------------------------------------- OAuth

def loopback_code(build_url, open_browser, clock, timeout=180):
    """Serve one loopback redirect on 127.0.0.1 and return (code, redirect_uri, verified state)."""
    box = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            query = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
            if 'state' in query or 'error' in query:
                box.update(query)
            self.send_response(200); self.send_header('Content-Type', 'text/plain; charset=utf-8'); self.end_headers()
            self.wfile.write(b'Otorisasi diterima. Tutup tab ini.')
        def log_message(self, *args): pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    redirect = f'http://127.0.0.1:{server.server_port}'
    try:
        url, state = build_url(redirect)
        print('Membuka browser untuk login Google. Jika tidak terbuka, buka tautan ini:\n' + url)
        open_browser(url)
        deadline = clock() + timeout
        while not box and clock() < deadline:
            server.timeout = max(1, deadline - clock())
            server.handle_request()
    finally:
        server.server_close()
    if box.get('state') != state:
        raise MailError('state_tidak_cocok' if box else 'waktu_habis')
    error = box.get('error')
    if error or 'code' not in box:
        raise MailError(error if isinstance(error, str) and LABEL.fullmatch(error) else 'otorisasi_ditolak')
    return box['code'], redirect


def token_from(response, previous_refresh=None):
    refresh = response.get('refresh_token') or previous_refresh
    if not (isinstance(response.get('access_token'), str) and isinstance(refresh, str) and refresh):
        raise MailError('respons_token_tidak_lengkap')
    return {'refresh_token': refresh, 'access_token': response['access_token'], 'scope': response.get('scope') or SCOPE,
            'expires_at': time.time() + float(response.get('expires_in', 0)), 'token_type': 'Bearer'}


def authorize(deps):
    client_id, client_secret = load_client(deps)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()

    def build_url(redirect):
        state = secrets.token_urlsafe(16)
        query = urllib.parse.urlencode({'client_id': client_id, 'redirect_uri': redirect, 'response_type': 'code', 'scope': SCOPE,
                                        'access_type': 'offline', 'prompt': 'consent', 'state': state,
                                        'code_challenge': challenge, 'code_challenge_method': 'S256'})
        return f'{AUTH_URI}?{query}', state

    code, redirect = loopback_code(build_url, deps.open_browser, deps.clock)
    response = deps.http('POST', TOKEN_URI, form={'code': code, 'client_id': client_id, 'client_secret': client_secret,
                                                  'redirect_uri': redirect, 'grant_type': 'authorization_code', 'code_verifier': verifier})
    try:
        check_scope(response.get('scope', ''))
    except MailError:
        for value in (response.get('refresh_token'), response.get('access_token')):   # do not keep a wider grant alive
            if isinstance(value, str):
                try: deps.http('POST', REVOKE_URI, form={'token': value}); break
                except MailError: pass
        raise
    token = token_from(response)
    token['expires_at'] = deps.now() + float(response.get('expires_in', 0))
    save_token(deps, token)


def refresh(deps, token):
    client_id, client_secret = load_client(deps)
    response = deps.http('POST', TOKEN_URI, form={'client_id': client_id, 'client_secret': client_secret,
                                                  'refresh_token': token['refresh_token'], 'grant_type': 'refresh_token'})
    if 'scope' in response:
        check_scope(response['scope'])
    fresh = token_from({**response, 'scope': response.get('scope') or token['scope']}, token['refresh_token'])
    fresh['expires_at'] = deps.now() + float(response.get('expires_in', 0))
    save_token(deps, fresh)
    return fresh


def usable_token(deps):
    token = load_token(deps)
    check_scope(token['scope'])
    return refresh(deps, token) if token['expires_at'] - deps.now() < REFRESH_MARGIN else token


# ---------------------------------------------------------------- Gmail (GET only)

def check_params(path, params):
    """Only q / maxResults (list) and format=metadata / metadataHeaders (get), plus a fixed `fields` narrowing."""
    listing = path == 'users/me/messages'
    if not listing and params.get('format') == 'full':          # full format: single message, exactly {format, fields}, fixed fields, no headers list
        if set(params) != {'format', 'fields'} or params['fields'] != BODY_FIELDS:
            raise MailError('parameter_gmail_ditolak')
        return
    required, allowed = ({'maxResults', 'fields'}, GMAIL_LIST_PARAMS) if listing else (GMAIL_GET_PARAMS, GMAIL_GET_PARAMS)
    if not required <= set(params) <= allowed:
        raise MailError('parameter_gmail_ditolak')
    if params['fields'] not in (GMAIL_LIST_FIELDS if listing else GMAIL_GET_FIELDS):
        raise MailError('parameter_gmail_ditolak')
    if listing:
        size, query = params['maxResults'], params.get('q', '')
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_RESULTS or not isinstance(query, str) or len(query) > MAX_QUERY:
            raise MailError('parameter_gmail_ditolak')
        if 'pageToken' in params and not (isinstance(params['pageToken'], str) and PAGE_TOKEN.fullmatch(params['pageToken'])):
            raise MailError('parameter_gmail_ditolak')
    else:
        headers = params['metadataHeaders']
        if params['format'] != 'metadata' or not isinstance(headers, list) or not headers or not set(headers) <= set(SEARCH_HEADERS):
            raise MailError('parameter_gmail_ditolak')


def gmail_get(deps, token, path, params):
    if not GMAIL_ALLOWED_PATH.fullmatch(path):
        raise MailError('jalur_gmail_ditolak')
    check_params(path, params)
    url = GMAIL_API + path + '?' + urllib.parse.urlencode(params, doseq=True)      # q is percent-encoded here
    return deps.http('GET', url, headers={'Authorization': 'Bearer ' + token['access_token']})


def gmail_get_body(deps, token, message_id, triage_rows):
    """Body of ONE message, and only if triage_rows (checked again here) holds that id labelled PROGRESS."""
    if not (isinstance(message_id, str) and re.fullmatch(r'[0-9a-fA-F]{8,32}', message_id)
            and any(isinstance(r, dict) and r.get('message_id') == message_id and r.get('label') == 'PROGRESS' for r in triage_rows)):
        raise MailError('id_ditolak')
    return gmail_get(deps, token, f'users/me/messages/{message_id}', {'format': 'full', 'fields': BODY_FIELDS})


def printable(value, width=80):
    # isprintable() is false for control, bidi-override and line-separator characters (terminal spoofing)
    return ''.join(c if c.isprintable() else '?' for c in ' '.join(str(value or '').split()))[:width]


def list_inbox(deps):
    started = deps.clock()
    token = usable_token(deps)
    listing = gmail_get(deps, token, 'users/me/messages', {'q': 'in:inbox', 'maxResults': LIST_SIZE, 'fields': 'messages/id'})
    rows = []
    for message in (listing.get('messages') or [])[:LIST_SIZE]:
        meta = gmail_get(deps, token, f"users/me/messages/{message['id']}",
                         {'format': 'metadata', 'metadataHeaders': list(HEADERS), 'fields': 'payload/headers'})
        headers = {h.get('name'): h.get('value') for h in (meta.get('payload') or {}).get('headers', []) if isinstance(h, dict)}
        rows.append([printable(headers.get(name), 60 if name == 'From' else 70) for name in ('Date', 'From', 'Subject')])
    for row in rows:
        print(' | '.join(row))
    if not rows:
        print('(INBOX kosong)')
    print(f'{len(rows)} email, {deps.clock() - started:.1f} detik')


# ---------------------------------------------------------------- search (headers only)

AUTH_MECHANISMS = ('spf', 'dkim', 'dmarc')


def default_query(days):
    return f'newer_than:{days}d (' + ' OR '.join(KEYWORDS) + ')'


def auth_results(values):
    """spf/dkim/dmarc verdicts from the FIRST Authentication-Results header (the receiving server's own).

    Tolerant: parenthesised comments are dropped, only `mechanism=word` pairs are read, anything odd gives
    'tidak ada'. The raw header is never printed.
    """
    text = re.sub(r'\([^)]*\)', ' ', str(values[0])[:2000]) if values else ''
    verdicts = []
    for mechanism in AUTH_MECHANISMS:
        found = re.search(rf'(?<![\w.-]){mechanism}\s*=\s*([A-Za-z]+)', text, re.IGNORECASE)
        word = found.group(1).lower() if found else None
        verdicts.append('tidak ada' if word is None else 'pass' if word == 'pass' else 'fail' if word in ('fail', 'softfail') else 'none')
    return '/'.join(verdicts)


def sender(value):
    name, address = parseaddr(str(value or '')[:500])
    domain = address.rpartition('@')[2].strip().lower() if '@' in address else ''
    return printable(domain, 60) or '(tidak diketahui)', printable(name, 30)


def search(deps, days=SEARCH_DAYS, max_results=SEARCH_MAX, query=None):
    if not (type(days) is int and 1 <= days <= 365 and type(max_results) is int and 1 <= max_results <= MAX_RESULTS):
        raise MailError('parameter_tidak_valid')
    started = deps.clock()
    token = usable_token(deps)
    listing = gmail_get(deps, token, 'users/me/messages', {'q': query if query is not None else default_query(days), 'maxResults': max_results,
                                                           'fields': 'messages/id,resultSizeEstimate'})
    domains, count = Counter(), 0
    for message in (listing.get('messages') or [])[:max_results]:
        meta = gmail_get(deps, token, f"users/me/messages/{message['id']}",
                         {'format': 'metadata', 'metadataHeaders': list(SEARCH_HEADERS), 'fields': 'internalDate,payload/headers'})
        headers = {}
        for h in (meta.get('payload') or {}).get('headers', []):
            if isinstance(h, dict) and isinstance(h.get('name'), str):
                headers.setdefault(h['name'].lower(), []).append(h.get('value'))
        try:
            when = datetime.fromtimestamp(int(meta['internalDate']) / 1000, JAKARTA).strftime('%Y-%m-%d %H:%M')
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            when = '?'
        domain, name = sender((headers.get('from') or [''])[0])
        domains[domain] += 1; count += 1
        unsub = 'ya' if any(str(v or '').strip() for v in headers.get('list-unsubscribe', [])) else 'tidak'
        subject = printable((headers.get('subject') or [''])[0], 100)
        print(f"{when} | {domain}{f' ({name})' if name else ''} | {subject} | unsub={unsub} | {auth_results(headers.get('authentication-results', []))}")
    estimate = listing.get('resultSizeEstimate')
    print(f"{count} hasil (perkiraan total Gmail: {estimate if isinstance(estimate, int) else '?'})")
    print('domain teratas: ' + (', '.join(f'{d} x{n}' for d, n in domains.most_common(10)) or '-'))
    print(f'{deps.clock() - started:.1f} detik')


# ---------------------------------------------------------------- commands

def status(deps):
    token = load_token(deps)
    print('token: ada')
    print('scope tersimpan:', token['scope'])
    check_scope(token['scope'])
    print('refresh token:', 'ada' if token['refresh_token'] else 'tidak ada')
    left = token['expires_at'] - deps.now()
    stamp = datetime.fromtimestamp(token['expires_at'], JAKARTA).strftime('%Y-%m-%d %H:%M WIB')
    print(f'access token kedaluwarsa sekitar: {stamp} ' + (f'({left / 60:.0f} menit lagi)' if left > 0 else '(sudah lewat)'))
    try:
        refresh(deps, token)
    except MailError:
        print('uji refresh: gagal')
        raise
    print('uji refresh: berhasil')


def revoke(deps):
    token = load_token(deps)
    try:
        deps.http('POST', REVOKE_URI, form={'token': token['refresh_token']})
    except MailError as error:
        if error.label != 'invalid_token':      # Google says it is already invalid: nothing left to revoke
            raise
        print('token sudah tidak berlaku di Google')
    else:
        print('token dicabut di Google')
    deps.token_file.unlink()
    print('token.json dihapus')


EXPLAIN = {'invalid_grant': 'Otorisasi tidak berlaku lagi (invalid_grant). Jalankan --authorize ulang.',
           'belum_ada_token': 'Belum ada token. Jalankan --authorize.',
           'scope_berbeda': 'Scope token berbeda dari gmail.readonly; ditolak. Jalankan --revoke lalu --authorize.',
           'client_secret_tidak_valid': 'client_secret.json tidak ada atau tidak valid (isinya tidak ditampilkan).',
           'token_tidak_terbaca': 'token.json tidak terbaca. Jalankan --authorize ulang.'}


def bounded(low, high):
    def convert(text):
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f'harus bilangan {low}-{high}') from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f'harus {low}-{high}')
        return value
    return convert


def main(argv=None, deps=None):
    parser = argparse.ArgumentParser(description='CareerPilot Gmail read-only probe (scope gmail.readonly).')
    group = parser.add_mutually_exclusive_group(required=True)
    for name, text in (('authorize', 'OAuth login in the browser, saves token.json'), ('status', 'token state and refresh test'),
                       ('list', 'latest 5 INBOX emails: From, Subject, Date only'), ('revoke', 'revoke at Google and remove token.json')):
        group.add_argument('--' + name, action='store_true', help=text)
    group.add_argument('--search', action='store_true', help='recruitment-looking emails: headers only, sender domains, SPF/DKIM/DMARC verdicts')
    parser.add_argument('--days', type=bounded(1, 365), default=SEARCH_DAYS, metavar='1-365', help='--search: look back N days (default 90)')
    parser.add_argument('--max', type=bounded(1, MAX_RESULTS), default=SEARCH_MAX, metavar='1-50', help='--search: at most N emails (default 30)')
    parser.add_argument('--query', help='--search: Gmail query replacing the built-in keyword query (sent URL-encoded as q)')
    args = parser.parse_args(argv)
    if not args.search and (args.query is not None or args.days != SEARCH_DAYS or args.max != SEARCH_MAX):
        parser.error('--days, --max and --query only work with --search')
    deps = deps or Deps()
    command = next(name for name in ('authorize', 'status', 'list', 'revoke', 'search') if getattr(args, name))
    try:
        if command == 'search':
            search(deps, args.days, args.max, args.query)
        else:
            {'authorize': authorize, 'status': status, 'list': list_inbox, 'revoke': revoke}[command](deps)
        if command == 'authorize':
            print('otorisasi berhasil')
        return 0
    except MailError as error:
        print('Gagal:', EXPLAIN.get(error.label, f'{error.label}'))
        return 1
    finally:
        getattr(deps.http, 'close', lambda: None)()


if __name__ == '__main__':
    raise SystemExit(main())
