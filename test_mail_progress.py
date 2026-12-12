"""Offline tests for the progress heads-up in careerpilot_mail_proposals: fake Telegram, temp folder, fictional data only."""
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

import careerpilot_mail_proposals as proposals
import careerpilot_mail_triage as triage
from test_mail_proposals import NOW, Case, ex

SENSITIVE = ('SUBJEK-RAHASIA', 'Rina Putri', 'rina.putri@', 'PT Rahasia Abadi', 'EVIDENCE-RAHASIA', 'https://', 'setuju')
INTRO = 'Ada email progres yang perlu dicek manual (tidak diubah otomatis):'
WARNING = 'Waspadai phishing: periksa pengirim, jangan klik tautan mencurigakan.'
UNKNOWN = ' (domain tidak dikenal)'
OUTRO = 'Buka Gmail untuk detailnya; ubah tracker lewat chat bila perlu.'


def mid(n): return f'{n:08x}{n:08x}'                              # real ids differ in their first 8 characters


def ms(days_ago): return int((NOW - timedelta(days=days_ago)).timestamp() * 1000)


class ProgressCase(Case):
    def setUp(self):
        super().setUp()
        self.queue, self.triage, self.extracted = [], [], []

    def add(self, n, label='PROGRESS', rule='P_CAL_INTERVIEW', domain='linkedin.com', age=1, hint='Unknown'):
        self.queue.append({'message_id': mid(n), 'internal_date_ms': ms(age), 'from_domain': domain, 'from_name': 'Rina Putri', 'subject': 'SUBJEK-RAHASIA interview'})
        self.triage.append({'message_id': mid(n), 'internal_date_ms': ms(age), 'label': label, 'rule_id': rule, 'status_hint': hint, 'company': 'PT Rahasia Abadi'})
        return mid(n)

    def flush(self):
        self.write('queue.jsonl', self.queue); self.write('triage.jsonl', self.triage); self.write('extractions.jsonl', self.extracted)

    def run_send(self):
        self.flush(); self.telegram.sent.clear(); code, _ = self.go('--run', '--send'); return code

    def heads_up(self): return [t for t in self.telegram.sent if INTRO in t]
    def state(self): return self.load('progress_notified.jsonl')


class SelectionTests(ProgressCase):
    def test_class_domain_and_status_conditions(self):
        yes = {'p_rule': self.add(1), 'subdomain': self.add(2, domain='notification.linkedin.com', rule='P_LINKEDIN_APP'),
               'needs_review_keyword': self.add(3, label='NEEDS_REVIEW', rule='KEYWORD', domain='google.com'), 'glints': self.add(4, rule='P_RESULT_GENERIC', domain='platform.glints.com')}
        no = {'unknown_domain': self.add(10, domain='jobs.example.invalid'), 'lookalike': self.add(11, domain='evil-linkedin.com'), 'suffix_trick': self.add(12, domain='linkedin.com.evil.invalid'),
              'unmatched': self.add(13, label='UNMATCHED', rule='NONE'), 'noise': self.add(14, label='IGNORE_NOISE', rule='N_LINKEDIN_INVITES'),
              'confirmation': self.add(15, label='CONFIRMATION', rule='C_LINKEDIN_SENT'), 'info': self.add(16, label='INFO', rule='I_LINKEDIN_VIEWED'),
              'progress_without_p_rule': self.add(17, rule='X'), 'auth_fail': self.add(18, label='AUTH_FAIL', rule='AUTH_FAIL'), 'too_old': self.add(19, age=31),
              'triage_rejected': self.add(20, rule='P_GLINTS_REJECT', domain='platform.glints.com', hint='Rejected'), 'no_domain': self.add(21, domain='')}
        rejected, offer, unknown = self.add(22, domain='dealls.com'), self.add(23, domain='dealls.com'), self.add(24, domain='dealls.com')
        self.extracted = [{**ex(n, status=s), 'message_id': mid(n)} for n, s in ((22, 'Rejected'), (23, 'Offer'), (24, 'Unknown'))]
        self.assertEqual(self.run_send(), 0)
        [text] = self.heads_up()
        for name, m in yes.items(): self.assertIn(m[:8], text, name)
        self.assertIn(unknown[:8], text)
        for name, m in {**no, 'extraction_rejected': rejected, 'extraction_offer': offer}.items(): self.assertNotIn(m[:8], text, name)
        self.assertEqual(len(self.state()), 5)

    def test_latest_extraction_version_decides(self):
        m = self.add(1, domain='dealls.com'); old, new = ex(1, status='Rejected', version=1), ex(1, status='Unknown', version=2)
        for e in (old, new): e['message_id'] = m
        self.extracted = [old, new]; self.run_send(); self.assertEqual(len(self.heads_up()), 1)

    def test_known_domains_equal_the_domains_of_the_triage_rules(self):
        self.assertEqual(set(proposals.KNOWN_DOMAINS), {d for rule in triage.RULES for d in rule.domains})


