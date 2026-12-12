"""Stage D1/D2 in PRODUCTION mode, offline: `--run` without --send only reads; a TEST proposal can never be applied in PRODUCTION; the closing summary line.
Fake tracker/Telegram/folder, fictional data only."""
import json
import unittest
from unittest.mock import Mock, patch

import careerpilot_mail_proposals as proposals
from test_mail_proposals import FAKE_PRODUCTION_ID, Case, ex, mid, rec

SALARY = 'GAJI-RAHASIA-PROD'
SUMMARY = 'ringkasan: usulan Rejected=1 Offer=1 | tidak cocok=2 | status tidak jelas=1'


class Production(Case):
    def setUp(self):
        super().setUp()
        self.targets = []
        self.use_env(CAREERPILOT_TOOL_ENV='PRODUCTION')
        self.records = [rec('Acme Beta', 'Analyst', offer_salary=SALARY), rec('Acme Gamma', 'Designer')]
        self.extractions(ex(1, 'Acme Beta', role='Analyst'), ex(2, 'Acme Gamma', role='Designer', status='Offer', evidence='kami ingin menawarkan posisi'),
                         ex(3, 'Tidak Ada Corp'), ex(5, 'Tidak Ada Dua'), ex(4, 'Acme Beta', status='Unknown', evidence=''))
        self.deps_extra = dict(manager_factory=self.recording_manager, writer=Mock(side_effect=AssertionError('write in a dry-run')))

    def recording_manager(self, target):
        self.targets.append(target)
        return self.manager(target)

    def folder(self): return {p.name: p.read_bytes() for p in self.mail.iterdir()}


class DryRunReadsOnly(Production):
    def test_run_without_send_only_reads_the_production_tracker(self):
        before = self.folder()
        with patch.object(proposals, 'locked', side_effect=AssertionError('lock')), patch.object(proposals, 'save_rows', side_effect=AssertionError('save')), \
             patch.object(proposals, 'atomic_write', side_effect=AssertionError('atomic')):
            code, out = self.go('--run', **self.deps_extra)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.targets, [FAKE_PRODUCTION_ID])                              # the production target, chosen by the worker's pinned check
        self.assertEqual(self.sheet.writes, []); self.deps_extra['writer'].assert_not_called()
        self.assertEqual(self.folder(), before)                                           # no file created, none changed
        self.assertEqual((self.telegram.created, self.telegram.sent), ([], [])); self.restrict.assert_not_called(); self.assertFalse(self.log_file.exists())
        self.assertNotIn('[TEST]', out); self.assertIn('Acme Beta', out)
        self.assertNotIn(SALARY, out)                                                     # sensitive columns are read into memory but never printed

    def test_summary_is_the_last_line_and_counts_each_kind(self):
        _, out = self.go('--run', **self.deps_extra)
        self.assertEqual(out.strip().splitlines()[-1], SUMMARY)
        self.assertIn('(dry-run: tidak ada yang disimpan atau dikirim; pakai --send)', out)   # the existing lines are still there

    def test_summary_with_nothing_to_report(self):
        self.extractions()
        _, out = self.go('--run', **self.deps_extra)
        self.assertEqual(out.strip().splitlines()[-1], 'ringkasan: usulan Rejected=0 Offer=0 | tidak cocok=0 | status tidak jelas=0')

    def test_summary_also_ends_a_send_run(self):
        code, out = self.go('--run', '--send', **self.deps_extra)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], SUMMARY)
        self.assertTrue(all(not t.startswith('[TEST]') for t in self.telegram.sent))

    def test_summary_counts_planned_items_not_only_the_five_per_run(self):
        names = [f'Acme N{n}' for n in range(7)]
        self.records = [rec(c, 'Engineer') for c in names]
        self.extractions(*[ex(10 + n, c) for n, c in enumerate(names)])
        for argv in (('--run',), ('--run', '--send')):
            _, out = self.go(*argv, **self.deps_extra)
            self.assertEqual(out.strip().splitlines()[-1], 'ringkasan: usulan Rejected=7 Offer=0 | tidak cocok=0 | status tidak jelas=0', argv)


class TestProposalInProduction(Case):
    """A proposal made in TEST mode stays in the file; PRODUCTION refuses to apply or decline it and changes nothing."""
    def test_mode_must_match_in_both_actions(self):
        self.codes = iter(['K7M2'])
        self.extractions(ex(1))
        self.assertEqual(self.go('--run', '--send')[0], 0)
        [p] = self.load(); self.assertEqual((p['mode'], p['state']), ('TEST', 'sent'))
        self.use_env(CAREERPILOT_TOOL_ENV='PRODUCTION'); self.sheet = None
        before = (self.mail / 'proposals.jsonl').read_bytes(); writer = Mock(side_effect=AssertionError('write'))
        deps = self.deps(writer=writer)
        for result in (proposals.apply_proposal(deps, 1, 'K7M2'), proposals.apply_proposal(deps, 1, 'W4X9'), proposals.decline_proposal(deps, 1)):
            self.assertEqual((result['ok'], result['code']), (False, 'MODE_MISMATCH'))
        self.assertEqual((self.mail / 'proposals.jsonl').read_bytes(), before)          # still sent, 0 failed attempts, nothing locked
        self.assertFalse((self.mail / 'proposal_guard.json').exists()); writer.assert_not_called()
        self.assertIsNone(self.sheet)                                                     # the tracker was not even read
        self.assertEqual([(a['mode'], a['result']) for a in self.load('proposal_audit.jsonl')], [('PRODUCTION', 'MODE_MISMATCH')] * 3)


if __name__ == '__main__':
    unittest.main()
