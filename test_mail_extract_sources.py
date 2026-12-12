"""Tests for stage C1 source merging (text/plain + text/html) and hidden-text removal. Fictional data, fake Gmail, no network."""
import re
import unittest

import careerpilot_mail_extract as extract
from test_mail_extract import DEC8, SECRET, Case, b64, message, part

PARA = ('Thank you for your interest in the Contoh Engineer position at Contoh Corp. Unfortunately, we will not be moving forward with your application at this time. '
        'We appreciate the time you invested in our process and wish you the very best.')
PLAIN_NOISE = ('Your update from Contoh Corp. View details: https://example.invalid/a?b=1&c=2 Manage alerts: https://example.invalid/m '
               'Unsubscribe: https://example.invalid/u Help Center')
PAD = '<div style="padding:0;margin:0;color:#333333;font-family:Arial,sans-serif"></div>' * 1200            # ~90 KB of markup, no visible text
APPLIED_NOV7 = '<p><span>Applied on</span> <span>Nov 7</span></p>'
LINKEDIN_HTML = ('<html><head><title>Contoh</title></head><body>' + PAD + '<p>Your update from Contoh Corp</p><p>Contoh Engineer</p>' + APPLIED_NOV7
                 + '<p>' + PARA + '</p><p>Top jobs looking for your skills</p><p>Contoh Role at Lain Corp</p><p>Unsubscribe</p></body></html>')
BAD = 'we will not be moving forward with your application'


def run(parts, company='Contoh Corp', ms=DEC8):
    merged, built = extract.analyze_meta(message(parts, ms), company, ms)
    return merged, built


def html_body(inner): return '<html><body><p>Contoh Corp: thanks for applying.</p>' + inner + '</body></html>'
def html_part(markup): return part(markup, 'text/html')


class MergeTests(unittest.TestCase):
    def test_real_world_shape_plain_is_only_header_html_has_the_paragraph(self):
        self.assertGreater(len(LINKEDIN_HTML), 50_000)
        got, built = run([part(PLAIN_NOISE), html_part(LINKEDIN_HTML)])
        self.assertEqual((got['status_hint'], got['source'], got['applied_on'], got['_reason']), ('Rejected', 'html', '2026-11-07', 'DECIDED_BY_HTML'))
        self.assertIn(got['evidence'], built['sources']['html']['text']); self.assertNotIn(got['evidence'], built['sources']['plain']['text'])
        self.assertIn('will not be moving forward', got['evidence']); self.assertEqual(got['flags'], set())
        self.assertNotIn('Lain Corp', built['sources']['html']['text'])

    def test_plain_strong_html_unknown_and_both_agree_and_disagree(self):
        got, _ = run([part('Contoh Corp: ' + PARA), html_part(html_body('<p>Please see your dashboard.</p>'))])
        self.assertEqual((got['status_hint'], got['source'], got['_reason']), ('Rejected', 'plain', 'DECIDED_BY_PLAIN'))
        got, built = run([part('Contoh Corp: ' + PARA), html_part(html_body('<p>' + PARA + '</p>'))])
        self.assertEqual((got['status_hint'], got['source'], got['_reason']), ('Rejected', 'plain', 'BOTH_AGREE'))
        self.assertIn(got['evidence'], built['sources']['plain']['text'])
        got, _ = run([part('Contoh Corp: ' + PARA), html_part(html_body('<p>We are pleased to offer you a job offer.</p>'))])
        self.assertEqual((got['status_hint'], got['evidence'], got['_reason'], 'conflict' in got['flags']), ('Unknown', None, 'SOURCE_CONFLICT', True))

    def test_a_source_flagged_conflict_makes_everything_unknown(self):
        got, _ = run([part('Contoh Corp: if we will not be moving forward with you we will tell you.'), html_part(html_body('<p>' + PARA + '</p>'))])
        self.assertEqual((got['status_hint'], got['_reason'], 'conflict' in got['flags']), ('Unknown', 'CONFLICT', True))
        got, _ = run([part('Contoh Corp: we will not be moving forward. We would like to invite you to an interview.'), html_part(html_body('<p>Nothing here.</p>'))])
        self.assertEqual(got['status_hint'], 'Unknown')

    def test_applied_on_from_whichever_source_and_conflict_when_different(self):
        html = html_body('<p>Applied on Nov 7</p><p>' + PARA + '</p>')
        self.assertEqual(run([part('Contoh Corp: nothing.'), html_part(html)])[0]['applied_on'], '2026-11-07')
        self.assertEqual(run([part('Contoh Corp: Applied on Nov 7'), html_part(html_body('<p>nothing</p>'))])[0]['applied_on'], '2026-11-07')
        self.assertEqual(run([part('Contoh Corp: Applied on Nov 7'), html_part(html)])[0]['applied_on'], '2026-11-07')
        got, _ = run([part('Contoh Corp: Applied on Nov 8'), html_part(html)])
        self.assertEqual((got['applied_on'], 'applied_conflict' in got['flags'], got['status_hint']), (None, True, 'Rejected'))

    def test_one_source_only_is_used_as_before(self):
        self.assertEqual(run([part('Contoh Corp: ' + PARA)])[0]['source'], 'plain')
        self.assertEqual(run([html_part(html_body('<p>' + PARA + '</p>'))])[0]['source'], 'html')
        got, _ = run([part('Lain Corp: we will not be moving forward with your application.')])
        self.assertEqual((got['status_hint'], 'mismatch' in got['flags'], got['_reason']), ('Unknown', True, 'COMPANY_MISMATCH'))
        got, _ = run([])
        self.assertEqual((got['status_hint'], got['_reason'], 'body_unavailable' in got['flags']), ('Unknown', 'EMPTY_BODY', True))

    def test_oversize_html_is_skipped_and_only_plain_counts(self):
        huge = html_body('<p>' + BAD + '</p>') + '<!--' + 'x' * (210 * 1024) + '-->'
        got, built = run([part('Contoh Corp: nothing to see.'), part(huge, 'text/html')])
        self.assertEqual((got['status_hint'], 'truncated' in got['flags']), ('Unknown', True)); self.assertEqual(list(built['sources']), ['plain'])

    def test_evidence_is_literal_from_the_deciding_source(self):
        for parts, source in (([part(PLAIN_NOISE), html_part(LINKEDIN_HTML)], 'html'), ([part('Contoh Corp: ' + PARA), html_part(html_body('<p>x</p>'))], 'plain')):
            got, built = run(parts)
            self.assertEqual(got['source'], source); self.assertIn(got['evidence'], built['sources'][source]['text']); self.assertLessEqual(len(got['evidence']), 200)


