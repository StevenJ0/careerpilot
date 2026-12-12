import json
import subprocess
import sys
import time
import types
import unittest
from unittest.mock import Mock, patch

from datetime import datetime, timedelta, timezone
import hashlib
import io
import os
from pathlib import Path
import tempfile

import hermes_plugin
import careerpilot_tool_worker as worker
from careerpilot_tool_worker import execute
from application_manager import ApplicationManager, JAKARTA, ManagerError, WRITABLE
import fake_sheets

# Fake IDs exist only in tests; their fingerprints are computed here, independently of the worker.
FAKE_TEST_ID='FAKE-test-sheet-id-for-unit-tests-only-0001'
FAKE_PRODUCTION_ID='FAKE-prod-sheet-id-for-unit-tests-only-0002'
OLD_FIXTURE='CareerPilot Synthetic QA 20261203'
def sha256(value): return hashlib.sha256(value.encode('utf-8')).hexdigest()

def isolated_env(**values):
    """Patch os.environ: drop every CAREERPILOT_* from the real process, then set only `values`."""
    env={k:v for k,v in os.environ.items() if not k.startswith('CAREERPILOT_')}
    env.update(values)
    return patch.dict('os.environ',env,clear=True)

def in_days(n): return (datetime.now(JAKARTA).date()+timedelta(days=n)).isoformat()

def sheet_records():
    """Mixed sheet: sandbox rows ('Contoh ...', any case/spacing) and rows that must never leak."""
    return [
        {'company':'Contoh Grab','position':'Engineer','status':'Applied','type':'Internship','interview_date':in_days(2)},
        {'company':'Contoh Grab','position':'Analyst','status':'Screening','type':'Full-time','notes':'catatan lama'},
        {'company':'CONTOH   shopee','position':'Designer','status':'Interview','follow_up_date':in_days(3)},
        {'company':'Real Corp','position':'Secret Role','status':'Offer','notes':'PRIVATE-NOTE','interview_date':in_days(1)},
        {'company':'Contohan Corp','position':'Leak','status':'Applied','test_deadline':in_days(4)},
        {'company':OLD_FIXTURE,'position':'Old fixture','status':'Applied'},
    ]
LEAKS=('Real Corp','PRIVATE-NOTE','Secret Role','Contohan','Leak',OLD_FIXTURE,'Old fixture')

