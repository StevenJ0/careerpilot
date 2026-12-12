"""The bot's model must never see offer_salary / recruiter_contact. Unit tests of the redaction, every tool path through the plugin handler, and the real
worker (fake Sheets transport) in TEST and PRODUCTION. Fictional values only."""
import json
import os
import types
import unittest
from unittest.mock import Mock, patch

import fake_sheets
import hermes_plugin as plugin
import test_hermes_tools as T

SECRETS = ('GAJI-RAHASIA', 'RAHASIA-KONTAK', 'budi.rahasia@rekrut.invalid', 'GAJI-BARU-RAHASIA', 'KONTAK-BARU-RAHASIA')
HIDDEN = '[tersembunyi]'


def shown(value): return json.dumps(value, ensure_ascii=False)


class HideTests(unittest.TestCase):
    def test_field_names_and_sheet_labels_any_case(self):
        data = {'offer_salary': 'GAJI-RAHASIA', 'recruiter_contact': 'RAHASIA-KONTAK', 'Offer / salary': 'GAJI-RAHASIA', 'Recruiter / contact': 'RAHASIA-KONTAK',
                'OFFER_SALARY': 'GAJI-RAHASIA', 'offer / SALARY': 'GAJI-RAHASIA', 'Recruiter/Contact': 'RAHASIA-KONTAK', 'recruiter contact': 'RAHASIA-KONTAK', 'company': 'Contoh A'}
        out = plugin.hide_sensitive(data)
        self.assertEqual({k: v for k, v in out.items() if k != 'company'}, {k: HIDDEN for k in data if k != 'company'}); self.assertEqual(out['company'], 'Contoh A')

    def test_nested_lists_and_every_echo_shape(self):
        result = {'success': True, 'data': {'row': 5, 'changes': {'status': 'Offer', 'offer_salary': 'GAJI-RAHASIA'}, 'before': {'Offer / salary': 'GAJI-RAHASIA'},
                  'after': {'recruiter_contact': 'RAHASIA-KONTAK'}}, 'candidates': [{'company': 'A', 'offer_salary': 'GAJI-RAHASIA'}, [{'deep': [{'Recruiter / contact': 'RAHASIA-KONTAK'}]}]],
                  'defaults_applied': {'offer_salary': 'GAJI-RAHASIA'}}
        out = plugin.hide_sensitive(result)
        for word in SECRETS: self.assertNotIn(word, shown(out))
        self.assertEqual(out['data']['changes'], {'status': 'Offer', 'offer_salary': HIDDEN}); self.assertEqual(out['candidates'][1][0]['deep'][0], {'Recruiter / contact': HIDDEN})

    def test_blank_values_stay_blank(self):
        for blank in ('', '   ', None, [], {}):
            self.assertEqual(plugin.hide_sensitive({'offer_salary': blank, 'recruiter_contact': blank}), {'offer_salary': blank, 'recruiter_contact': blank}, repr(blank))
        self.assertEqual(plugin.hide_sensitive({'offer_salary': 0})['offer_salary'], HIDDEN)              # a number is a value
        self.assertEqual(plugin.hide_sensitive({'offer_salary': {'min': 'GAJI-RAHASIA'}})['offer_salary'], HIDDEN)

    def test_other_fields_and_the_input_are_untouched(self):
        original = {'data': [{'notes': 'catatan', 'source_url': 'https://x.invalid/a', 'offer_salary': 'GAJI-RAHASIA'}]}
        copy = json.loads(json.dumps(original)); out = plugin.hide_sensitive(original)
        self.assertEqual(original, copy); self.assertEqual(out['data'][0]['notes'], 'catatan'); self.assertEqual(out['data'][0]['source_url'], 'https://x.invalid/a')

    def test_copies_in_error_text_are_hidden_including_values_the_model_sent(self):
        result = {'success': False, 'error': {'code': 'X', 'message': 'gagal untuk GAJI-RAHASIA dan juga GAJI-BARU-RAHASIA'}, 'data': {'offer_salary': 'GAJI-RAHASIA'}}
        out = plugin.hide_sensitive(result, {'company': 'A', 'changes': {'offer_salary': 'GAJI-BARU-RAHASIA'}})
        self.assertEqual(out['error']['message'], f'gagal untuk {HIDDEN} dan juga {HIDDEN}')
        only_args = plugin.hide_sensitive({'error': {'message': 'nilai KONTAK-BARU-RAHASIA ditolak'}}, {'changes': {'Recruiter / contact': 'KONTAK-BARU-RAHASIA'}})
        self.assertEqual(only_args['error']['message'], f'nilai {HIDDEN} ditolak')

    def test_the_marker_is_never_cut_by_a_short_secret(self):
        out = plugin.hide_sensitive({'offer_salary': 'sembunyi', 'note': 'x [tersembunyi] y sembunyi'})
        self.assertEqual(out, {'offer_salary': HIDDEN, 'note': f'x {HIDDEN} y {HIDDEN}'})

    def test_tiny_values_are_not_searched_in_free_text(self):
        self.assertEqual(plugin.hide_sensitive({'offer_salary': '5', 'note': 'baris 5'}), {'offer_salary': HIDDEN, 'note': 'baris 5'})