HIDERS = [
    '<div style="display:none">{P}</div>', '<div style="DISPLAY : NONE !important">{P}</div>', '<div style="display/*x*/:none">{P}</div>', '<div style="visibility:hidden">{P}</div>',
    '<div style="opacity:0">{P}</div>', '<div style="opacity: 0.0 !important">{P}</div>', '<div style="font-size:0">{P}</div>', '<div style="font-size: 0px;">{P}</div>',
    '<div style="max-height:0">{P}</div>', '<div style="height:0;overflow:hidden">{P}</div>', '<div style="height:0px; overflow-y: hidden">{P}</div>',
    '<div style="width:0">{P}</div>', '<div style="mso-hide:all">{P}</div>', '<div hidden>{P}</div>', '<div HIDDEN="">{P}</div>', '<div aria-hidden="true">{P}</div>',
    '<span aria-hidden=" TRUE ">{P}</span>', '<div style="display:none;max-height:0px;overflow:hidden;mso-hide:all">{P}</div>',
    '<div style="display:none"><div style="display:block"><p>{P}</p></div></div>', '<head><title>{P}</title></head>', '<noscript>{P}</noscript>', '<template>{P}</template>',
    '<script>var a = "{P}";</script>', '<style>.a:after{{content:"{P}"}}</style>', '<!-- {P} -->', '<table><tr><td style="display:none">{P}</td></tr></table>',
]
SHOWN = ['<div style="opacity:0.5">{P}</div>', '<div style="font-size:12px">{P}</div>', '<div style="height:0">{P}</div>', '<div style="line-height:0">{P}</div>',
         '<div style="border-width:0">{P}</div>', '<div style="display:block">{P}</div>', '<div style="max-width:0">{P}</div>', '<div style="min-width:0">{P}</div>',
         '<div style="width:100%">{P}</div>', '<div style="visibility:visible">{P}</div>', '<div aria-hidden="false">{P}</div>', '<p>{P}</p>']


