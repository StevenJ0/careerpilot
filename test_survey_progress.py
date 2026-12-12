"""Light tests for survey_progress_emails: the date/time/zone recognisers must not miscount, and nothing sensitive may be printed."""
import base64
import io
import unittest
from unittest.mock import patch

import survey_progress_emails as survey

SECRETS = ('SUBJEK-RAHASIA', 'Rina Putri', 'rina.putri@', 'https://zoom.us/j/123456789?pwd=RAHASIA', 'isi-badan-rahasia')


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode()


def message(plain=None, html=None, ics=None, ics_file=None):
    parts = []
    if plain is not None: parts.append({'mimeType': 'text/plain', 'filename': '', 'body': {'data': b64(plain), 'size': len(plain)}})
    if html is not None: parts.append({'mimeType': 'text/html', 'filename': '', 'body': {'data': b64(html), 'size': len(html)}})
    if ics is not None: parts.append({'mimeType': 'text/calendar', 'filename': '', 'body': {'data': b64(ics), 'size': len(ics)}})
    if ics_file: parts.append({'mimeType': 'application/ics', 'filename': 'invite.ics', 'body': {'size': 500}})
    return {'payload': {'mimeType': 'multipart/mixed', 'body': {'size': 0}, 'parts': parts}}


ICS = 'BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nSUMMARY:RAHASIA\r\nDTSTART;TZID=Asia/Jakarta:20261215T100000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'


class ScanTests(unittest.TestCase):
    def test_each_date_format_is_counted_once(self):
        cases = {'Interview 9 Dec 2026 at 10:00': 'D Mon YYYY', '09 Des 2026': 'D Mon YYYY', 'December 9, 2026': 'Mon D, YYYY', '2026-12-09': 'YYYY-MM-DD',
                 '15/12/2026': 'DD/MM/YYYY', '15.12.2026': 'DD/MM/YYYY', '9 Desember': 'D Mon (tanpa tahun)', 'Senin, 21 Desember 2026': 'D Mon YYYY'}
        for text, name in cases.items():
            scan = survey.scan_text(text)
            self.assertEqual((dict(scan['date_formats']), scan['distinct_dates']), ({name: 1}, 1), text)

    def test_one_date_is_not_counted_by_two_formats(self):
        scan = survey.scan_text('9 Dec 2026'); self.assertEqual(sum(scan['date_formats'].values()), 1); self.assertEqual(scan['no_year'], 0)
        self.assertEqual(survey.scan_text('9 Dec 2026, 09 Des 2026 and 2026-12-09')['distinct_dates'], 1)       # the same day three ways
        self.assertEqual(survey.scan_text('9 Dec 2026 or 10 Dec 2026')['distinct_dates'], 2)

    def test_year_missing_and_ambiguous_numeric_dates_are_flagged(self):
        self.assertEqual(survey.scan_text('10 Dec')['no_year'], 1)
        self.assertEqual(survey.scan_text('Dec 10')['no_year'], 1)
        self.assertEqual(survey.scan_text('05/12/2026')['ambiguous_numeric'], 1)
        self.assertEqual(survey.scan_text('25/12/2026')['ambiguous_numeric'], 0)
        self.assertEqual(survey.scan_text('05/05/2026')['ambiguous_numeric'], 0)
        self.assertEqual(survey.scan_text('5/12/26')['ambiguous_numeric'], 1)
        self.assertEqual(survey.scan_text('2026-13-45')['distinct_dates'], 0)

    def test_times_ranges_and_zones(self):
        scan = survey.scan_text('9 Dec 2026, 10:00 - 11:30 WIB')
        self.assertEqual((dict(scan['time_formats']), dict(scan['zones']), scan['date_time_pairs']), ({'HH:MM-HH:MM (rentang)': 1}, {'WIB/WITA/WIT': 1}, 1))
        self.assertEqual(dict(survey.scan_text('10:00 (GMT+7)')['zones']), {'GMT+7/UTC+7': 1})
        self.assertEqual(dict(survey.scan_text('10:00 UTC')['zones']), {'GMT/UTC': 1})
        self.assertEqual(dict(survey.scan_text('pukul 14.30 WIB')['time_formats']), {'pukul/jam HH.MM': 1})
        self.assertEqual(dict(survey.scan_text('at 3 PM')['time_formats']), {'H AM/PM': 1})
        self.assertEqual(survey.scan_text('versi 2.15 harga 10.000')['time_formats'], {})
        self.assertEqual(survey.scan_text('9 Dec 2026')['date_time_pairs'], 0)
        self.assertEqual(survey.scan_text('9 Dec 2026 ' + 'x' * 200 + ' 10:00')['date_time_pairs'], 0)

    def test_conference_domains_only(self):
        text = 'https://us02web.zoom.us/j/1?pwd=A https://meet.google.com/abc-def https://example.com/zoom.us https://notzoom.us/x'
        self.assertEqual(survey.conference_domains(text), ['meet.google.com', 'zoom.us'])
        self.assertEqual(survey.conference_domains('https://teams.microsoft.com/l/meetup'), ['teams.microsoft.com'])

    def test_calendar_structure(self):
        self.assertEqual(survey.scan_calendar(ICS), {'events': 1, 'dtstart': {'TZID': 1}, 'method': 'REQUEST'})
        self.assertEqual(survey.scan_calendar('BEGIN:VEVENT\nDTSTART:20261215T030000Z\nBEGIN:VEVENT\nDTSTART:20261216T030000\n')['dtstart'], {'UTC': 1, 'floating': 1})
        self.assertEqual(survey.scan_calendar('BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261215\n')['dtstart'], {'DATE': 1})