class HandlerTests(unittest.TestCase):
    """Every tool name goes through handler(): whatever the worker prints, the model gets the redacted answer."""
    ANSWER = {'success': True, 'data': [{'company': 'A', 'offer_salary': 'GAJI-RAHASIA', 'Recruiter / contact': 'budi.rahasia@rekrut.invalid'}],
              'candidates': [{'recruiter_contact': 'RAHASIA-KONTAK'}], 'defaults_applied': {}, 'error': {'message': 'budi.rahasia@rekrut.invalid'}}

    def call(self, operation, args=None):
        agent = types.ModuleType('agent'); agent.__path__ = []
        env = types.ModuleType('agent.session_client_env'); env.toolchain_environ = lambda: {}
        with patch.dict('sys.modules', {'agent': agent, 'agent.session_client_env': env}), patch('hermes_plugin.subprocess.run', return_value=Mock(returncode=0, stdout=json.dumps(self.ANSWER))):
            return plugin.handler(operation)(args or {})

    def test_every_operation_is_redacted(self):
        operations = list(plugin.SPECS) + list(plugin.PROPOSAL_SPECS)
        self.assertEqual(len(operations), 8)
        for operation in operations:
            with self.subTest(operation=operation):
                text = self.call(operation, {'company': 'A', 'changes': {'offer_salary': 'GAJI-RAHASIA'}} if operation == 'update_application' else {})
                for word in SECRETS: self.assertNotIn(word, text)
                self.assertEqual(json.loads(text)['data'][0]['offer_salary'], HIDDEN); self.assertEqual(json.loads(text)['data'][0]['company'], 'A')

    def test_worker_failure_text_is_unchanged_and_carries_no_value(self):
        with patch('hermes_plugin.subprocess.run', side_effect=OSError('GAJI-RAHASIA')):
            text = plugin.handler('update_application')({'changes': {'offer_salary': 'GAJI-RAHASIA'}})
        self.assertEqual(json.loads(text)['error']['code'], 'WORKER_ERROR'); self.assertNotIn('GAJI-RAHASIA', text)


def records():
    return [{'company': 'Contoh Alpha', 'position': 'Engineer', 'status': 'Offer', 'offer_salary': 'Rp 9 GAJI-RAHASIA', 'recruiter_contact': 'budi.rahasia@rekrut.invalid RAHASIA-KONTAK',
             'notes': 'catatan biasa', 'source_url': 'https://x.invalid/lowongan'},
            {'company': 'Contoh Beta', 'position': 'Analyst', 'status': 'Applied'}]


