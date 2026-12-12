"""Tests for the text pipeline hardening and --diagnose of careerpilot_mail_extract (fictional data, fake Gmail, no network)."""
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import careerpilot_mail_extract as extract
import careerpilot_mail_probe as probe
from test_mail_extract import BODY_FIELDS, DEC8, MAIN, REC, SECRET, Case, b64, message, part, verdict

PARA = ('Thank you for your interest in the Contoh Engineer position at Contoh Corp. Unfortunately, we will not be moving forward with your application at this time. '
        'We appreciate the time you invested in our process and wish you the very best.')
RECS = '<p>Top jobs looking for your skills</p><p>Contoh Role at Lain Corp. We regret to inform you about this job offer.</p><p>Unsubscribe</p>'
PREHEADER = '<div style="display:none">' + '&#847;&zwnj;&nbsp;&#8203;&shy;' * 1500 + '</div>'


def html_part(markup): return part(markup, 'text/html')


class PipelineTests(unittest.TestCase):
    def test_huge_invisible_preheader_and_split_elements_still_extract(self):
        markup = (PREHEADER + '<table><tr><td>Help Center</td></tr></table><p>Your update from Contoh Corp</p><p>Contoh Engineer</p>'
                  '<p><span>Applied on</span><span>Nov 7</span></p><p>' + PARA + '</p>' + RECS)
        got, body = verdict('', parts=[html_part(markup)])
        self.assertEqual((got['status_hint'], got['applied_on'], got['flags']), ('Rejected', '2026-11-07', set()))
        self.assertNotIn('͏', body); self.assertNotIn('Lain Corp', body); self.assertIn('Applied on Nov 7', body)

    def test_invisible_characters_are_removed_everywhere(self):
        raw = ''.join(chr(c) for c in [0x034F, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0xFEFF, 0x00AD, 0xFE00, 0xFE0F, 0x07])
        text = extract.pipeline(message([part('Contoh' + raw + ' ' + raw + 'Corp' + raw)]))['sources']['plain']['text']
        self.assertEqual(text, 'Contoh Corp')

    def test_cap_counts_after_cleaning(self):
        got, body = verdict(('͏' * 5000) + ' ' + MAIN)
        self.assertEqual(got['status_hint'], 'Rejected'); self.assertLessEqual(len(body), 3000); self.assertNotIn('truncated', got['flags'])

    def test_every_unicode_space_collapses_inside_phrases(self):
        for gap in (' ', ' ', ' ', '　', ' ', '  ', '\n', ' \t \n '):
            phrase = gap.join('we will not be moving forward'.split())
            got, body = verdict('Contoh Corp: ' + phrase + ' with your application.')
            self.assertEqual(got['status_hint'], 'Rejected', repr(gap)); self.assertNotIn('  ', body)

    def test_inline_elements_do_not_fuse(self):
        got, body = verdict('', parts=[html_part('<div>Applied on</div><b>Nov</b><i>7</i><p>Contoh Corp</p>')])
        self.assertIn('Applied on Nov 7', body); self.assertEqual(got['applied_on'], '2026-11-07')

    def test_early_marker_is_ignored_later_one_cuts(self):
        head = 'Help Center | Unsubscribe | '
        got, body = verdict(head + MAIN + REC)
        self.assertEqual(got['status_hint'], 'Rejected'); self.assertIn('Help Center', body); self.assertNotIn('Top jobs', body); self.assertNotIn('Lain Corp', body)
        first, cut = extract.find_cut(head + MAIN + REC)
        self.assertEqual(cut[0], 'top jobs looking for your skills'); self.assertEqual(first['help center'], 0)
        again = 'Unsubscribe ' + MAIN + ' Unsubscribe ' + ' Lain Corp: regret to inform you.'
        first, cut = extract.find_cut(again)
        self.assertEqual(cut, ('unsubscribe', again.index('Unsubscribe', 5))); self.assertEqual(first['unsubscribe'], 0)

    def test_marker_threshold_constant_and_tradeoff(self):
        self.assertEqual(extract.MIN_CUT_MEANINGFUL, 200)
        short = 'Contoh Corp: thanks for applying. Top jobs looking for your skills. Lain Corp: we will not be moving forward.'
        self.assertIsNone(extract.find_cut(short)[1])                                     # documented tradeoff: a very short email is not cut
        exact = 'a' * 199 + ' unsubscribe'; self.assertIsNone(extract.find_cut(exact)[1])
        self.assertEqual(extract.find_cut('a' * 200 + ' unsubscribe')[1], ('unsubscribe', 201))

    def test_both_sources_are_analysed_not_one_chosen_by_length(self):
        full = '<p>Your update from Contoh Corp</p><p>' + PARA + '</p>'
        got, _ = verdict('', parts=[part('View this email in your browser. Contoh Corp.'), html_part(full)])
        self.assertEqual((got['status_hint'], got['source']), ('Rejected', 'html'))
        got, _ = verdict('', parts=[part('Contoh Corp: ' + PARA), html_part('<p>Contoh Corp: please open the browser</p>')])
        self.assertEqual((got['status_hint'], got['source']), ('Rejected', 'plain'))
        got, _ = verdict('', parts=[part('Contoh Corp: ' + PARA), html_part('<p>Contoh Corp: we are pleased to offer you a job offer.</p>')])
        self.assertEqual((got['status_hint'], got['evidence'], 'conflict' in got['flags']), ('Unknown', None, True))
        got, _ = verdict('', parts=[part('   '), html_part('<p>Contoh Corp: we will not be moving forward.</p>')])
        self.assertEqual((got['status_hint'], got['source']), ('Rejected', 'html'))

    def test_node_decisions(self):
        meta = message([part('short'), html_part('<p>' + PARA + '</p>'), part('x', 'application/pdf', filename='a.pdf'),
                        {'mimeType': 'multipart/mixed', 'parts': [{'mimeType': 'multipart/mixed', 'parts': [{'mimeType': 'multipart/mixed', 'parts': [
                            {'mimeType': 'multipart/mixed', 'parts': [part('deep')]}]}]}]},
                        {'mimeType': 'text/plain', 'body': {'data': b64('big'), 'size': 999999}}])
        status = [(n['depth'], n['mime'], n['status']) for n in extract.pipeline(meta)['nodes']]
        self.assertIn((1, 'text/plain', 'terbaca'), status); self.assertIn((1, 'text/html', 'terbaca'), status)
        self.assertIn((1, 'application/pdf', 'lampiran'), status); self.assertIn((5, 'text/plain', 'terlalu_dalam'), status)
        self.assertIn((1, 'text/plain', 'terlalu_besar'), status); self.assertIn((0, 'multipart/alternative', 'bukan_teks'), status)

    def test_char_classes(self):
        counts = extract.char_classes('ab1 ​​͏\x07, é')
        self.assertEqual(counts, {'ascii_huruf_angka': 3, 'spasi': 2, 'kontrol': 1, 'Cf': 2, 'Mn': 1, 'ascii_lain': 1, 'non_ascii_lain': 1})