class NeedsReviewTests(ProgressCase):
    def nr(self, n, domain='contoh.invalid', rule='KEYWORD', **kw): return self.add(n, label='NEEDS_REVIEW', rule=rule, domain=domain, **kw)
    def told(self): return self.heads_up()[0].split('\n')

    def test_needs_review_from_any_domain_is_told_with_a_marker(self):
        a, b = self.nr(1), self.nr(2, domain='google.com')
        self.run_send(); lines = self.told()
        self.assertIn(f'- {a[:8]} | contoh.invalid{UNKNOWN} | KEYWORD', lines); self.assertIn(f'- {b[:8]} | google.com | KEYWORD', lines)

    def test_lookalike_domains_on_needs_review_are_told_as_unknown_never_trusted(self):
        names = ('evil-linkedin.com', 'linkedin.com.evil.invalid', 'LINKEDIN.com.evil.invalid')
        ids = [self.nr(n, domain=d) for n, d in enumerate(names, 1)]
        self.run_send(); lines = self.told()
        for m, d in zip(ids, names): self.assertIn(f'- {m[:8]} | {d.lower()}{UNKNOWN} | KEYWORD', lines)

    def test_a_missing_or_unsafe_domain_is_a_question_mark_with_the_marker(self):
        a, b = self.nr(1, domain=''), self.nr(2, domain='x.invalid/Rina Putri')
        self.flush(); self.queue.pop(0); self.flush()                                       # the first id has no queue row at all
        self.run_send(); text = self.heads_up()[0]
        self.assertIn(f'- {a[:8]} | ?{UNKNOWN} | KEYWORD', text); self.assertIn(f'- {b[:8]} | ?{UNKNOWN} | KEYWORD', text); self.assertNotIn('Rina', text)

    def test_progress_from_an_unknown_domain_is_still_not_told(self):
        for n, d in enumerate(('contoh.invalid', 'evil-linkedin.com', 'linkedin.com.evil.invalid', ''), 1): self.add(n, domain=d)
        self.run_send(); self.assertEqual(self.heads_up(), [])

    def test_excluded_codes_and_labels_stay_excluded_from_any_domain(self):
        self.nr(1, rule='SPOOF_SUSPECT'); self.nr(3, rule='AUTH_FAIL')
        for n, (label, rule) in enumerate((('AUTH_FAIL', 'AUTH_FAIL'), ('UNMATCHED', 'NONE'), ('IGNORE_NOISE', 'N_LINKEDIN_INVITES'), ('CONFIRMATION', 'C_THANKS'),
                                           ('INFO', 'I_WELCOME'), ('UNMATCHED', 'KEYWORD')), 10): self.add(n, label=label, rule=rule, domain='contoh.invalid')
        self.run_send(); self.assertEqual(self.heads_up(), [])

    def test_phishing_sentence_sits_between_the_lines_and_the_closing_sentence(self):
        self.nr(1); self.add(2)
        self.run_send(); lines = self.told()
        self.assertEqual(lines[-2:], [WARNING, OUTRO]); self.assertEqual(lines.count(WARNING), 1)

    def test_nothing_from_the_email_reaches_the_message(self):
        m = self.nr(1)
        self.extracted = [{**ex(1, 'PT Rahasia Abadi', status='Unknown', evidence='EVIDENCE-RAHASIA https://x.invalid/a'), 'message_id': m}]
        self.run_send(); text = self.heads_up()[0]
        for word in SENSITIVE: self.assertNotIn(word, text, word)
        self.assertEqual([l.split(' | ')[2] for l in text.split('\n') if l.startswith('- ')], ['KEYWORD'])

    def test_limit_dedupe_and_age_still_apply(self):
        for n in range(1, 8): self.nr(n, age=10 - n)
        self.nr(9, age=31)
        self.run_send(); self.assertIn('+2 lainnya', self.told()); self.assertEqual(self.heads_up()[0].count(UNKNOWN), 5)
        self.run_send(); self.assertEqual(len([l for l in self.told() if l.startswith('- ')]), 2)
        self.run_send(); self.assertEqual(self.heads_up(), [])