class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.manager=Mock()
        # Dispatch tests use an injected mock manager; a valid mode is still required (fail-closed).
        for p in (isolated_env(CAREERPILOT_TOOL_ENV='PRODUCTION'), patch.object(worker,'ENV_FILE',Path('nonexistent.env'))):
            p.start(); self.addCleanup(p.stop)

    def test_eight_schemas_registered(self):      # six application tools + two email-proposal tools (stage D2)
        ctx=Mock(); hermes_plugin.register(ctx)
        calls=ctx.register_tool.call_args_list
        self.assertEqual(len(calls),8)
        for c in calls:
            spec=c.kwargs
            self.assertEqual(spec['name'],spec['schema']['name'])
            self.assertEqual(spec['toolset'],'careerpilot')
            self.assertFalse(spec['schema']['parameters']['additionalProperties'])
            self.assertNotIn('spreadsheet_id',spec['schema']['parameters']['properties'])

    def test_read_dispatch(self):
        self.manager.find_application.return_value=[{'company':'A'}]
        result=execute('find_application',{'company':'A'},self.manager)
        self.assertTrue(result['success']); self.manager.find_application.assert_called_once_with(company='A')

    def test_create_duplicate_and_update_ambiguity(self):
        for operation,args,status in [('create_application',{'data':{'company':'A','position':'P'}},'duplicate'),('update_application',{'company':'A','changes':{'notes':'x'}},'ambiguous')]:
            getattr(self.manager,operation).return_value={'status':status,'candidates':[{'row':5}]}
            result=execute(operation,args,self.manager)
            self.assertFalse(result['success']); self.assertEqual(result['error']['code'],status.upper()); self.assertEqual(result['candidates'],[{'row':5}])

    def test_update_partial_and_readback(self):
        today=worker.today_jakarta()
        self.manager.update_application.side_effect=lambda **kw: {'status':'dry_run' if kw.get('dry_run') else 'updated','row':5,'changes':kw['changes']}
        self.manager.list_applications.side_effect=[[{'row':5,'notes':'old'}],[{'row':5,'notes':'X','last_update':today}]]
        result=execute('update_application',{'company':'A','changes':{'notes':'X'}},self.manager)
        self.assertTrue(result['success'],result)
        # the manager now sees a preview first, then the real write with last_update added
        self.assertEqual(self.manager.update_application.call_args_list,
                         [unittest.mock.call(company='A',changes={'notes':'X'},dry_run=True),
                          unittest.mock.call(company='A',changes={'notes':'X','last_update':today})])

    def test_write_unverified_is_failure(self):
        self.manager.create_application.return_value={'status':'created','row':5,'changes':{'company':'A'}}
        self.manager.list_applications.return_value=[]
        self.assertEqual(execute('create_application',{'data':{'company':'A','position':'P'}},self.manager)['error']['code'],'WRITE_UNCONFIRMED')

    def test_dry_run_and_validation_are_forwarded(self):
        self.manager.create_application.return_value={'status':'dry_run','row':5,'changes':{}}
        result=execute('create_application',{'data':{'company':'A','position':'P'},'dry_run':True},self.manager)
        self.assertTrue(result['success']); self.manager.list_applications.assert_not_called()
        self.manager.create_application.assert_called_once_with(data={'company':'A','position':'P','last_update':worker.today_jakarta()},dry_run=True)
        self.manager.create_application.side_effect=ManagerError('validation_error','bad status')
        self.assertEqual(execute('create_application',{'data':{'company':'A','position':'P','status':'bad'}},self.manager)['error']['code'],'VALIDATION_ERROR')

    def test_reject_unknown_invalid_and_target_overrides(self):
        for args in ({'company':'A','spreadsheet_id':'production'}, {'company':'A','days':3}, {'company':3}, {'company':''}):
            self.assertEqual(execute('find_application',args,self.manager)['error']['code'],'VALIDATION_ERROR')
        self.manager.find_application.assert_not_called()

    def test_errors_sanitized(self):
        self.manager.list_applications.side_effect=RuntimeError('PRIVATE_TOKEN')
        self.assertNotIn('PRIVATE_TOKEN',json.dumps(execute('list_applications',{},self.manager)))
        self.manager.list_applications.side_effect=ManagerError('api_error','Google Sheets API HTTP 403.')
        self.assertEqual(execute('list_applications',{},self.manager)['error']['code'],'PERMISSION_ERROR')

    def test_handler_passes_hermes_session_environment_to_worker(self):
        agent=types.ModuleType('agent'); agent.__path__=[]
        env_module=types.ModuleType('agent.session_client_env')
        env_module.toolchain_environ=lambda: {'CAREERPILOT_TOOL_ENV':'TEST'}
        result=Mock(returncode=0,stdout='{"success":true}')
        with patch.dict('sys.modules',{'agent':agent,'agent.session_client_env':env_module}), patch('hermes_plugin.subprocess.run',return_value=result) as run:
            self.assertTrue(json.loads(hermes_plugin.handler('list_applications')({}))['success'])
            self.assertEqual(run.call_args.kwargs['env'],{'CAREERPILOT_TOOL_ENV':'TEST'})

    def test_lock_serializes_separate_processes(self):
        code='from careerpilot_tool_worker import write_lock; import time,sys;\nwith write_lock():\n print("locked",flush=True); time.sleep(0.7)'
        a=subprocess.Popen([sys.executable,'-B','-u','-c',code],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            self.assertEqual(a.stdout.readline().strip(),'locked')
            before=time.monotonic()
            b=subprocess.run([sys.executable,'-B','-u','-c',code],capture_output=True,text=True,timeout=10)
            self.assertEqual(b.returncode,0,b.stderr)
            self.assertGreater(time.monotonic()-before,1.0)
        finally:
            a.communicate(timeout=10)

class IsolatedWorkerCase(unittest.TestCase):
    """Fake pinned IDs, no real .env, and spies proving no Sheets client is ever built."""
    VALID_TEST={'CAREERPILOT_TOOL_ENV':'TEST','CAREERPILOT_TEST_SPREADSHEET_ID':FAKE_TEST_ID}
    VALID_PRODUCTION={'CAREERPILOT_TOOL_ENV':'PRODUCTION','CAREERPILOT_SPREADSHEET_ID':FAKE_PRODUCTION_ID}

    def setUp(self):
        self.from_env=Mock(); self.build_service=Mock()
        patches=[patch.object(worker,'TEST_ID_SHA256',sha256(FAKE_TEST_ID)),
                 patch.object(worker,'PRODUCTION_ID_SHA256',sha256(FAKE_PRODUCTION_ID)),
                 patch.object(worker,'ENV_FILE',Path('nonexistent.env')),
                 patch('careerpilot_tool_worker.ApplicationManager.from_env',self.from_env),
                 patch('application_manager.build_service',self.build_service)]
        for p in patches: p.start(); self.addCleanup(p.stop)

    def run_worker(self,env,operation='list_applications',args=None):
        with isolated_env(**env):
            return execute(operation,{} if args is None else args)

class WorkerConfigTests(IsolatedWorkerCase):
    """Fail-closed configuration: checked before any Sheets client is built or data is read."""
    def assert_config_error(self,result,variable,*secrets):
        self.assertFalse(result['success'])
        self.assertEqual(result['error']['code'],'CONFIGURATION_ERROR')
        self.assertIn(variable,result['error']['message'])
        for secret in secrets: self.assertNotIn(secret,json.dumps(result))
        self.from_env.assert_not_called(); self.build_service.assert_not_called()

    def test_each_missing_variable_is_named_and_no_client_is_built(self):
        cases=[(self.VALID_TEST,'CAREERPILOT_TOOL_ENV'),(self.VALID_TEST,'CAREERPILOT_TEST_SPREADSHEET_ID'),
               (self.VALID_PRODUCTION,'CAREERPILOT_TOOL_ENV'),(self.VALID_PRODUCTION,'CAREERPILOT_SPREADSHEET_ID')]
        for base,missing in cases:
            with self.subTest(mode=base['CAREERPILOT_TOOL_ENV'],missing=missing):
                env={k:v for k,v in base.items() if k!=missing}
                for operation,args in (('list_applications',{}),('create_application',{'data':{'company':'Contoh A','position':'P'}})):
                    self.assert_config_error(self.run_worker(env,operation,args),missing)

    def test_empty_variable_counts_as_missing(self):
        self.assert_config_error(self.run_worker({**self.VALID_TEST,'CAREERPILOT_TOOL_ENV':'  '}),'CAREERPILOT_TOOL_ENV')
        self.assert_config_error(self.run_worker({**self.VALID_TEST,'CAREERPILOT_TEST_SPREADSHEET_ID':''}),'CAREERPILOT_TEST_SPREADSHEET_ID')

    def test_invalid_mode_is_rejected_without_echoing_it(self):
        self.assert_config_error(self.run_worker({**self.VALID_TEST,'CAREERPILOT_TOOL_ENV':'STAGING-X1'}),'CAREERPILOT_TOOL_ENV','STAGING-X1')

    def test_target_hash_mismatch_is_rejected_without_echoing_ids(self):
        # TEST mode pointed at the production sheet, and production pointed at the TEST sheet.
        self.assert_config_error(self.run_worker({**self.VALID_TEST,'CAREERPILOT_TEST_SPREADSHEET_ID':FAKE_PRODUCTION_ID}),
                                 'CAREERPILOT_TEST_SPREADSHEET_ID',FAKE_PRODUCTION_ID)
        self.assert_config_error(self.run_worker({**self.VALID_PRODUCTION,'CAREERPILOT_SPREADSHEET_ID':FAKE_TEST_ID}),
                                 'CAREERPILOT_SPREADSHEET_ID',FAKE_TEST_ID)

    def test_pinned_hashes_are_not_weakened(self):
        # Without the test patches, the real pinned fingerprints must reject the fake IDs.
        with patch.object(worker,'TEST_ID_SHA256',ORIGINAL_HASHES['TEST']), patch.object(worker,'PRODUCTION_ID_SHA256',ORIGINAL_HASHES['PRODUCTION']):
            self.assert_config_error(self.run_worker(self.VALID_TEST),'CAREERPILOT_TEST_SPREADSHEET_ID')
            self.assert_config_error(self.run_worker(self.VALID_PRODUCTION),'CAREERPILOT_SPREADSHEET_ID')
        for value in ORIGINAL_HASHES.values():
            self.assertRegex(value,r'^[0-9a-f]{64}$')

    def test_valid_test_mode_uses_verified_target(self):
        m=Mock(); m.spreadsheet_id=FAKE_TEST_ID; m.list_applications.return_value=[]
        self.from_env.return_value=m
        self.assertTrue(self.run_worker(self.VALID_TEST)['success'])
        self.from_env.assert_called_once_with(spreadsheet_id=FAKE_TEST_ID)

    def test_valid_production_mode_uses_verified_target(self):
        m=Mock(); m.spreadsheet_id=FAKE_PRODUCTION_ID; m.list_applications.return_value=[]
        self.from_env.return_value=m
        self.assertTrue(self.run_worker(self.VALID_PRODUCTION)['success'])
        self.from_env.assert_called_once_with(spreadsheet_id=FAKE_PRODUCTION_ID)

    def test_client_pointing_elsewhere_reads_nothing(self):
        m=Mock(); m.spreadsheet_id=FAKE_PRODUCTION_ID; self.from_env.return_value=m
        result=self.run_worker(self.VALID_TEST)
        self.assertEqual(result['error']['code'],'CONFIGURATION_ERROR'); self.assertNotIn(FAKE_PRODUCTION_ID,json.dumps(result))
        m.list_applications.assert_not_called()

    def test_ids_may_come_from_env_file_but_mode_may_not(self):
        with tempfile.TemporaryDirectory() as folder:
            env_file=Path(folder)/'.env'
            env_file.write_text(f'CAREERPILOT_TEST_SPREADSHEET_ID={FAKE_TEST_ID}\nCAREERPILOT_TOOL_ENV=TEST\n',encoding='utf-8')
            with patch.object(worker,'ENV_FILE',env_file):
                self.assert_config_error(self.run_worker({}),'CAREERPILOT_TOOL_ENV')
                m=Mock(); m.spreadsheet_id=FAKE_TEST_ID; m.list_applications.return_value=[]; self.from_env.return_value=m
                self.assertTrue(self.run_worker({'CAREERPILOT_TOOL_ENV':'TEST'})['success'])
                self.from_env.assert_called_once_with(spreadsheet_id=FAKE_TEST_ID)

    def test_fingerprint_is_sha256_of_stripped_id(self):
        self.assertEqual(worker.fingerprint(f'  {FAKE_TEST_ID}\n'),sha256(FAKE_TEST_ID))

class SandboxTests(IsolatedWorkerCase):
    """TEST mode sandbox ('Contoh ' prefix) on the real ApplicationManager over an in-memory sheet."""
    def setUp(self):
        super().setUp()
        self.sheet=fake_sheets.FakeSheets(fake_sheets.grid(sheet_records()))
        self.from_env.side_effect=lambda spreadsheet_id: ApplicationManager(self.sheet,spreadsheet_id,write_service=self.sheet)

    def tool(self,operation,args=None,env=None):
        return self.run_worker(self.VALID_TEST if env is None else env,operation,args)

    def assert_rejected_before_manager(self,result):
        self.assertEqual(result['error']['code'],'VALIDATION_ERROR',result)
        self.from_env.assert_not_called(); self.assertEqual(self.sheet.writes,[])

    def assert_no_leak(self,result):
        text=json.dumps(result)
        for leak in LEAKS: self.assertNotIn(leak,text)

    def test_single_comparator(self):
        for value in ('Contoh Grab','contoh grab','  CONTOH   Grab ','Contoh\tGrab','Contoh X'):
            self.assertTrue(worker.is_test_company(value),value)
        for value in ('Acme Corp','Contoh','Contoh ','ContohGrab','Contohan Corp','X Contoh Grab','Con​toh Grab',OLD_FIXTURE,None,5,''):
            self.assertFalse(worker.is_test_company(value),value)

    def test_create_contoh_with_status_and_applied_date(self):
        data={'company':'Contoh Tokopedia','position':'Intern','status':'Applied','type':'Internship','applied_date':'2026-12-06'}
        result=self.tool('create_application',{'data':data})
        self.assertTrue(result['success'],result); self.assertEqual(result['data']['status'],'created')
        self.assertEqual(len(self.sheet.writes),1)
        found=self.tool('find_application',{'company':'contoh tokopedia'})['data']
        self.assertEqual([(r['position'],r['status'],r['applied_date']) for r in found],[('Intern','Applied','2026-12-06')])
        self.assertEqual(set(self.sheet.spreadsheet_ids),{FAKE_TEST_ID})

    def test_update_interview_date_on_contoh(self):
        args={'company':'Contoh Grab','position':'Engineer','changes':{'interview_date':'2026-12-10','notes':'HR call'}}
        result=self.tool('update_application',args)
        self.assertTrue(result['success'],result); self.assertEqual(result['data']['status'],'updated')
        row=self.tool('find_application',{'company':'Contoh Grab','position':'Engineer'})['data'][0]
        self.assertEqual((row['interview_date'],row['notes']),('2026-12-10','HR call'))

    def test_empty_string_clears_a_field_but_not_company_or_position(self):
        args={'company':'Contoh Grab','position':'Analyst','changes':{'notes':''}}
        self.assertTrue(self.tool('update_application',args)['success'])
        self.assertIsNone(self.tool('find_application',{'company':'Contoh Grab','position':'Analyst'})['data'][0]['notes'])
        writes=len(self.sheet.writes)
        for field in ('company','position'):
            result=self.tool('update_application',{'company':'Contoh Grab','position':'Analyst','changes':{field:''}})
            self.assertEqual(result['error']['code'],'VALIDATION_ERROR',field)
        self.assertEqual(len(self.sheet.writes),writes)

    def test_company_without_prefix_rejected_before_manager(self):
        for company in ('Acme Corp','Real Corp','Contohan Corp','Contoh',OLD_FIXTURE):
            with self.subTest(company=company):
                self.assert_rejected_before_manager(self.tool('find_application',{'company':company}))
                self.assert_rejected_before_manager(self.tool('list_applications',{'company':company}))
                self.assert_rejected_before_manager(self.tool('create_application',{'data':{'company':company,'position':'P'}}))
                self.assert_rejected_before_manager(self.tool('update_application',{'company':company,'changes':{'notes':'x'}}))
        # Renaming a sandbox row out of the sandbox is also refused.
        self.assert_rejected_before_manager(self.tool('update_application',{'company':'Contoh Grab','position':'Engineer','changes':{'company':'Acme Corp'}}))

    def test_case_and_whitespace_are_consistent_on_every_path(self):
        variants=('Contoh Grab','contoh grab','  CONTOH   Grab ')
        rows=[self.tool('find_application',{'company':v})['data'] for v in variants]
        self.assertEqual(len(rows[0]),2); self.assertTrue(all(r==rows[0] for r in rows))
        listed=[self.tool('list_applications',{'company':v})['data'] for v in variants]
        self.assertTrue(all(r==rows[0] for r in listed))
        # A stored row with odd case/spacing is inside the sandbox for reads, counts and deadlines.
        self.assertIn('CONTOH   shopee',[r['company'] for r in self.tool('list_applications')['data']])
        self.assertIn('CONTOH   shopee',[d['company'] for d in self.tool('get_upcoming_deadlines',{'days':30})['data']])
        # Duplicate detection uses the same comparison: a case/space variant is a DUPLICATE, not a new row.
        dup=self.tool('create_application',{'data':{'company':' contoh  GRAB','position':'engineer'}})
        self.assertEqual(dup['error']['code'],'DUPLICATE'); self.assertEqual(self.sheet.writes,[])

    def test_reads_never_leak_non_contoh_rows(self):
        listed=self.tool('list_applications'); self.assert_no_leak(listed)
        self.assertEqual(len(listed['data']),3)
        summary=self.tool('get_application_summary'); self.assert_no_leak(summary)
        self.assertEqual(summary['data'],{'total':3,'by_status':{'Applied':1,'Screening':1,'Interview':1},
                                          'by_type':{'Internship':1,'Full-time':1,'Unspecified':1}})
        deadlines=self.tool('get_upcoming_deadlines',{'days':30}); self.assert_no_leak(deadlines)
        self.assertEqual(sorted(d['company'] for d in deadlines['data']),['CONTOH   shopee','Contoh Grab'])
        for status in ('Offer','Applied'):
            self.assert_no_leak(self.tool('list_applications',{'status':status}))

    def test_duplicate_and_ambiguous_are_returned_and_write_nothing(self):
        dup=self.tool('create_application',{'data':{'company':'Contoh Grab','position':'Engineer','status':'Applied'}})
        self.assertEqual(dup['error']['code'],'DUPLICATE'); self.assertEqual([c['position'] for c in dup['candidates']],['Engineer'])
        amb=self.tool('update_application',{'company':'Contoh Grab','changes':{'notes':'x'}})
        self.assertEqual(amb['error']['code'],'AMBIGUOUS'); self.assertEqual(len(amb['candidates']),2)
        self.assert_no_leak(dup); self.assert_no_leak(amb); self.assertEqual(self.sheet.writes,[])

    def test_candidates_from_manager_are_filtered_too(self):
        m=Mock(); m.create_application.return_value={'status':'duplicate','candidates':[
            {'company':'Contoh A','position':'P','row':5},{'company':'Real Corp','notes':'PRIVATE-NOTE','row':6},{'row':7}]}
        with isolated_env(**self.VALID_TEST):
            result=execute('create_application',{'data':{'company':'Contoh A','position':'P'}},m)
        self.assertEqual(result['candidates'],[{'company':'Contoh A','position':'P','row':5}])

    def test_rows_without_company_are_dropped(self):
        m=Mock(); m.get_upcoming_deadlines.return_value=[{'row':9,'kind':'interview_date'},{'company':'Contoh A','row':5}]
        with isolated_env(**self.VALID_TEST):
            self.assertEqual(execute('get_upcoming_deadlines',{},m)['data'],[{'company':'Contoh A','row':5}])

    def test_field_whitelist_is_every_writable_field_and_nothing_else(self):
        self.assertEqual(tuple(hermes_plugin.FIELDS),WRITABLE)
        for field in WRITABLE:
            self.assertNotIn(field,('next_date','time_alert'))
        for changes in ({'next_date':'2026-12-10'},{'time_alert':'x'},{'spreadsheet_id':FAKE_PRODUCTION_ID},{'row':'5'}):
            with self.subTest(changes=changes):
                self.assert_rejected_before_manager(self.tool('update_application',{'company':'Contoh Grab','position':'Engineer','changes':changes}))

    def test_dropdown_and_date_validation_unchanged(self):
        bad_status=self.tool('create_application',{'data':{'company':'Contoh Gojek','position':'Intern','status':'Magang'}})
        self.assertEqual(bad_status['error']['code'],'VALIDATION_ERROR')
        for option in fake_sheets.OPTIONS['status']: self.assertIn(option,bad_status['error']['message'])
        bad_date=self.tool('update_application',{'company':'Contoh Grab','position':'Engineer','changes':{'interview_date':'10 Desember'}})
        self.assertEqual(bad_date['error']['code'],'VALIDATION_ERROR'); self.assertEqual(self.sheet.writes,[])

    def test_verify_company_is_no_longer_a_requirement_or_a_bypass(self):
        self.assertTrue(self.tool('list_applications')['success'])   # VALID_TEST has no VERIFY_COMPANY
        self.from_env.reset_mock()   # the successful call above legitimately built a manager
        stale={**self.VALID_TEST,'CAREERPILOT_VERIFY_COMPANY':'Real Corp'}
        self.assert_rejected_before_manager(self.tool('find_application',{'company':'Real Corp'},env=stale))
        self.assert_no_leak(self.tool('list_applications',env=stale))

    def test_production_is_not_filtered(self):
        self.from_env.side_effect=lambda spreadsheet_id: ApplicationManager(self.sheet,spreadsheet_id,write_service=self.sheet)
        listed=self.tool('list_applications',env=self.VALID_PRODUCTION)
        self.assertEqual(len(listed['data']),6); self.assertIn('PRIVATE-NOTE',json.dumps(listed))
        self.assertTrue(self.tool('find_application',{'company':'Real Corp'},env=self.VALID_PRODUCTION)['success'])
        self.assertEqual(self.tool('get_application_summary',env=self.VALID_PRODUCTION)['data']['total'],6)
        created=self.tool('create_application',{'data':{'company':'Contoh Grab','position':'Intern'}},env=self.VALID_PRODUCTION)
        self.assertTrue(created['success'],created)
        self.assertEqual(set(self.sheet.spreadsheet_ids),{FAKE_PRODUCTION_ID})

    def test_injected_failure_only_in_test_mode(self):
        self.assertEqual(self.tool('list_applications',env={**self.VALID_TEST,'CAREERPILOT_VERIFY_FAILURE':'1'})['error']['code'],'UNEXPECTED_ERROR')
        self.assertTrue(self.tool('list_applications',env={**self.VALID_PRODUCTION,'CAREERPILOT_VERIFY_FAILURE':'1'})['success'])

class FixedClock(datetime):
    """2026-12-05 20:00 UTC: still the 5th in UTC, already 03:00 on the 6th in UTC+7."""
    @classmethod
    def now(cls,tz=None):
        return datetime(2026,12,5,20,0,tzinfo=timezone.utc).astimezone(tz)

class DefaultAppliedDateTests(IsolatedWorkerCase):
    """Owner rule: create + status Applied + no applied_date -> today (UTC+7), filled before the manager."""
    TODAY='2026-12-06'

    def setUp(self):
        super().setUp()
        self.sheet=fake_sheets.FakeSheets(fake_sheets.grid(sheet_records()))
        self.from_env.side_effect=lambda spreadsheet_id: ApplicationManager(self.sheet,spreadsheet_id,write_service=self.sheet)
        clock=patch.object(worker,'datetime',FixedClock); clock.start(); self.addCleanup(clock.stop)

    def create(self,data,env=None,**extra):
        return self.run_worker(env or self.VALID_TEST,'create_application',{'data':data,**extra})

    def find(self,company,env=None):
        return self.run_worker(env or self.VALID_TEST,'find_application',{'company':company})['data']

    def wrote_applied_date(self):
        return any(i['range'].startswith('Applications!H') for w in self.sheet.writes for i in w['data'])

    def test_clock_is_utc_plus_7_not_utc(self):
        self.assertEqual(worker.today_jakarta(),self.TODAY)
        self.assertNotEqual(self.TODAY,FixedClock.now(timezone.utc).date().isoformat())

    def test_default_is_filled_written_and_reported(self):
        result=self.create({'company':'Contoh Tokopedia','position':'Intern','status':'Applied','type':'Internship'})
        self.assertTrue(result['success'],result)
        self.assertEqual(result['data']['changes']['applied_date'],self.TODAY)
        self.assertEqual(result['defaults_applied'],{'applied_date':self.TODAY,'last_update':self.TODAY})
        self.assertEqual(self.find('Contoh Tokopedia')[0]['applied_date'],self.TODAY)

    def test_status_is_matched_after_normalization(self):
        for i,status in enumerate((' applied ','APPLIED','Applied')):
            result=self.create({'company':f'Contoh Co{i}','position':'P','status':status})
            self.assertEqual(result['data']['changes']['applied_date'],self.TODAY,status)

    def test_date_from_the_model_always_wins(self):
        result=self.create({'company':'Contoh Gojek','position':'P','status':'Applied','applied_date':'2026-12-01'})
        self.assertEqual(result['data']['changes']['applied_date'],'2026-12-01')
        self.assertEqual(result['defaults_applied'],{'last_update':self.TODAY})   # only last_update is defaulted
        self.assertEqual(self.find('Contoh Gojek')[0]['applied_date'],'2026-12-01')

    def test_blank_date_counts_as_not_filled(self):
        for i,blank in enumerate(('','   ')):
            result=self.create({'company':f'Contoh Blank{i}','position':'P','status':'Applied','applied_date':blank})
            self.assertEqual(result['data']['changes']['applied_date'],self.TODAY)

    def test_invalid_date_from_the_model_is_rejected_not_replaced(self):
        result=self.create({'company':'Contoh Bad','position':'P','status':'Applied','applied_date':'10 Desember'})
        self.assertEqual(result['error']['code'],'VALIDATION_ERROR'); self.assertNotIn('defaults_applied',result)
        self.assertEqual(self.sheet.writes,[])

    def test_other_statuses_and_no_status_get_no_date(self):
        for i,status in enumerate(('Draft','Interview','On Hold',None)):
            data={'company':f'Contoh Other{i}','position':'P',**({'status':status} if status else {})}
            result=self.create(data)
            self.assertTrue(result['success'],(status,result)); self.assertNotIn('applied_date',result['data']['changes'])
            self.assertNotIn('applied_date',result.get('defaults_applied',{})); self.assertIsNone(self.find(f'Contoh Other{i}')[0]['applied_date'])
        self.assertFalse(self.wrote_applied_date())

    def test_update_never_gets_a_default_date(self):
        result=self.run_worker(self.VALID_TEST,'update_application',
                               {'company':'Contoh Grab','position':'Analyst','changes':{'status':'Applied'}})
        self.assertTrue(result['success'],result); self.assertEqual(result['data']['changes'],{'status':'Applied','last_update':self.TODAY})
        self.assertEqual(result['defaults_applied'],{'last_update':self.TODAY}); self.assertFalse(self.wrote_applied_date())
        self.assertIsNone(self.find('Contoh Grab')[1]['applied_date'])

    def test_works_in_production_and_the_sandbox_still_applies_in_test(self):
        prod=self.create({'company':'Acme Indonesia','position':'Intern','status':'Applied'},env=self.VALID_PRODUCTION)
        self.assertTrue(prod['success'],prod); self.assertEqual(prod['defaults_applied'],{'applied_date':self.TODAY,'last_update':self.TODAY})
        self.assertEqual(self.find('Acme Indonesia',env=self.VALID_PRODUCTION)[0]['applied_date'],self.TODAY)
        self.from_env.reset_mock(); writes=len(self.sheet.writes)
        rejected=self.create({'company':'Acme Indonesia','position':'Intern 2','status':'Applied'})   # TEST mode
        self.assertEqual(rejected['error']['code'],'VALIDATION_ERROR')
        self.from_env.assert_not_called(); self.assertEqual(len(self.sheet.writes),writes)

    def test_dry_run_previews_the_date_and_writes_nothing(self):
        result=self.create({'company':'Contoh Preview','position':'P','status':'Applied'},dry_run=True)
        self.assertEqual(result['data']['status'],'dry_run'); self.assertEqual(result['data']['changes']['applied_date'],self.TODAY)
        self.assertEqual(result['defaults_applied'],{'applied_date':self.TODAY,'last_update':self.TODAY}); self.assertEqual(self.sheet.writes,[])

    def test_duplicate_writes_nothing_and_reports_no_default(self):
        result=self.create({'company':'contoh grab','position':'engineer','status':'Applied'})
        self.assertEqual(result['error']['code'],'DUPLICATE'); self.assertNotIn('defaults_applied',result)
        self.assertEqual(self.sheet.writes,[])

    def test_manager_receives_the_filled_date_and_callers_args_are_untouched(self):
        m=Mock(); m.create_application.return_value={'status':'dry_run','row':5,'changes':{}}
        args={'data':{'company':'Acme','position':'P','status':'Applied'},'dry_run':True}
        with isolated_env(**self.VALID_PRODUCTION):
            execute('create_application',args,m)
        m.create_application.assert_called_once_with(
            data={'company':'Acme','position':'P','status':'Applied','applied_date':self.TODAY,'last_update':self.TODAY},dry_run=True)
        self.assertEqual(args,{'data':{'company':'Acme','position':'P','status':'Applied'},'dry_run':True})

    def test_other_operations_pass_through_unchanged(self):
        update={'company':'A','changes':{'status':'Applied'}}
        self.assertEqual(worker.with_default_applied_date('update_application',update),(update,{}))
        read={'company':'A'}
        self.assertEqual(worker.with_default_applied_date('find_application',read),(read,{}))

class LastUpdateTests(IsolatedWorkerCase):
    """Owner rule: create, and an update that really changes something, stamp last_update (today, UTC+7)."""
    TODAY='2026-12-06'

    def setUp(self):
        super().setUp()
        self.sheet=fake_sheets.FakeSheets(fake_sheets.grid(sheet_records()))
        self.from_env.side_effect=lambda spreadsheet_id: ApplicationManager(self.sheet,spreadsheet_id,write_service=self.sheet)
        clock=patch.object(worker,'datetime',FixedClock); clock.start(); self.addCleanup(clock.stop)

    def update(self,company,changes,position=None,env=None,**extra):
        args={'company':company,'changes':changes,**({'position':position} if position else {}),**extra}
        return self.run_worker(env or self.VALID_TEST,'update_application',args)

    def create(self,data,env=None,**extra):
        return self.run_worker(env or self.VALID_TEST,'create_application',{'data':data,**extra})

    def row(self,company,position):
        found=self.run_worker(self.VALID_TEST,'find_application',{'company':company,'position':position})['data']
        return found[0]

    def written_columns(self):
        return {i['range'].split('!')[1][0] for w in self.sheet.writes for i in w['data']}

    def test_create_stamps_last_update_and_reports_it(self):
        result=self.create({'company':'Contoh Baru','position':'P'})
        self.assertTrue(result['success'],result)
        self.assertEqual(result['data']['changes']['last_update'],self.TODAY)
        self.assertEqual(result['defaults_applied'],{'last_update':self.TODAY})
        self.assertEqual(self.row('Contoh Baru','P')['last_update'],self.TODAY)

    def test_create_blank_last_update_counts_as_not_sent(self):
        for blank in ('','  '):
            result=self.create({'company':f'Contoh B{len(blank)}','position':'P','last_update':blank})
            self.assertEqual(result['data']['changes']['last_update'],self.TODAY)

    def test_create_with_applied_reports_both_defaults(self):
        result=self.create({'company':'Contoh Both','position':'P','status':'Applied'})
        self.assertEqual(result['defaults_applied'],{'applied_date':self.TODAY,'last_update':self.TODAY})

    def test_update_that_changes_something_stamps_last_update(self):
        result=self.update('Contoh Grab',{'status':'Interview','interview_date':'2026-12-10'},position='Engineer')
        self.assertTrue(result['success'],result)
        self.assertEqual(result['data']['changes'],{'status':'Interview','interview_date':'2026-12-10','last_update':self.TODAY})
        self.assertEqual(result['defaults_applied'],{'last_update':self.TODAY})
        row=self.row('Contoh Grab','Engineer')
        self.assertEqual((row['status'],row['last_update']),('Interview',self.TODAY))

    def test_no_op_update_does_not_touch_last_update(self):
        cases=[{'status':'Screening'},{'status':'  screening '},{'notes':'catatan lama'},{'status':'Screening','notes':'catatan lama'}]
        for changes in cases:
            with self.subTest(changes=changes):
                result=self.update('Contoh Grab',changes,position='Analyst')
                self.assertTrue(result['success'],result)
                self.assertNotIn('last_update',result['data']['changes']); self.assertNotIn('defaults_applied',result)
        self.assertNotIn('S',self.written_columns()); self.assertIsNone(self.row('Contoh Grab','Analyst')['last_update'])

    def test_clearing_an_already_empty_field_is_a_no_op(self):
        result=self.update('Contoh Grab',{'notes':''},position='Engineer')
        self.assertNotIn('last_update',result['data']['changes']); self.assertNotIn('S',self.written_columns())

    def test_one_real_change_among_unchanged_values_stamps(self):
        result=self.update('Contoh Grab',{'status':'Screening','notes':'catatan baru'},position='Analyst')
        self.assertEqual(result['data']['changes']['last_update'],self.TODAY)
        self.assertEqual(self.row('Contoh Grab','Analyst')['last_update'],self.TODAY)

    def test_explicit_last_update_is_respected(self):
        created=self.create({'company':'Contoh Own','position':'P','last_update':'2026-11-30'})
        self.assertEqual(created['data']['changes']['last_update'],'2026-11-30'); self.assertNotIn('defaults_applied',created)
        updated=self.update('Contoh Grab',{'status':'Interview','last_update':'2026-12-01'},position='Engineer')
        self.assertEqual(updated['data']['changes']['last_update'],'2026-12-01'); self.assertNotIn('defaults_applied',updated)
        self.assertEqual(self.row('Contoh Grab','Engineer')['last_update'],'2026-12-01')
        cleared=self.update('Contoh Grab',{'last_update':''},position='Engineer')          # explicit "" is the caller's choice
        self.assertTrue(cleared['success'],cleared); self.assertIsNone(self.row('Contoh Grab','Engineer')['last_update'])

    def test_invalid_explicit_last_update_is_rejected_not_replaced(self):
        result=self.update('Contoh Grab',{'last_update':'kemarin'},position='Engineer')
        self.assertEqual(result['error']['code'],'VALIDATION_ERROR'); self.assertEqual(self.sheet.writes,[])

    def test_formula_columns_are_never_written(self):
        self.create({'company':'Contoh F','position':'P','status':'Applied'})
        self.update('Contoh Grab',{'status':'Interview','interview_date':'2026-12-10'},position='Engineer')
        self.assertTrue(self.written_columns())
        self.assertFalse(self.written_columns() & {'N','O'})
        for field in ('next_date','time_alert'):
            self.assertEqual(self.update('Contoh Grab',{field:'2026-12-10'},position='Engineer')['error']['code'],'VALIDATION_ERROR')

    def test_failed_calls_write_nothing_and_stamp_nothing(self):
        ambiguous=self.update('Contoh Grab',{'status':'Interview'})                 # two Contoh Grab rows, no position
        self.assertEqual(ambiguous['error']['code'],'AMBIGUOUS'); self.assertNotIn('defaults_applied',ambiguous)
        missing=self.update('Contoh Tidak Ada',{'status':'Interview'})
        self.assertEqual(missing['error']['code'],'NOT_FOUND')
        duplicate=self.create({'company':'contoh grab','position':'engineer'})
        self.assertEqual(duplicate['error']['code'],'DUPLICATE'); self.assertNotIn('defaults_applied',duplicate)
        bad=self.update('Contoh Grab',{'status':'Bukan Status'},position='Engineer')
        self.assertEqual(bad['error']['code'],'VALIDATION_ERROR')
        self.assertEqual(self.sheet.writes,[])

    def test_dry_run_previews_last_update_and_writes_nothing(self):
        result=self.update('Contoh Grab',{'status':'Interview'},position='Engineer',dry_run=True)
        self.assertEqual(result['data']['status'],'dry_run'); self.assertEqual(result['data']['changes']['last_update'],self.TODAY)
        self.assertEqual(result['defaults_applied'],{'last_update':self.TODAY}); self.assertEqual(self.sheet.writes,[])
        noop=self.update('Contoh Grab',{'status':'Applied'},position='Engineer',dry_run=True)
        self.assertNotIn('last_update',noop['data']['changes']); self.assertEqual(self.sheet.writes,[])

    def test_sandbox_still_rejects_before_any_preview(self):
        for company in ('Acme Indonesia','Real Corp'):
            result=self.update(company,{'status':'Interview'})
            self.assertEqual(result['error']['code'],'VALIDATION_ERROR')
        self.from_env.assert_not_called(); self.assertEqual(self.sheet.writes,[])

    def test_production_mode_stamps_too_and_uses_utc_plus_7(self):
        result=self.create({'company':'Acme Indonesia','position':'Intern'},env=self.VALID_PRODUCTION)
        self.assertEqual(result['defaults_applied'],{'last_update':self.TODAY})
        self.assertNotEqual(self.TODAY,FixedClock.now(timezone.utc).date().isoformat())

    def test_read_operations_and_callers_args_are_untouched(self):
        for operation,args in (('find_application',{'company':'A'}),('list_applications',{}),('delete_application',{})):
            self.assertEqual(worker.with_default_last_update(operation,args,Mock()),(args,{}))
        m=Mock(); m.update_application.return_value={'status':'dry_run','row':5,'changes':{'status':'X'}}
        m.list_applications.return_value=[{'row':5,'status':'Y'}]
        args={'company':'A','changes':{'status':'X'}}
        new,defaults=worker.with_default_last_update('update_application',args,m)
        self.assertEqual(args,{'company':'A','changes':{'status':'X'}}); self.assertEqual(new['changes'],{'status':'X','last_update':worker.today_jakarta()})

    def test_non_dry_run_preview_status_leaves_the_real_call_to_report_it(self):
        m=Mock(); m.update_application.return_value={'status':'ambiguous','candidates':[]}
        args={'company':'A','changes':{'status':'X'}}
        self.assertEqual(worker.with_default_last_update('update_application',args,m),(args,{}))
        m.list_applications.assert_not_called()


class NoSilentTruncationTests(IsolatedWorkerCase):
    """Finding for the "4 of 5 rows" report: no layer between the sheet and the model caps the row count."""
    def test_every_row_comes_back_through_list_and_summary(self):
        records=[{'company':f'Contoh Firma {n:03d}','position':'P','status':'Applied' if n%2 else 'Draft','type':'Internship'} for n in range(250)]
        sheet=fake_sheets.FakeSheets(fake_sheets.grid(records,empty_rows=2))
        self.from_env.side_effect=lambda spreadsheet_id: ApplicationManager(sheet,spreadsheet_id)
        listed=self.run_worker(self.VALID_TEST,'list_applications')
        self.assertEqual(len(listed['data']),250); self.assertEqual(listed['data'][-1]['row'],254)
        summary=self.run_worker(self.VALID_TEST,'get_application_summary')['data']
        self.assertEqual((summary['total'],summary['by_status']),(250,{'Applied':125,'Draft':125}))
        self.assertNotIn('truncated',json.dumps(listed))

    def test_the_five_row_tracker_from_the_report_is_complete(self):
        names=['Contoh Maju Teknologi','Contoh Kreasi Digital','Contoh Kreasi Digital','Contoh Nusantara','Contoh Smoke Test']
        sheet=fake_sheets.FakeSheets(fake_sheets.grid([{'company':c,'position':f'P{i}','status':'Applied'} for i,c in enumerate(names)]))
        self.from_env.side_effect=lambda spreadsheet_id: ApplicationManager(sheet,spreadsheet_id)
        listed=self.run_worker(self.VALID_TEST,'list_applications')['data']
        self.assertEqual([r['company'] for r in listed],names)
        self.assertEqual(self.run_worker(self.VALID_TEST,'get_application_summary')['data']['total'],5)

    def test_source_has_no_row_cap_in_the_tool_path(self):
        for name in ('careerpilot_tool_worker.py','application_manager.py','hermes_plugin/__init__.py'):
            source=(Path(__file__).parent/name).read_text(encoding='utf-8')
            for needle in ('limit','max_rows','maxResults','pageSize','head(','[:20]','[:10]','[:50]','[:100]'):
                self.assertNotIn(needle,source,(name,needle))

class SelfcheckTests(IsolatedWorkerCase):
    """--selfcheck reports presence and an 8-char fingerprint only; no client, no data, no values."""

    def check(self,env):
        with isolated_env(**env):
            report=worker.selfcheck()
        text=json.dumps(report)
        for secret in (FAKE_TEST_ID,FAKE_PRODUCTION_ID,sha256(FAKE_TEST_ID),sha256(FAKE_PRODUCTION_ID)):
            self.assertNotIn(secret,text)
        self.from_env.assert_not_called(); self.build_service.assert_not_called()
        return report

    def test_valid_test_mode(self):
        r=self.check(self.VALID_TEST)
        self.assertEqual((r['mode'],r['target_variable'],r['config_ok'],r['config_error']),('TEST','CAREERPILOT_TEST_SPREADSHEET_ID',True,None))
        self.assertEqual(r['target_fingerprint'],sha256(FAKE_TEST_ID)[:8]); self.assertTrue(r['target_matches_pinned'])
        self.assertEqual(r['test_company_prefix'],'Contoh ')
        self.assertEqual(r['variables'],{'CAREERPILOT_TOOL_ENV':True,'CAREERPILOT_TEST_SPREADSHEET_ID':True,
                                         'CAREERPILOT_SPREADSHEET_ID':False,'CAREERPILOT_VERIFY_FAILURE':False})

    def test_valid_production_mode(self):
        r=self.check(self.VALID_PRODUCTION)
        self.assertEqual((r['mode'],r['target_variable'],r['config_ok'],r['test_company_prefix']),('PRODUCTION','CAREERPILOT_SPREADSHEET_ID',True,None))
        self.assertEqual(r['target_fingerprint'],sha256(FAKE_PRODUCTION_ID)[:8])

    def test_nothing_configured(self):
        r=self.check({})
        self.assertIsNone(r['mode']); self.assertFalse(r['config_ok']); self.assertIsNone(r['target_fingerprint'])
        self.assertIn('CAREERPILOT_TOOL_ENV',r['config_error']); self.assertFalse(any(r['variables'].values()))

    def test_invalid_mode_is_not_echoed(self):
        r=self.check({**self.VALID_TEST,'CAREERPILOT_TOOL_ENV':'STAGING-X1'})
        self.assertIsNone(r['mode']); self.assertNotIn('STAGING-X1',json.dumps(r))

    def test_mismatched_target_shows_fingerprint_but_fails(self):
        r=self.check({**self.VALID_TEST,'CAREERPILOT_TEST_SPREADSHEET_ID':FAKE_PRODUCTION_ID})
        self.assertEqual(r['target_fingerprint'],sha256(FAKE_PRODUCTION_ID)[:8])
        self.assertFalse(r['target_matches_pinned']); self.assertFalse(r['config_ok'])
        self.assertIn('CAREERPILOT_TEST_SPREADSHEET_ID',r['config_error'])

    def test_retired_verify_company_is_reported_as_unknown(self):
        r=self.check({**self.VALID_TEST,'CAREERPILOT_VERIFY_COMPANY':'Real Corp Z9'})
        self.assertTrue(r['config_ok']); self.assertEqual(r['unknown_variables'],['CAREERPILOT_VERIFY_COMPANY'])
        self.assertNotIn('Real Corp Z9',json.dumps(r))

    def test_unknown_variables_are_listed_by_name_only(self):
        r=self.check({**self.VALID_TEST,'CAREERPILOT_TOOLENV':'PRODUCTION-Q7'})
        self.assertEqual(r['unknown_variables'],['CAREERPILOT_TOOLENV']); self.assertNotIn('PRODUCTION-Q7',json.dumps(r))

    def test_id_in_env_file_counts_as_present(self):
        with tempfile.TemporaryDirectory() as folder:
            env_file=Path(folder)/'.env'; env_file.write_text(f'CAREERPILOT_TEST_SPREADSHEET_ID={FAKE_TEST_ID}\n',encoding='utf-8')
            with patch.object(worker,'ENV_FILE',env_file):
                r=self.check({'CAREERPILOT_TOOL_ENV':'TEST'})
        self.assertTrue(r['variables']['CAREERPILOT_TEST_SPREADSHEET_ID']); self.assertTrue(r['config_ok'])

    def test_main_selfcheck_exit_code_and_no_stdin(self):
        stdin=Mock(); stdin.read.side_effect=AssertionError('stdin must not be read')
        for env,code in ((self.VALID_TEST,0),({},1)):
            out=io.StringIO()
            with isolated_env(**env), patch('sys.stdin',stdin), patch('sys.stdout',out):
                self.assertEqual(worker.main(['--selfcheck']),code)
            self.assertTrue(json.loads(out.getvalue())['selfcheck'])
        self.from_env.assert_not_called(); self.build_service.assert_not_called()

    def test_real_worker_process_selfcheck(self):
        # Both ID variables are set (fake), so the subprocess never falls back to the real .env.
        env={k:v for k,v in os.environ.items() if not k.startswith('CAREERPILOT_')}
        env.update({'CAREERPILOT_TOOL_ENV':'TEST','CAREERPILOT_TEST_SPREADSHEET_ID':FAKE_TEST_ID,
                    'CAREERPILOT_SPREADSHEET_ID':FAKE_PRODUCTION_ID,'PYTHONDONTWRITEBYTECODE':'1',
                    'GOOGLE_APPLICATION_CREDENTIALS':'nonexistent-credential-for-test.json'})
        proc=subprocess.run([sys.executable,'-B',str(Path(worker.__file__)),'--selfcheck'],env=env,capture_output=True,
                            text=True,timeout=60,stdin=subprocess.DEVNULL,cwd=str(Path(worker.__file__).parent))
        self.assertEqual(proc.returncode,1,proc.stderr)   # fake ID never matches the real pinned TEST hash
        report=json.loads(proc.stdout)
        self.assertEqual((report['mode'],report['target_fingerprint'],report['target_matches_pinned']),('TEST',sha256(FAKE_TEST_ID)[:8],False))
        for secret in (FAKE_TEST_ID,FAKE_PRODUCTION_ID): self.assertNotIn(secret,proc.stdout+proc.stderr)

SITECUSTOMIZE='''# Temporary, test-only: exists only inside the integration test's temp folder.
import os, sys
sys.path.insert(0, os.environ["CPTEST_PROJECT"])
import fake_sheets
fake_sheets.install_in_worker_process(os.environ["CPTEST_STATE"])
'''

class PluginWorkerIntegrationTests(unittest.TestCase):
    """hermes_plugin.handler -> real worker subprocess (project .venv python) -> real ApplicationManager.

    Only the Sheets transport is fake. It is installed by a sitecustomize that exists only in this
    test's temporary folder (via PYTHONPATH), so production code carries no test switch. Pins are
    fake, the real .env is hidden, and any real Sheets client raises.
    """
    def setUp(self):
        folder=tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.folder=Path(folder.name)
        (self.folder/'sitecustomize.py').write_text(SITECUSTOMIZE,encoding='utf-8')
        self.state_path=self.folder/'state.json'
        self.state_path.write_text(json.dumps({
            'installed':0,'pins':{'TEST':sha256(FAKE_TEST_ID),'PRODUCTION':sha256(FAKE_PRODUCTION_ID)},
            'env_file':str(self.folder/'no.env'),'resource':fake_sheets.grid(sheet_records()),
            'from_env':[],'writes':[],'spreadsheet_ids':[]}),encoding='utf-8')
        self.calls=0

    def state(self): return json.loads(self.state_path.read_text(encoding='utf-8'))

    def call(self,operation,args,**variables):
        base={k:v for k,v in os.environ.items() if not k.startswith('CAREERPILOT_')}
        env={**base,'PYTHONPATH':str(self.folder),'PYTHONDONTWRITEBYTECODE':'1',
             'CPTEST_PROJECT':str(Path(hermes_plugin.PROJECT)),'CPTEST_STATE':str(self.state_path),**variables}
        agent=types.ModuleType('agent'); agent.__path__=[]
        env_module=types.ModuleType('agent.session_client_env'); env_module.toolchain_environ=lambda: dict(env)
        with patch.dict('sys.modules',{'agent':agent,'agent.session_client_env':env_module}):
            result=json.loads(hermes_plugin.handler(operation)(args))
        self.calls+=1
        # The fake must really have been installed in that worker process (else the test proves nothing).
        self.assertEqual(self.state()['installed'],self.calls,result)
        return result

    TEST_VARS={'CAREERPILOT_TOOL_ENV':'TEST','CAREERPILOT_TEST_SPREADSHEET_ID':FAKE_TEST_ID}

    def test_a_variables_reach_execute_through_the_plugin(self):
        result=self.call('list_applications',{},**self.TEST_VARS)
        self.assertTrue(result['success'],result)
        state=self.state()
        self.assertEqual(state['from_env'],[{'spreadsheet_id':FAKE_TEST_ID,'variables':['CAREERPILOT_TEST_SPREADSHEET_ID','CAREERPILOT_TOOL_ENV']}])
        self.assertEqual(set(state['spreadsheet_ids']),{FAKE_TEST_ID})
        self.assertEqual(len(result['data']),3)
        for leak in LEAKS: self.assertNotIn(leak,json.dumps(result))

    def test_b_missing_variables_give_configuration_error(self):
        for variables,missing in (({},'CAREERPILOT_TOOL_ENV'),({'CAREERPILOT_TOOL_ENV':'TEST'},'CAREERPILOT_TEST_SPREADSHEET_ID'),
                                  ({'CAREERPILOT_TOOL_ENV':'PRODUCTION'},'CAREERPILOT_SPREADSHEET_ID')):
            with self.subTest(missing=missing):
                result=self.call('list_applications',{},**variables)
                self.assertEqual(result['error']['code'],'CONFIGURATION_ERROR'); self.assertIn(missing,result['error']['message'])
        self.assertEqual(self.state()['from_env'],[]); self.assertEqual(self.state()['spreadsheet_ids'],[])

    def test_c_spreadsheet_id_from_model_is_rejected(self):
        for operation,args in (('find_application',{'company':'Contoh Grab','spreadsheet_id':FAKE_PRODUCTION_ID}),
                               ('list_applications',{'spreadsheet_id':FAKE_PRODUCTION_ID}),
                               ('create_application',{'data':{'company':'Contoh X','position':'P','spreadsheet_id':FAKE_PRODUCTION_ID}})):
            with self.subTest(operation=operation):
                result=self.call(operation,args,**self.TEST_VARS)
                self.assertEqual(result['error']['code'],'VALIDATION_ERROR'); self.assertNotIn(FAKE_PRODUCTION_ID,json.dumps(result))
        self.assertEqual(self.state()['from_env'],[]); self.assertEqual(self.state()['writes'],[])

    def test_d_create_valid_contoh_application(self):
        data={'company':'Contoh Tokopedia','position':'Backend Intern','status':'Applied','type':'Internship','applied_date':'2026-12-06'}
        result=self.call('create_application',{'data':data},**self.TEST_VARS)
        self.assertTrue(result['success'],result); self.assertEqual(result['data']['status'],'created')
        self.assertEqual(len(self.state()['writes']),1)
        found=self.call('find_application',{'company':'contoh tokopedia'},**self.TEST_VARS)['data']
        self.assertEqual([(r['position'],r['status'],r['applied_date']) for r in found],[('Backend Intern','Applied','2026-12-06')])

    def test_d_create_applied_gets_todays_date_through_the_real_worker(self):
        today=lambda: datetime.now(JAKARTA).date().isoformat()
        before=today()
        result=self.call('create_application',{'data':{'company':'Contoh Tokopedia','position':'Intern','status':'Applied','type':'Internship'}},**self.TEST_VARS)
        after=today()
        self.assertTrue(result['success'],result)
        date=result['defaults_applied']['applied_date']
        self.assertIn(date,{before,after}); self.assertEqual(result['data']['changes']['applied_date'],date)
        found=self.call('find_application',{'company':'Contoh Tokopedia'},**self.TEST_VARS)['data']
        self.assertEqual(found[0]['applied_date'],date)
        own=self.call('create_application',{'data':{'company':'Contoh Gojek','position':'Intern','status':'Applied','applied_date':'2026-12-01'}},**self.TEST_VARS)
        self.assertEqual(own['data']['changes']['applied_date'],'2026-12-01'); self.assertNotIn('applied_date',own['defaults_applied'])

    def test_d_last_update_is_stamped_by_the_real_worker_only_when_something_changes(self):
        today=lambda: datetime.now(JAKARTA).date().isoformat()
        before=today()
        created=self.call('create_application',{'data':{'company':'Contoh Stempel','position':'Intern'}},**self.TEST_VARS)
        stamp=created['defaults_applied']['last_update']; self.assertIn(stamp,{before,today()})
        self.assertEqual(self.call('find_application',{'company':'Contoh Stempel'},**self.TEST_VARS)['data'][0]['last_update'],stamp)
        noop=self.call('update_application',{'company':'Contoh Stempel','changes':{'position':'Intern'}},**self.TEST_VARS)
        self.assertTrue(noop['success'],noop); self.assertNotIn('defaults_applied',noop)
        own=self.call('update_application',{'company':'Contoh Stempel','changes':{'last_update':'2026-11-30','status':'Draft'}},**self.TEST_VARS)
        self.assertEqual(own['data']['changes']['last_update'],'2026-11-30'); self.assertNotIn('defaults_applied',own)
        changed=self.call('update_application',{'company':'Contoh Stempel','changes':{'status':'Applied'}},**self.TEST_VARS)
        self.assertIn(changed['defaults_applied']['last_update'],{before,today()})

    def test_d_create_validation_errors_name_the_problem(self):
        no_position=self.call('create_application',{'data':{'company':'Contoh Gojek','status':'Applied'}},**self.TEST_VARS)
        self.assertEqual(no_position['error']['code'],'VALIDATION_ERROR'); self.assertIn('position',no_position['error']['message'].lower())
        bad_status=self.call('create_application',{'data':{'company':'Contoh Gojek','position':'Intern','status':'Magang'}},**self.TEST_VARS)
        self.assertEqual(bad_status['error']['code'],'VALIDATION_ERROR')
        for option in fake_sheets.OPTIONS['status']: self.assertIn(option,bad_status['error']['message'])
        self.assertEqual(self.state()['writes'],[])

    def test_d_duplicate_and_ambiguous_write_nothing(self):
        dup=self.call('create_application',{'data':{'company':'contoh  GRAB','position':'engineer'}},**self.TEST_VARS)
        self.assertEqual(dup['error']['code'],'DUPLICATE'); self.assertEqual([c['company'] for c in dup['candidates']],['Contoh Grab'])
        amb=self.call('update_application',{'company':'Contoh Grab','changes':{'interview_date':'2026-12-10'}},**self.TEST_VARS)
        self.assertEqual(amb['error']['code'],'AMBIGUOUS'); self.assertEqual(sorted(c['position'] for c in amb['candidates']),['Analyst','Engineer'])
        self.assertEqual(self.state()['writes'],[])
        for leak in LEAKS: self.assertNotIn(leak,json.dumps([dup,amb]))

    def test_d_update_interview_date_and_non_contoh_rejected(self):
        ok=self.call('update_application',{'company':'Contoh Grab','position':'Engineer','changes':{'interview_date':'2026-12-10'}},**self.TEST_VARS)
        self.assertTrue(ok['success'],ok); self.assertEqual(len(self.state()['writes']),1)
        rejected=self.call('update_application',{'company':'Real Corp','changes':{'notes':'x'}},**self.TEST_VARS)
        self.assertEqual(rejected['error']['code'],'VALIDATION_ERROR'); self.assertEqual(len(self.state()['writes']),1)

class ToolSchemaTests(unittest.TestCase):
    """What the model sees: closed schemas, no target override, and the owner's behaviour rules."""
    def setUp(self):
        ctx=Mock(); hermes_plugin.register(ctx)
        self.schemas={c.kwargs['name'].removeprefix('careerpilot_'):c.kwargs['schema'] for c in ctx.register_tool.call_args_list}
        self.desc={name:schema['description'] for name,schema in self.schemas.items()}
        params=lambda name: self.schemas[name]['parameters']['properties']
        self.field_props={'create':params('create_application')['data']['properties'],
                          'update':params('update_application')['changes']['properties']}

    def nodes(self,node):
        yield node
        for child in (node.values() if isinstance(node,dict) else node if isinstance(node,list) else ()):
            if isinstance(child,(dict,list)): yield from self.nodes(child)

    def test_objects_closed_and_no_spreadsheet_id_anywhere(self):
        self.assertEqual(set(self.schemas),set(hermes_plugin.SPECS)|{name.removeprefix('careerpilot_') for name,*_ in hermes_plugin.PROPOSAL_SPECS.values()})
        for name,schema in self.schemas.items():
            for node in self.nodes(schema['parameters']):
                if isinstance(node,dict) and node.get('type')=='object':
                    self.assertIs(node.get('additionalProperties'),False,name)
                    self.assertFalse({k for k in node.get('properties',{}) if 'spreadsheet' in k.lower()},name)

    def test_dropdowns_are_hints_matching_the_sheet_export(self):
        self.assertEqual({k:list(v) for k,v in hermes_plugin.DROPDOWN_HINTS.items()},fake_sheets.OPTIONS)
        for which,props in self.field_props.items():
            for field,choices in hermes_plugin.DROPDOWN_HINTS.items():
                for choice in choices: self.assertIn(choice,props[field]['description'],(which,field))
        listing=self.schemas['list_applications']['parameters']['properties']
        for choice in hermes_plugin.DROPDOWN_HINTS['status']: self.assertIn(choice,listing['status']['description'])
        # Hints only: no enum, so the sheet's validation stays the single authority.
        self.assertNotIn('"enum"',json.dumps(self.schemas))

    def test_dates_are_iso(self):
        for props in self.field_props.values():
            for field in hermes_plugin.DATE_FIELDS: self.assertIn('YYYY-MM-DD',props[field]['description'],field)
        for name in ('create_application','update_application'): self.assertIn(hermes_plugin.DATE_RULE,self.desc[name])

    def test_ambiguous_and_duplicate_mean_ask_the_user(self):
        for name in ('create_application','update_application'):
            self.assertIn('AMBIGUOUS or DUPLICATE',self.desc[name]); self.assertIn('never pick one yourself',self.desc[name])
        self.assertIn('never pick one yourself',self.desc['find_application'])

    def test_create_owner_rules(self):
        d=self.desc['create_application']
        for phrase in ('ask for it first','never invent or guess','status "Applied"',
                       '"magang" means type "Internship"','Do not fill fields the user did not mention'):
            self.assertIn(phrase,d)
        self.assertEqual(self.schemas['create_application']['parameters']['properties']['data']['required'],['company','position'])

    def test_create_applied_date_default_is_explained(self):
        d=self.desc['create_application']
        for phrase in ('leave applied_date empty','server fills it',"today's date (Asia/Jakarta)",'defaults_applied',
                       'tell the user that date','names another date, send that date instead'):
            self.assertIn(phrase,d)

    def test_update_example_sets_status_and_date_together(self):
        d=self.desc['update_application']
        for phrase in ('{"status": "Interview", "interview_date": "2026-12-10"} in ONE call','"Final Interview"',
                       '"Technical Test"','test_start / test_deadline','"Assessment"','Next date / Time alert'):
            self.assertIn(phrase,d)

    def test_changes_format_and_clearing(self):
        changes=self.schemas['update_application']['parameters']['properties']['changes']
        for phrase in ('{"status": "Interview", "interview_date": "2026-12-10"}','Fields not listed stay','send "" (empty string)','cannot be cleared'):
            self.assertIn(phrase,changes['description'])

    def test_deadline_description_matches_closed_statuses(self):
        from application_manager import CLOSED_STATUSES
        for status in CLOSED_STATUSES: self.assertIn(status.title(),self.desc['get_upcoming_deadlines'])

    def test_owner_only_fields_say_explicit_mention_only(self):
        props=self.schemas['update_application']['parameters']['properties']['changes']['properties']
        for field in ('next_action','notes','priority','location'):
            self.assertIn('ONLY if the owner explicitly states',props[field]['description'],field)
            self.assertIn('never overwrite an existing value',props[field]['description'].lower(),field)
        self.assertIn('Never fill next_action or notes on your own initiative',self.desc['update_application'])


class TestHarnessSafetyTests(unittest.TestCase):
    """The integration fake can only ever be activated from a test's temporary folder."""
    def test_no_sitecustomize_in_project(self):
        project=Path(hermes_plugin.PROJECT)
        for folder in (project,project/'hermes_plugin'):
            for name in ('sitecustomize.py','usercustomize.py'):
                self.assertFalse((folder/name).exists(),folder/name)

    def test_production_code_has_no_test_hook(self):
        project=Path(hermes_plugin.PROJECT)
        for path in (project/'careerpilot_tool_worker.py',project/'application_manager.py',project/'hermes_plugin'/'__init__.py'):
            source=path.read_text(encoding='utf-8')
            for marker in ('fake_sheets','CPTEST_','sitecustomize'):
                self.assertNotIn(marker,source,(path.name,marker))

ORIGINAL_HASHES={'TEST':worker.TEST_ID_SHA256,'PRODUCTION':worker.PRODUCTION_ID_SHA256}

if __name__=='__main__': unittest.main()