class WorkerIntegrationTests(unittest.TestCase):
    """handler -> real worker subprocess -> real ApplicationManager over the fake Sheets, in TEST and in PRODUCTION."""
    state, call = T.PluginWorkerIntegrationTests.state, T.PluginWorkerIntegrationTests.call
    MODES = {'TEST': T.PluginWorkerIntegrationTests.TEST_VARS, 'PRODUCTION': {'CAREERPILOT_TOOL_ENV': 'PRODUCTION', 'CAREERPILOT_SPREADSHEET_ID': T.FAKE_PRODUCTION_ID}}

    def setUp(self):
        T.PluginWorkerIntegrationTests.setUp(self)
        state = self.state(); state['resource'] = fake_sheets.grid(records()); self.state_path.write_text(json.dumps(state), encoding='utf-8')

    def written(self): return {(item['range'].split('!')[1][0], item['values'][0][0]) for body in self.state()['writes'] for item in body['data']}

    def test_reads_hide_the_values_but_keep_the_fields_and_everything_else(self):
        for mode, variables in self.MODES.items():
            with self.subTest(mode=mode):
                listed = self.call('list_applications', {}, **variables)
                found = self.call('find_application', {'company': 'Contoh Alpha'}, **variables)
                summary = self.call('get_application_summary', {}, **variables)
                for result in (listed, found, summary):
                    self.assertTrue(result['success'], result)
                    for word in SECRETS + ('Rp 9', 'rekrut.invalid'): self.assertNotIn(word, shown(result))
                alpha = next(r for r in listed['data'] if r['company'] == 'Contoh Alpha'); beta = next(r for r in listed['data'] if r['company'] == 'Contoh Beta')
                self.assertEqual((alpha['offer_salary'], alpha['recruiter_contact']), (HIDDEN, HIDDEN))
                self.assertIn(beta['offer_salary'], ('', None)); self.assertIn(beta['recruiter_contact'], ('', None))      # empty stays empty: the model can tell
                self.assertEqual((alpha['notes'], alpha['source_url']), ('catatan biasa', 'https://x.invalid/lowongan'))

    def test_writes_store_the_real_values_and_answer_with_the_marker(self):
        for mode, variables in self.MODES.items():
            with self.subTest(mode=mode):
                self.setUp()
                created = self.call('create_application', {'data': {'company': 'Contoh Gamma', 'position': 'Designer', 'offer_salary': 'GAJI-BARU-RAHASIA', 'recruiter_contact': 'KONTAK-BARU-RAHASIA'}}, **variables)
                self.assertTrue(created['success'], created)
                updated = self.call('update_application', {'company': 'Contoh Beta', 'changes': {'offer_salary': 'GAJI-RAHASIA', 'recruiter_contact': 'RAHASIA-KONTAK', 'status': 'Screening'}}, **variables)
                dry = self.call('update_application', {'company': 'Contoh Beta', 'changes': {'offer_salary': 'GAJI-BARU-RAHASIA'}, 'dry_run': True}, **variables)
                for result in (created, updated, dry):
                    self.assertTrue(result['success'], result)
                    for word in SECRETS: self.assertNotIn(word, shown(result))
                self.assertEqual(created['data']['changes']['offer_salary'], HIDDEN); self.assertEqual(updated['data']['changes']['recruiter_contact'], HIDDEN)
                self.assertEqual(updated['data']['changes']['status'], 'Screening')
                values = self.written()
                for column, value in (('P', 'GAJI-BARU-RAHASIA'), ('R', 'KONTAK-BARU-RAHASIA'), ('P', 'GAJI-RAHASIA'), ('R', 'RAHASIA-KONTAK')): self.assertIn((column, value), values)
                self.assertNotIn(('P', HIDDEN), values); self.assertFalse(any(v == HIDDEN for _, v in values))
                after = self.call('find_application', {'company': 'Contoh Beta'}, **variables)                      # the follow-up find a model would do: still works, value hidden
                self.assertEqual(after['data'][0]['offer_salary'], HIDDEN); self.assertEqual(after['data'][0]['status'], 'Screening')

    def test_error_and_candidate_answers_do_not_leak(self):
        for mode, variables in self.MODES.items():
            with self.subTest(mode=mode):
                duplicate = self.call('create_application', {'data': {'company': 'Contoh Alpha', 'position': 'Engineer', 'offer_salary': 'GAJI-BARU-RAHASIA'}}, **variables)
                self.assertFalse(duplicate['success']); self.assertEqual(duplicate['candidates'][0]['offer_salary'], HIDDEN)
                bad = self.call('update_application', {'company': 'Contoh Alpha', 'changes': {'status': 'GAJI-BARU-RAHASIA', 'offer_salary': 'KONTAK-BARU-RAHASIA'}}, **variables)
                missing = self.call('update_application', {'company': 'Tidak Ada', 'changes': {'recruiter_contact': 'KONTAK-BARU-RAHASIA'}}, **variables)
                for result in (duplicate, bad, missing):
                    self.assertFalse(result['success'])
                    for word in SECRETS: self.assertNotIn(word, shown(result))


if __name__ == '__main__':
    unittest.main()