class ClassTests(unittest.TestCase):
    def klass(self, meta, rule=True): return survey.classify(survey.analyse_message(meta), rule)

    def test_ics_with_one_event_and_a_zone_is_deterministic(self):
        self.assertEqual(self.klass(message(plain='Undangan interview', ics=ICS))[0], 'DETERMINISTIK_ICS')
        self.assertEqual(self.klass(message(plain='x', ics=ICS.replace('TZID=Asia/Jakarta', '')))[0], 'AMBIGU')                 # floating start: no zone

    def test_an_attachment_ics_is_reported_separately(self):
        self.assertEqual(self.klass(message(plain='lihat lampiran', ics_file=True))[0], 'ICS_LAMPIRAN')

    def test_single_unambiguous_text_date_with_time_and_zone(self):
        self.assertEqual(self.klass(message(plain='Interview pada 9 Dec 2026 pukul 10:00 WIB'))[0], 'DETERMINISTIK_TEKS')
        self.assertEqual(self.klass(message(html='<p>Interview: <b>9 Dec 2026</b>, 10:00 WIB</p>'))[0], 'DETERMINISTIK_TEKS')

    def test_ambiguous_reasons(self):
        cases = {'Pilih: 9 Dec 2026 10:00 WIB atau 10 Dec 2026 10:00 WIB': 'beberapa_tanggal', 'Interview 9 Dec 2026 10:00': 'tanpa_zona_waktu',
                 'Interview 9 Dec 10:00 WIB': 'tanpa_tahun', 'Interview 05/12/2026 10:00 WIB': 'format_numerik_ambigu', 'Interview 9 Dec 2026 WIB': 'tanpa_jam_dekat_tanggal'}
        for text, reason in cases.items():
            klass, why = self.klass(message(plain=text)); self.assertEqual(klass, 'AMBIGU', text); self.assertIn(reason, why, text)

    def test_keyword_without_date_needs_a_model_and_the_rest_is_no_invitation(self):
        self.assertEqual(self.klass(message(plain='Kami mengundang Anda interview, balas email ini'), rule=False)[0], 'BUTUH_MODEL')
        self.assertEqual(self.klass(message(plain='Terima kasih'), rule=False)[0], 'TIDAK_ADA_UNDANGAN')
        self.assertEqual(self.klass(message(plain='Terima kasih'), rule=True)[0], 'BUTUH_MODEL')

    def test_a_date_without_invitation_context_is_not_an_invitation(self):
        klass, why = self.klass(message(plain='Akun Anda masuk pada 9 Dec 2026 10:00 WIB dari perangkat baru'), rule=False)
        self.assertEqual((klass, why), ('TIDAK_ADA_UNDANGAN', ['tanggal_tanpa_kata_kunci_undangan']))
        self.assertEqual(self.klass(message(plain='Undangan: 9 Dec 2026 10:00 WIB'), rule=False)[0], 'DETERMINISTIK_TEKS')            # a body keyword is context