class MessageTests(ProgressCase):
    def test_one_message_with_fixed_sentences_and_only_id_domain_rule(self):
        self.add(1, rule='P_CAL_INTERVIEW'); self.add(2, rule='P_TEST_INVITE', domain='google.com')
        self.run_send()
        [text] = self.heads_up()
        lines = text.split('\n')
        self.assertEqual((lines[0], lines[-2], lines[-1]), ('[TEST] ' + INTRO, WARNING, OUTRO)); self.assertEqual(len(lines), 5)
        self.assertEqual(lines[1:3], [f'- {mid(1)[:8]} | linkedin.com | P_CAL_INTERVIEW', f'- {mid(2)[:8]} | google.com | P_TEST_INVITE'])
        self.assertEqual(len(self.telegram.sent), 1)

    def test_no_subject_content_name_company_link_or_code(self):
        self.add(1); self.extracted = [{**ex(1, 'PT Rahasia Abadi', status='Unknown', evidence='EVIDENCE-RAHASIA https://x.invalid/a'), 'message_id': mid(1)}]
        self.queue[0]['from_domain'] = 'linkedin.com'
        self.run_send()
        everything = '\n'.join(self.telegram.sent) + self.last_output + self.disk_text().replace('SUBJEK-RAHASIA', '').replace('Rina Putri', '').replace('PT Rahasia Abadi', '').replace('EVIDENCE-RAHASIA', '')
        for word in SENSITIVE: self.assertNotIn(word, '\n'.join(self.telegram.sent) + self.last_output, word)
        self.assertNotIn('rina.putri', everything)
        self.assertNotIn('SUBJEK-RAHASIA', open(self.mail / 'progress_notified.jsonl', encoding='utf-8').read())

    def test_unsafe_domain_or_rule_text_is_shown_as_a_question_mark(self):
        text = proposals.build_progress_message([(mid(1), 'evil.example/Rina Putri', 'P_X y'), ('zz', 'linkedin.com', 'P_OK')], 0, 'PRODUCTION')
        self.assertEqual(text.split('\n')[1:3], ['- 00000001 | ?' + UNKNOWN + ' | ?', '- ? | linkedin.com | P_OK']); self.assertTrue(text.startswith(INTRO))

    def test_limit_of_five_and_the_rest_in_the_next_run(self):
        for n in range(1, 9): self.add(n, age=10 - n)                       # oldest first
        self.assertEqual(self.run_send(), 0)
        [first] = self.heads_up(); lines = first.split('\n')
        self.assertEqual(len([l for l in lines if l.startswith('- ')]), 5); self.assertIn('+3 lainnya', lines)
        self.assertEqual([l[2:10] for l in lines if l.startswith('- ')], [mid(n)[:8] for n in range(1, 6)])                  # oldest first
        self.assertEqual(self.run_send(), 0)
        [second] = self.heads_up(); self.assertEqual(len([l for l in second.split('\n') if l.startswith('- ')]), 3); self.assertNotIn('lainnya', second)
        self.assertEqual(len({r['message_id'] for r in self.state()}), 8)
        self.run_send(); self.assertEqual(self.heads_up(), [])

    def test_exactly_five_has_no_extra_line(self):
        for n in range(1, 6): self.add(n)
        self.run_send(); self.assertNotIn('lainnya', self.heads_up()[0])

    def test_proposal_message_and_heads_up_are_separate_and_the_proposal_is_unchanged(self):
        self.codes = iter(['K7M2']); self.add(1, rule='P_CAL_INTERVIEW')
        self.extracted = [{**ex(5), 'message_id': mid(5)}]
        self.queue.append({'message_id': mid(5), 'internal_date_ms': ms(1), 'from_domain': 'platform.glints.com'}); self.triage.append({'message_id': mid(5), 'internal_date_ms': ms(1), 'label': 'PROGRESS', 'rule_id': 'P_GLINTS_REJECT', 'status_hint': 'Rejected'})
        self.flush(); self.go('--run', '--send')
        self.assertEqual([('setuju' in t, INTRO in t) for t in self.telegram.sent], [(True, False), (False, True)])
        self.assertNotIn(mid(5)[:8], self.heads_up()[0])