class HiddenTextTests(unittest.TestCase):
    def test_hidden_text_is_never_read(self):
        for phrase, kind in ((BAD, 'Rejected'), ('we are pleased to offer you a job offer', 'Offer')):
            for template in HIDERS:
                got, built = run([html_part(html_body(template.format(P=phrase)))])
                self.assertEqual(got['status_hint'], 'Unknown', template); self.assertNotIn(phrase, built['sources']['html']['text'], template)
        got, built = run([html_part(html_body('<div style="display:none">' + BAD + '</div>'))])
        self.assertEqual(built['sources']['html']['hidden'], (1, len(BAD)))

    def test_hidden_preheader_and_visible_paragraph(self):
        got, built = run([html_part(html_body('<div style="display:none;max-height:0;overflow:hidden">we are pleased to offer you a job offer</div><p>' + PARA + '</p>'))])
        self.assertEqual((got['status_hint'], got['_reason']), ('Rejected', 'DECIDED_BY_HTML'))
        self.assertEqual(got['flags'], set())                                          # hidden Offer text did not create a conflict

    def test_non_hidden_styles_stay_visible(self):
        for template in SHOWN:
            got, built = run([html_part(html_body(template.format(P=BAD)))])
            self.assertEqual(got['status_hint'], 'Rejected', template)

    def test_broken_html_does_not_leak(self):
        cases = ['<div style="display:none">' + BAD,                                                     # never closed
                 '<div style="display:none">' + BAD + '<p>more</p><div>x</div>',                         # never closed, children
                 '<div style="display:none>' + BAD,                                                     # unterminated attribute
                 '<div hidden><span>' + BAD + '</span></p></b></div3>',                                  # stray end tags do not unhide
                 '<div hidden><div>x</div><div>' + BAD,                                                  # outer never closed
                 '<div style=\'display:none\'><p>' + BAD + '<p>' + BAD,                                  # implied-end <p> siblings stay hidden
                 "<div style='display:none>" + BAD,                                                    # unterminated single quote
                 '<div hidden>' + '<div>' * 250 + BAD,
                 '<div ' * 3 + 'style="display:none">' + BAD,
                 '<div """display:none>' + BAD + '</div>',                                              # junk attribute name: doubt, hidden
                 '<div class="a"x"y>' + BAD + '</div>']
        for markup in cases:
            got, built = run([html_part('<p>Contoh Corp: hello.</p>' + markup)])
            self.assertEqual(got['status_hint'], 'Unknown', markup[:50]); self.assertNotIn('moving forward', built['sources']['html']['text'], markup[:50])

    def test_visible_text_after_a_properly_closed_hidden_block_is_read(self):
        got, _ = run([html_part(html_body('<div style="display:none"><span>junk</div><p>' + PARA + '</p>'))])
        self.assertEqual(got['status_hint'], 'Rejected')                                  # </div> closes the implied-open span too, like a browser

    def test_deep_nesting_is_treated_as_hidden(self):
        got, built = run([html_part(html_body('<div>' * (extract.MAX_NESTING + 20) + BAD + '</div>' * (extract.MAX_NESTING + 20)))])
        self.assertEqual(got['status_hint'], 'Unknown')

    def test_hidden_counts_include_descendants(self):
        _, built = run([html_part(html_body('<div style="display:none"><p>aa</p><p>bb</p></div>'))])
        self.assertEqual(built['sources']['html']['hidden'], (3, 4))

    def test_hidden_source_does_not_leak_flags_into_a_decided_source(self):
        got, _ = run([part('Lain Corp: hello'), html_part(html_body('<p>' + PARA + '</p>'))])
        self.assertEqual((got['status_hint'], got['source'], got['flags']), ('Rejected', 'html', set()))

    def test_void_and_unclosed_tags_still_separate_words(self):
        for html in ('Applied on<br>Nov 7', '<p>Applied on<p>Nov 7'):
            self.assertEqual(extract.html_text(html)[0].split(), ['Applied', 'on', 'Nov', '7'])

    def test_style_parser_units(self):
        self.assertTrue(extract.style_hidden('color:red; Display : None'))
        self.assertFalse(extract.style_hidden('color:red;height:0'))
        self.assertFalse(extract.style_hidden('')); self.assertFalse(extract.style_hidden('opacity:1'))