class DiagnoseTests(Case):
    def diag(self, prefix, **kw):
        return self.main('--diagnose', prefix)

    def test_prints_numbers_only_and_writes_nothing(self):
        a = self.add(1, parts=[part('Your update from Contoh Corp. ' + MAIN + ' ' + SECRET + '. ​​͏ ' + REC), part('x', 'application/pdf', filename='cv.pdf')])
        self.add(2, label='INFO'); before = {f.name: f.read_bytes() for f in self.dir.iterdir()}
        code, out = self.main('--diagnose', a[:8])
        self.assertEqual(code, 0)
        for leak in (SECRET, 'Contoh Corp', 'Contoh Engineer', 'Pengirim', 'contoh.example', 'Your update', 'Thank you', 'Subjek', 'Lain Corp', 'Your application to'):
            self.assertNotIn(leak, out)
        for line in ('== pohon MIME ==', 'lampiran', '== sumber plain:', '== sumber html: tidak ada ==', 'U+200B=2', 'U+034F=1', 'kelas karakter (mentah):', 'penanda dipakai memotong:', 'alasan=DECIDED_BY_PLAIN', 'status_hint=Rejected'):
            self.assertIn(line, out)
        self.assertEqual({f.name: f.read_bytes() for f in self.dir.iterdir()}, before)           # no file written
        self.assertIn('diagnose dipanggil=1', self.log())
        for leak in (SECRET, 'Contoh', a): self.assertNotIn(leak, self.log())
        (method, url), = self.gmail.calls
        self.assertEqual(method, 'GET'); self.assertIn('format=full', url); self.assertNotIn('attachments', url); self.assertIn(urllib_quote(BODY_FIELDS)[:20], url)

    def test_offsets_match_the_real_text(self):
        a = self.add(1); code, out = self.main('--diagnose', a[:10])
        text = extract.pipeline(self.gmail.messages[a])['sources']['plain']['cleaned']
        self.assertIn(f"'will not be moving forward': ya@{text.index('will not be moving forward')} | ya@{text.index('will not be moving forward')}", out)
        self.assertIn(f"'applied on': ya@{text.lower().index('applied on')}", out)
        self.assertIn(f"penanda 'top jobs looking for your skills': pertama={text.index('Top jobs looking for your skills')}", out)
        self.assertIn(f"'top jobs looking for your skills' offset={text.index('Top jobs looking for your skills')}", out)
        self.assertRegex(out, r'perusahaan \(triase, ternormalisasi\): ya@\d+ \| ya@\d+')

    def test_reason_codes(self):
        filler = 'Contoh Corp ' + 'kami menghargai waktu Anda dalam proses ini ' * 8
        cases = {
            'BOILERPLATE_CUT_BEFORE_PHRASE': [part(filler + ' Top jobs looking for your skills. We will not be moving forward.')],
            'PHRASE_BEYOND_3000_CAP': [part('Contoh Corp ' + 'kata ' * 700 + ' We will not be moving forward.')],
            'NO_STRONG_PHRASE': [part(filler + ' Unfortunately the office is closed.')],
            'DECIDED_BY_PLAIN': [part(filler + ' We will not be moving forward.')],
            'COMPANY_MISMATCH': [part('Lain Corp ' + 'kami menghargai waktu Anda dalam proses ini ' * 8 + ' We will not be moving forward.')],
            'CONFLICT': [part(filler + ' We will not be moving forward. We would like to invite you to an interview.')],
            'EMPTY_BODY': [part('   ')],
            'NO_TEXT_PARTS': [part('x', 'application/pdf', filename='a.pdf')]}
        for reason, parts in cases.items():
            case_id = self.add(len(self.rows) + 1, parts=parts, company='Contoh Corp' if reason != 'COMPANY_MISMATCH' else 'Contoh Corp')
            code, out = self.main('--diagnose', case_id)
            self.assertEqual(code, 0, reason); self.assertIn(f'alasan={reason} ', out, reason)

    def test_conflict_and_mismatch_flags_are_shown(self):
        a = self.add(1, parts=[part('Contoh Corp ' + 'x ' * 150 + ' We will not be moving forward. We would like to invite you.')])
        self.assertIn('flags=conflict', self.main('--diagnose', a)[1])

    def test_prefix_rules_fail_closed_without_any_fetch(self):
        a, b = self.add(1), self.add(2); n = self.add(3, label='NEEDS_REVIEW')
        for prefix, word in (('000000', 'lebih dari satu'), (n, 'Tidak ada'), ('abcdef12', 'Tidak ada'), ('12345', '6-16'), ('xyzxyz', '6-16'),
                             ('0' * 17, '6-16'), ('', '6-16'), ('../abcd', '6-16')):
            code, out = self.main('--diagnose', prefix); self.assertEqual(code, 1, prefix); self.assertIn(word, out, prefix)
        self.assertEqual(self.gmail.calls, [])
        self.assertEqual(self.main('--diagnose', a)[0], 0); self.assertEqual(len(self.gmail.calls), 1)

    def test_fetch_failure_prints_message_only(self):
        a = self.add(1); self.gmail.errors[a] = 'http_404'
        code, out = self.main('--diagnose', a[:8]); self.assertEqual(code, 1); self.assertIn('Gagal:', out); self.assertFalse((self.dir / 'extractions.jsonl').exists())

    def test_diagnose_uses_only_the_guarded_fetch_and_prints_no_text_by_construction(self):
        text = Path(extract.__file__).read_text(encoding='utf-8')
        body = text[text.index('def diagnose('):text.index('def show(')]
        printed = re.sub(r'len\([^)]*\)', 'len()', ' '.join(re.findall(r'print\((.*)\)', body)))
        for forbidden in ('final[', 'pre[', "built['text']", "built['raw']", "built['cleaned']", 'built["text"]', 'built["cleaned"]', 'subject', "row.get('role')"):
            self.assertNotIn(forbidden, printed, forbidden)


def urllib_quote(text):
    import urllib.parse
    return urllib.parse.quote(text, safe='')


if __name__ == '__main__':
    unittest.main()