class StateTests(ProgressCase):
    def test_no_repeat_for_the_same_id(self):
        self.add(1); self.assertEqual(self.run_send(), 0); self.assertEqual(len(self.heads_up()), 1)
        for _ in range(2): self.run_send(); self.assertEqual(self.heads_up(), [])
        self.add(2); self.run_send(); [text] = self.heads_up(); self.assertIn(mid(2)[:8], text); self.assertNotIn(mid(1)[:8], text)

    def test_dry_run_sends_nothing_writes_nothing_and_prints_the_count(self):
        self.add(1); self.add(2); self.flush()
        before = {p.name for p in self.mail.iterdir()}
        code, out = self.go('--run')
        self.assertEqual(code, 0); self.assertIn('perlu dicek manual=2', out); self.assertEqual(self.telegram.sent, [])
        self.assertEqual({p.name for p in self.mail.iterdir()}, before); self.assertFalse((self.mail / 'progress_notified.jsonl').exists())
        self.restrict.assert_not_called(); self.assertEqual(self.telegram.created, [])
        self.run_send(); code, out = self.go('--run'); self.assertIn('perlu dicek manual=0', out)

    def test_a_failed_send_is_not_marked_and_is_retried_once_per_run(self):
        self.add(1); self.flush(); self.telegram.fail = True
        code, out = self.go('--run', '--send')
        self.assertEqual(code, 3); self.assertFalse((self.mail / 'progress_notified.jsonl').exists()); self.assertEqual(self.telegram.sent, [])
        self.telegram.fail = False; self.assertEqual(self.run_send(), 0); self.assertEqual(len(self.heads_up()), 1); self.assertEqual(len(self.state()), 1)

    def test_entries_older_than_30_days_are_dropped_on_the_next_send(self):
        self.add(1, age=40); self.add(2, age=29)
        self.write('progress_notified.jsonl', [{'message_id': mid(1), 'notified_at': (NOW - timedelta(days=31)).isoformat()}, {'message_id': mid(3), 'notified_at': (NOW - timedelta(days=10)).isoformat()}])
        self.add(4); self.run_send()
        ids = {r['message_id'] for r in self.state()}
        self.assertEqual(ids, {mid(3), mid(2), mid(4)})                     # mid(1) forgotten but its email is also past the age limit: never told again
        self.assertNotIn(mid(1)[:8], self.heads_up()[0])

    def test_an_email_older_than_30_days_is_never_notified(self):
        self.add(1, age=31); self.run_send(); self.assertEqual(self.heads_up(), [])

    def test_state_file_is_atomic_and_the_folder_is_restricted(self):
        self.add(1); self.run_send()
        self.assertFalse(list(self.mail.glob('*.tmp'))); self.restrict.assert_called_with(self.mail)

    def test_damaged_state_or_queue_stops_without_sending(self):
        self.add(1); self.flush()
        for name in ('progress_notified.jsonl', 'queue.jsonl'):
            original = (self.mail / name).read_text(encoding='utf-8') if (self.mail / name).exists() else None
            (self.mail / name).write_text('{kaput', encoding='utf-8')
            self.assertEqual(self.go('--run', '--send')[0], 1); self.assertEqual(self.telegram.sent, [])
            (self.mail / name).unlink() if original is None else (self.mail / name).write_text(original, encoding='utf-8')


class ModeTests(ProgressCase):
    def test_production_prefix_is_empty_and_a_mail_dir_override_is_still_refused(self):
        self.assertEqual(proposals.build_progress_message([(mid(1), 'linkedin.com', 'P_X')], 0, 'PRODUCTION').split('\n')[0], INTRO)
        self.use_env(CAREERPILOT_TOOL_ENV='PRODUCTION', CAREERPILOT_MAIL_DIR=str(self.mail))
        self.add(1); self.flush()
        self.assertEqual(self.go('--run', '--send', directory=None)[0], 1); self.assertEqual(self.telegram.sent, [])


if __name__ == '__main__':
    unittest.main()