class OutputTests(unittest.TestCase):
    def run_survey(self, fetch_bodies=True):
        queue = [{'message_id': f'{n:016x}', 'internal_date_ms': n, 'from_domain': dom, 'from_name': 'Rina Putri', 'subject': 'SUBJEK-RAHASIA interview undangan'}
                 for n, dom in ((1, 'jobs.example.invalid'), (2, 'linkedin.com'), (3, 'jobs.example.invalid'))]
        rows = [{'message_id': queue[0]['message_id'], 'label': 'PROGRESS', 'rule_id': 'P_CAL_INTERVIEW', 'status_hint': 'Interview', 'auth_weak': False},
                {'message_id': queue[1]['message_id'], 'label': 'CONFIRMATION', 'rule_id': 'C_LINKEDIN_SENT', 'auth_weak': False},
                {'message_id': queue[2]['message_id'], 'label': 'UNMATCHED', 'rule_id': 'NONE', 'auth_weak': True}]
        body = message(plain='isi-badan-rahasia Rina Putri 9 Dec 2026 10:00 WIB https://zoom.us/j/123456789?pwd=RAHASIA rina.putri@jobs.example.invalid')
        lines = []
        with patch.object(survey.probe, 'usable_token', return_value={'access_token': 'x'}), patch.object(survey, 'fetch', return_value=body) as fetch:
            counts = survey.survey(None, queue, rows, [], fetch_bodies, out=lines.append)
        return '\n'.join(lines), counts, fetch

    def test_report_has_ids_and_structure_but_no_text(self):
        text, counts, fetch = self.run_survey()
        for secret in SECRETS: self.assertNotIn(secret, text)
        self.assertNotIn('Rina', text); self.assertIn('00000000', text); self.assertIn('konferensi=zoom.us', text)
        self.assertEqual((counts['DETERMINISTIK_TEKS'], counts['NOISE_BERKATA_KUNCI']), (2, 1))                     # the CONFIRMATION row is noise, reported apart
        self.assertEqual(fetch.call_count, 3)                                                       # subject keyword makes the CONFIRMATION row a candidate too
        self.assertIn('domain_dikenal=ya', text); self.assertIn('domain_dikenal=tidak', text)

    def test_no_body_mode_never_fetches(self):
        text, counts, fetch = self.run_survey(fetch_bodies=False)
        fetch.assert_not_called(); self.assertEqual(counts['BODY_TIDAK_DIAMBIL'], 3); self.assertIn('body=tidak_diambil', text)

    def test_only_candidates_are_fetched(self):
        queue = [{'message_id': f'{n:016x}', 'internal_date_ms': n, 'from_domain': 'a.invalid', 'subject': 'promo'} for n in (1, 2)]
        rows = [{'message_id': queue[0]['message_id'], 'label': 'IGNORE_NOISE', 'rule_id': 'N_PROMO'}, {'message_id': queue[1]['message_id'], 'label': 'AUTH_FAIL', 'rule_id': 'AUTH_FAIL'}]
        with patch.object(survey.probe, 'usable_token') as token, patch.object(survey, 'fetch') as fetch:
            survey.survey(None, queue, rows, [], True, out=lambda *_: None)
        fetch.assert_not_called(); token.assert_not_called()


if __name__ == '__main__':
    unittest.main()
