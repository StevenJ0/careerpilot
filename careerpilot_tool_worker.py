"""Process-isolated Hermes adapter; environment is operator-controlled.

Fail-closed: every call needs an explicit operator configuration, checked before any
Sheets client is created or any data is read. Spreadsheet IDs are never stored here;
only their SHA-256 fingerprints are pinned, and the real IDs come from configuration.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime

from dotenv import dotenv_values

from application_manager import ApplicationManager, JAKARTA, ManagerError, normalize
from hermes_plugin import SPECS, FIELDS, PROPOSAL_SPECS

# SHA-256 of the spreadsheet IDs; compare with fingerprint(). Never put raw IDs here.
TEST_ID_SHA256 = 'a92b5ac38eed00b3b8906f36880964d47003b27709b83949b94de347705d1659'
PRODUCTION_ID_SHA256 = 'ebc35d9d0139856eeec178caf18d88a6beabd220bb5c77706f552a91eac8aad4'
# TEST-mode sandbox: always on in TEST, not configurable, never applied in PRODUCTION.
TEST_COMPANY_PREFIX = 'Contoh '
MODES = ('TEST', 'PRODUCTION')
# Variable that holds each mode's target spreadsheet ID.
TARGET_VARIABLES = {'TEST': 'CAREERPILOT_TEST_SPREADSHEET_ID', 'PRODUCTION': 'CAREERPILOT_SPREADSHEET_ID'}
KNOWN_VARIABLES = ('CAREERPILOT_TOOL_ENV', 'CAREERPILOT_TEST_SPREADSHEET_ID', 'CAREERPILOT_SPREADSHEET_ID',
                   'CAREERPILOT_VERIFY_FAILURE')
ENV_FILE = Path(__file__).with_name('.env')
LOCK_PATH = Path(__file__).with_name('.careerpilot-write.lock')

def fingerprint(spreadsheet_id):
    """SHA-256 hex digest of a spreadsheet ID; shared by the target check and --selfcheck."""
    return hashlib.sha256(spreadsheet_id.strip().encode('utf-8')).hexdigest()

def config_error(message):
    # Messages name variables only; never include a configured value or record data.
    return ManagerError('configuration_error', message)

def operator_mode():
    # Process environment only: the mode switch is never read from .env.
    raw = os.environ.get('CAREERPILOT_TOOL_ENV', '').strip()
    if not raw:
        raise config_error('Missing required configuration: CAREERPILOT_TOOL_ENV (set TEST or PRODUCTION).')
    mode = raw.upper()
    if mode not in MODES:
        raise config_error('Invalid configuration: CAREERPILOT_TOOL_ENV must be TEST or PRODUCTION.')
    return mode

def is_test_company(value):
    """The only company check in the TEST sandbox, used on every path.

    Uses the manager's normalize() (whitespace collapsed, casefolded), so the sandbox agrees
    exactly with how the manager matches rows. Requires 'Contoh' followed by a name; anything
    that is not text, or does not start that way, is outside the sandbox.
    """
    return isinstance(value, str) and normalize(value).startswith(normalize(TEST_COMPANY_PREFIX) + ' ')

def test_rows(rows):
    # Keep only sandbox rows; a row without a company is dropped (fail-closed).
    return [row for row in rows if is_test_company(row.get('company'))]

def check_test_arguments(args):
    # Every company value the model supplies must be inside the sandbox, before any read or write.
    supplied = [args['company']] if 'company' in args else []
    supplied += [args[key]['company'] for key in ('data', 'changes') if 'company' in args.get(key, {})]
    if not all(is_test_company(value) for value in supplied):
        raise ManagerError('validation_error', f'TEST mode only accepts companies starting with "{TEST_COMPANY_PREFIX.strip()} ".')

def config_value(name):
    # Spreadsheet IDs may come from the process environment or, failing that, the local .env.
    value = os.environ.get(name)
    if value is None and ENV_FILE.is_file():
        value = dotenv_values(ENV_FILE).get(name)
    return (value or '').strip()

def pinned_fingerprint(mode):
    # Looked up at call time so tests can pin fake IDs without touching the real values.
    return TEST_ID_SHA256 if mode == 'TEST' else PRODUCTION_ID_SHA256

def target_spreadsheet_id(mode):
    name = TARGET_VARIABLES[mode]
    value = config_value(name)
    if not value:
        raise config_error(f'Missing required configuration: {name}.')
    if fingerprint(value) != pinned_fingerprint(mode):
        raise config_error(f'Invalid configuration: {name} does not match the pinned {mode} spreadsheet.')
    return value

def selfcheck():
    """Describe the configuration without building a Sheets client or reading any data.

    Reports presence only (true/false), never a value; the target ID appears only as the
    first 8 hex characters of its SHA-256 fingerprint.
    """
    present = {name: bool(config_value(name) if name in TARGET_VARIABLES.values() else os.environ.get(name, '').strip())
               for name in KNOWN_VARIABLES}
    report = {'selfcheck': True, 'mode': None, 'variables': present,
              'unknown_variables': sorted(k for k in os.environ if k.startswith('CAREERPILOT_') and k not in KNOWN_VARIABLES),
              'test_company_prefix': None, 'target_variable': None, 'target_fingerprint': None,
              'target_matches_pinned': None, 'config_ok': False, 'config_error': None}
    try:
        mode = report['mode'] = operator_mode()
        name = report['target_variable'] = TARGET_VARIABLES[mode]
        value = config_value(name)
        if value:
            report['target_fingerprint'] = fingerprint(value)[:8]
            report['target_matches_pinned'] = fingerprint(value) == pinned_fingerprint(mode)
        report['test_company_prefix'] = TEST_COMPANY_PREFIX if mode == 'TEST' else None
        # Same check execute() runs before any client is built.
        target_spreadsheet_id(mode)
        report['config_ok'] = True
    except ManagerError as e:
        report['config_error'] = str(e)
    return report

def today_jakarta():
    # UTC+7 fixed offset from application_manager (no tzdata); the server's own timezone is irrelevant.
    return datetime.now(JAKARTA).date().isoformat()

def with_default_applied_date(operation, args):
    """Owner rule: create with status Applied and no applied_date gets today's date (UTC+7).

    Returns (args, defaults). Never touches update or other statuses, never overrides a date the
    model sent (a non-blank but invalid date is left for the manager to reject), and never mutates
    the caller's dict. Runs before the manager, so the value passes the manager's normal validation.
    """
    data = args.get('data') if operation == 'create_application' else None
    if not isinstance(data, dict) or normalize(data.get('status')) != 'applied' or normalize(data.get('applied_date')):
        return args, {}
    today = today_jakarta()
    return {**args, 'data': {**data, 'applied_date': today}}, {'applied_date': today}

def with_default_last_update(operation, args, manager):
    """Owner rule: a create, or an update that really changes a value, stamps last_update (today, UTC+7).

    A last_update the caller sent is never replaced (on update, even "" counts as sent). Whether an update
    changes anything is decided from the manager's own dry-run (same cleaning and validation as the real
    write) against the current row, so a no-op update leaves last_update alone.
    """
    if operation == 'create_application':
        key = 'data'
        if normalize(args[key].get('last_update')):
            return args, {}
    elif operation == 'update_application':
        key = 'changes'
        if 'last_update' in args[key]:
            return args, {}
        preview = manager.update_application(**{**args, 'dry_run': True})
        if preview.get('status') != 'dry_run':
            return args, {}                      # ambiguous / not found / conflict: the real call reports it
        current = {r['row']: r for r in manager.list_applications()}.get(preview['row'], {})
        if all((current.get(k) or '') == (v or '') for k, v in preview['changes'].items()):
            return args, {}
    else:
        return args, {}
    today = today_jakarta()
    return {**args, key: {**args[key], 'last_update': today}}, {'last_update': today}

@contextmanager
def write_lock():
    # Same fixed lock for every worker on this host, including separate Hermes processes.
    import msvcrt
    with open(LOCK_PATH, 'a+b') as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b'0'); lock.flush()
        deadline = time.monotonic() + 120
        while True:
            try:
                lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1); break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ManagerError('lock_timeout', 'Write lock timed out.')
                time.sleep(.1)
        try: yield
        finally:
            lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

def validate(operation, args):
    if operation not in SPECS or not isinstance(args, dict):
        raise ManagerError('validation_error','Invalid operation or arguments.')
    _,props,required = SPECS[operation]
    if set(args)-set(props) or any(k not in args for k in required):
        raise ManagerError('validation_error','Unknown or missing tool argument.')
    for key,value in args.items():
        if key in ('data','changes'):
            if not isinstance(value,dict) or not value or set(value)-set(FIELDS) or any(not isinstance(v,str) for v in value.values()):
                raise ManagerError('validation_error','Invalid application fields.')
            if key=='data' and not {'company','position'} <= set(value):
                raise ManagerError('validation_error','Company and position are required.')
        elif key=='dry_run':
            if not isinstance(value,bool): raise ManagerError('validation_error','dry_run must be boolean.')
        elif key=='days':
            if isinstance(value,bool) or not isinstance(value,int) or not 0<=value<=3650: raise ManagerError('validation_error','Invalid days.')
        elif not isinstance(value,str) or not value.strip():
            raise ManagerError('validation_error',f'{key} must be non-empty text.')

PROPOSAL_ARGUMENTS={'apply_proposal':('proposal_id','code'),'decline_proposal':('proposal_id',)}

def execute_proposal(operation,args,manager=None,deps=None):
    """Email-proposal approval. The model supplies a number (and a code to apply) and nothing else: there is no status,
    row or company parameter anywhere on this path. Values are checked by the proposals module; the result never carries the code."""
    if not isinstance(args,dict) or set(args)!=set(PROPOSAL_ARGUMENTS[operation]):
        raise ManagerError('validation_error','Unknown or missing tool argument.')
    import careerpilot_mail_proposals as proposals     # imported here: that module itself imports this one
    if os.environ.get('CAREERPILOT_MAIL_DIR','').strip() and operator_mode()=='PRODUCTION':
        result=proposals.answer('DEMO_DIR_IN_PRODUCTION')
    else:
        if deps is None:
            deps=proposals.Deps(**({} if manager is None else {'manager_factory':lambda target: manager,
                                                               'writer':lambda company,position,status,row: proposals.write_status(company,position,status,row,manager)}))
        result=(proposals.apply_proposal(deps,args['proposal_id'],args['code']) if operation=='apply_proposal'
                else proposals.decline_proposal(deps,args['proposal_id']))
    if result['ok']:
        return {'success':True,'operation':operation,'data':{'code':result['code'],'message':result['message']}}
    return {'success':False,'operation':operation,'error':{'code':result['code'],'message':result['message']}}

def execute(operation,args,manager=None,deps=None):
    try:
        # Configuration first: nothing below runs, and no client is built, unless it is valid.
        mode=operator_mode()
        if operation in PROPOSAL_ARGUMENTS:
            return execute_proposal(operation,args,manager,deps)
        sandbox=mode=='TEST'
        # An injected manager (unit tests only; __main__ never passes one) has no real target.
        target=target_spreadsheet_id(mode) if manager is None else None
        # Field whitelist is validate()'s: every writable field, nothing else (no formula columns).
        validate(operation,args)
        if sandbox:
            check_test_arguments(args)
            if os.environ.get('CAREERPILOT_VERIFY_FAILURE')=='1':
                raise RuntimeError('Injected TEST verification failure')
        args,defaults=with_default_applied_date(operation,args)
        if manager is None:
            manager=ApplicationManager.from_env(spreadsheet_id=target)
            # Defence in depth: the client must point at exactly the verified target.
            if manager.spreadsheet_id != target:
                raise config_error('Invalid configuration: spreadsheet target changed during client setup.')
        if operation not in ('create_application','update_application'):
            if sandbox and operation == 'get_application_summary':
                records=test_rows(manager.list_applications())
                data={'total':len(records),'by_status':dict(Counter(r['status'] or 'Unspecified' for r in records)),
                      'by_type':dict(Counter(r['type'] or 'Unspecified' for r in records))}
            else:
                data=getattr(manager,operation)(**args)
                if sandbox:
                    data=test_rows(data)
            return {'success':True,'operation':operation,'data':data}
        with write_lock():
            args,stamped=with_default_last_update(operation,args,manager)
            defaults={**defaults,**stamped}
            result=getattr(manager,operation)(**args)
            status=result.get('status')
            if status not in ('created','updated','dry_run'):
                candidates=result.get('candidates',[])
                if sandbox:
                    candidates=test_rows(candidates)
                return {'success':False,'operation':operation,'error':{'code':status.upper(),'message':result.get('message',status)},'candidates':candidates}
            if status!='dry_run':
                records=manager.list_applications()
                matching=[r for r in records if r['row']==result['row']]
                if len(matching)!=1 or any((matching[0].get(k) or '') != (v or '') for k,v in result['changes'].items()):
                    return {'success':False,'operation':operation,'error':{'code':'WRITE_UNCONFIRMED','message':'Write could not be verified; inspect spreadsheet before retrying.'}}
            response={'success':True,'operation':operation,'data':result}
            if defaults: response['defaults_applied']=defaults   # so the model tells the user
            return response
    except ManagerError as e:
        code='PERMISSION_ERROR' if e.code=='api_error' and ('HTTP 403' in str(e) or 'HTTP 401' in str(e)) else e.code.upper()
        return {'success':False,'operation':operation,'error':{'code':code,'message':str(e)}}
    except Exception:
        return {'success':False,'operation':operation,'error':{'code':'UNEXPECTED_ERROR','message':'Operation failed; inspect spreadsheet before retrying a write.'}}

def main(argv):
    if argv == ['--selfcheck']:
        report = selfcheck()
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 0 if report['config_ok'] else 1
    # Tool path used by the Hermes plugin: one JSON request on stdin, always exit 0.
    try:
        request=json.load(sys.stdin)
        print(json.dumps(execute(request.get('operation'),request.get('args')),ensure_ascii=True))
    except Exception:
        print(json.dumps({'success':False,'error':{'code':'INVALID_REQUEST','message':'Invalid request.'}}))
    return 0

if __name__=='__main__':
    # Run through the importable module so the process holds a single copy of its state.
    import careerpilot_tool_worker
    raise SystemExit(careerpilot_tool_worker.main(sys.argv[1:]))