class RunTests(Case):
    def test_row_records_source_and_version_2_replaces_version_1(self):
        a = self.add(1, parts=[part(PLAIN_NOISE), html_part(LINKEDIN_HTML)])
        old = {'message_id': a, 'extractor_id': 'EX_UNKNOWN', 'extractor_version': 1, 'status_hint': 'Unknown', 'company': 'Contoh Corp', 'role': 'x', 'applied_on': None,
               'evidence': None, 'evidence_source': 'body', 'flags': [], 'created_at': 'x'}
        import json
        (self.dir / 'extractions.jsonl').write_text(json.dumps(old) + '\n')
        seen, real = [], extract.collector.os.replace
        from unittest.mock import patch
        from pathlib import Path
        with patch('careerpilot_mail_collector.os.replace', side_effect=lambda x, y: (seen.append(Path(x).name), real(x, y))[1]):
            code, out = self.main('--extract')
        self.assertEqual(code, 0); self.assertIn('Rejected=1', out); self.assertEqual(seen, ['extractions.jsonl.tmp'])
        (row,) = self.store()
        self.assertEqual((row['extractor_version'], row['source'], row['applied_on'], row['status_hint']), (2, 'html', '2026-11-07', 'Rejected'))
        self.assertEqual(extract.EXTRACTOR_VERSION, 2)
        calls = len(self.gmail.calls); before = (self.dir / 'extractions.jsonl').read_bytes()
        self.assertIn('diproses=0', self.main('--extract')[1]); self.assertEqual(len(self.gmail.calls), calls); self.assertEqual((self.dir / 'extractions.jsonl').read_bytes(), before)
        stored = before.decode('utf-8')
        for leak in (SECRET, 'Top jobs', 'Lain Corp', 'example.invalid'): self.assertNotIn(leak, stored)

    def test_diagnose_prints_both_sources_without_any_text(self):
        html = html_body('<div style="display:none">' + BAD + ' ' + SECRET + '</div><p>' + PARA + '</p>')
        a = self.add(1, parts=[part('Contoh Corp ' + PLAIN_NOISE + ' ' + SECRET + 'PLAIN'), html_part(html)])
        before = {f.name: f.read_bytes() for f in self.dir.iterdir()}
        code, out = self.main('--diagnose', a[:10])
        self.assertEqual(code, 0)
        for line in ('== sumber plain: panjang_mentah=', '== sumber html: panjang_mentah=', f'html tersembunyi dibuang: elemen=1 karakter={len(BAD + " " + SECRET)}',
                     'keputusan sumber plain:', 'keputusan sumber html:', 'sumber=html', 'alasan=DECIDED_BY_HTML', 'penanda dipakai memotong:', 'perusahaan (triase, ternormalisasi):'):
            self.assertIn(line, out)
        self.assertEqual(out.count('penanda dipakai memotong:'), 2)
        for leak in (SECRET, 'Contoh Corp', 'Contoh Engineer', 'Thank you', 'example.invalid', 'Pengirim', 'Your application to'): self.assertNotIn(leak, out)
        self.assertEqual({f.name: f.read_bytes() for f in self.dir.iterdir()}, before)
        for leak in (SECRET, 'Contoh'): self.assertNotIn(leak, self.log())

    def test_diagnose_reason_codes(self):
        cases = {'BOTH_AGREE': [part('Contoh Corp: ' + PARA), html_part(html_body('<p>' + PARA + '</p>'))],
                 'DECIDED_BY_PLAIN': [part('Contoh Corp: ' + PARA), html_part(html_body('<p>hello</p>'))],
                 'SOURCE_CONFLICT': [part('Contoh Corp: ' + PARA), html_part(html_body('<p>we are pleased to offer you a job offer</p>'))],
                 'NO_STRONG_PHRASE': [part('Contoh Corp: hello there'), html_part(html_body('<p>hello</p>'))],
                 'DECIDED_BY_HTML': [part(PLAIN_NOISE), html_part(LINKEDIN_HTML)]}
        for reason, parts in cases.items():
            ident = self.add(len(self.rows) + 1, parts=parts)
            code, out = self.main('--diagnose', ident)
            self.assertEqual(code, 0, reason); self.assertIn(f'alasan={reason} ==', out, reason)


if __name__ == '__main__':
    unittest.main()
