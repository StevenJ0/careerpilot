"""CareerPilot: read-only survey of progress emails (interview / test / assessment invitations). Prints STRUCTURE only.

Reads queue.jsonl, triage.jsonl and extractions.jsonl (never writes them) and, for candidate emails only, fetches the body through the existing
Gmail read-only path (probe.gmail_get_body for PROGRESS rows, probe.gmail_get with the same fixed format/fields for the others). The body stays in
memory. Printed: counts, rule/format names, sender DOMAINS (known conference domains only for links), the 8-character message id. Never printed:
subject, body text, sender name or address, full links, people's names, secrets. No model, no network except those Gmail GETs. Attachments are not requested.
"""
import argparse
import base64
import json
import re
import sys
from collections import Counter
from pathlib import Path

import careerpilot_mail_collector as collector
import careerpilot_mail_extract as extract
import careerpilot_mail_probe as probe
import careerpilot_mail_triage as triage

MONTH = (r'(?:jan(?:uari|uary)?|feb(?:ruari|ruary)?|mar(?:et|ch)?|apr(?:il)?|mei|may|jun[ie]?|jul[iy]?|agu(?:stus)?|ags|aug(?:ust)?|sept?(?:ember)?|'
         r'okt(?:ober)?|oct(?:ober)?|nov(?:ember)?|des(?:ember)?|dec(?:ember)?)')
MONTH_NUMBER = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'mei': 5, 'may': 5, 'jun': 6, 'jul': 7, 'agu': 8, 'ags': 8, 'aug': 8, 'sep': 9, 'okt': 10, 'oct': 10, 'nov': 11, 'des': 12, 'dec': 12}
DATE_FORMATS = (                                                # (name, regex, how to read it); order matters: longer forms first
    ('D Mon YYYY', re.compile(rf'\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({MONTH})\b\.?,?\s+(\d{{4}})\b', re.I), 'dmy'),
    ('Mon D, YYYY', re.compile(rf'\b({MONTH})\b\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b', re.I), 'mdy'),
    ('YYYY-MM-DD', re.compile(r'\b(\d{4})-(\d{2})-(\d{2})\b'), 'ymd'),
    ('DD/MM/YYYY', re.compile(r'\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b'), 'num'),
    ('DD/MM/YY', re.compile(r'\b(\d{1,2})[/-](\d{1,2})[/-](\d{2})\b'), 'num2'),
    ('D Mon (tanpa tahun)', re.compile(rf'\b(\d{{1,2}})\s+({MONTH})\b(?!\.?,?\s+\d{{4}})', re.I), 'noyear'),
    ('Mon D (tanpa tahun)', re.compile(rf'\b({MONTH})\b\.?\s+(\d{{1,2}})\b(?![\d:]|\.?,?\s+\d{{4}})', re.I), 'noyear_md'),
)
TIME_FORMATS = (
    ('HH:MM-HH:MM (rentang)', re.compile(r'\b(?:[01]?\d|2[0-3])[:.][0-5]\d\s*(?:-|–|—|to|sampai|s/d|until)\s*(?:[01]?\d|2[0-3])[:.][0-5]\d\b', re.I)),
    ('H AM/PM', re.compile(r'\b(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:am|pm)\b', re.I)),
    ('pukul/jam HH.MM', re.compile(r'\b(?:pukul|jam)\s+(?:[01]?\d|2[0-3])[.:][0-5]\d\b', re.I)),
    ('HH:MM', re.compile(r'(?<![\d:.])(?:[01]?\d|2[0-3]):[0-5]\d(?![\d:])')),
)
TZ_FORMATS = (('WIB/WITA/WIT', re.compile(r'\b(?:WIB|WITA|WIT)\b')), ('GMT+7/UTC+7', re.compile(r'\b(?:GMT|UTC)\s*[+-]\s*\d{1,2}(?::?\d{2})?\b', re.I)),
              ('GMT/UTC', re.compile(r'\b(?:GMT|UTC)\b(?!\s*[+-])', re.I)), ('Asia/Jakarta', re.compile(r'Asia/Jakarta', re.I)))
KEYWORDS = ('interview', 'wawancara', 'assessment', 'psikotes', 'tes', 'test', 'invitation', 'undangan')
KEYWORD = re.compile(r'\b(' + '|'.join(KEYWORDS) + r')\b', re.I)
CONFERENCE = ('zoom.us', 'meet.google.com', 'teams.microsoft.com', 'teams.live.com', 'webex.com', 'whereby.com', 'skype.com', 'gotomeeting.com',
              'bluejeans.com', 'hirevue.com', 'calendly.com')
HOST = re.compile(r'https?://([^/\s<>"\')?#]+)', re.I)
CANDIDATE_RULES = ('P_CAL_INTERVIEW', 'P_CAL_INVITE', 'P_ASSESSMENT_INVITE', 'P_TEST_INVITE', 'P_TEST_REMINDER', 'P_RESULT_GENERIC')
CLASSES = ('DETERMINISTIK_ICS', 'DETERMINISTIK_TEKS', 'ICS_LAMPIRAN', 'AMBIGU', 'BUTUH_MODEL', 'TIDAK_ADA_UNDANGAN', 'NOISE_BERKATA_KUNCI', 'BODY_TIDAK_DIAMBIL')
NOISE_LABELS = ('IGNORE_NOISE', 'CONFIRMATION', 'INFO')


# ---------------------------------------------------------------- pattern recognisers (pure, tested)

def month_number(word):
    return MONTH_NUMBER[word.lower()[:3]]


def read_date(kind, groups):
    """(normalised key, has_year, ambiguous). Numeric day/month order cannot be known when both parts are <= 12 and differ."""
    try:
        if kind == 'dmy':
            return (int(groups[2]), month_number(groups[1]), int(groups[0])), True, False
        if kind == 'mdy':
            return (int(groups[2]), month_number(groups[0]), int(groups[1])), True, False
        if kind == 'ymd':
            return (int(groups[0]), int(groups[1]), int(groups[2])), True, False
        if kind == 'num':
            a, b, year = int(groups[0]), int(groups[1]), int(groups[2])
            if a > 12 and b <= 12:
                return (year, b, a), True, False
            if b > 12 and a <= 12:
                return (year, a, b), True, False
            return (year, min(a, b), max(a, b)) if a != b else (year, a, b), True, a != b
        if kind == 'num2':
            return ('yy', int(groups[0]), int(groups[1]), int(groups[2])), False, True
        if kind == 'noyear':
            return (None, month_number(groups[1]), int(groups[0])), False, False
        return (None, month_number(groups[0]), int(groups[1])), False, False
    except (KeyError, ValueError):
        return None


def scan_text(text):
    """Structure of the dates, times and time zones in a text. Returns counts/names only; the text itself is not kept."""
    taken, dates, formats = [], {}, Counter()
    for name, pattern, kind in DATE_FORMATS:
        for match in pattern.finditer(text):
            if any(s < match.end() and match.start() < e for s, e in taken):          # already part of a longer date form
                continue
            read = read_date(kind, match.groups())
            if read is None:
                continue
            key, has_year, ambiguous = read
            if kind == 'ymd' and not (1 <= key[1] <= 12 and 1 <= key[2] <= 31):
                continue
            if kind in ('dmy', 'mdy') and not (1 <= key[2] <= 31):
                continue
            taken.append((match.start(), match.end()))
            dates.setdefault(key, []).append((match.start(), name, has_year, ambiguous)); formats[name] += 1
    times, time_formats, spans = [], Counter(), []
    for name, pattern in TIME_FORMATS:
        for match in pattern.finditer(text):
            if any(s < match.end() and match.start() < e for s, e in spans):
                continue
            spans.append((match.start(), match.end())); times.append(match.start()); time_formats[name] += 1
    zones = Counter(name for name, pattern in TZ_FORMATS for _ in pattern.finditer(text))
    positions = [(pos, entry) for entries in dates.values() for pos, *entry in entries]
    pairs = sum(any(abs(pos - t) <= 80 for t in times) for pos, _ in positions)
    flat = [e for entries in dates.values() for e in entries]
    return {'distinct_dates': len(dates), 'date_formats': formats, 'time_formats': time_formats, 'zones': zones, 'date_time_pairs': pairs,
            'no_year': sum(not e[2] for e in flat), 'ambiguous_numeric': sum(bool(e[3]) for e in flat)}


def conference_domains(text):
    found = set()
    for host in HOST.findall(text):
        host = host.lower().split('@')[-1].split(':')[0]
        found.update(d for d in CONFERENCE if host == d or host.endswith('.' + d))
    return sorted(found)


def scan_calendar(text):
    """Structure of an inline text/calendar part: event count, DTSTART kind, METHOD. No SUMMARY, DESCRIPTION, LOCATION or attendee is read."""
    unfolded = re.sub(r'\r?\n[ \t]', '', text)
    starts = re.findall(r'^DTSTART([^:\r\n]*):(\S*)', unfolded, re.M)
    kinds = Counter('TZID' if 'TZID' in params else ('DATE' if 'VALUE=DATE' in params and 'T' not in value else ('UTC' if value.endswith('Z') else 'floating')) for params, value in starts)
    method = re.search(r'^METHOD:([A-Z-]{3,12})\s*$', unfolded, re.M)
    return {'events': len(re.findall(r'^BEGIN:VEVENT', unfolded, re.M)), 'dtstart': dict(kinds), 'method': method.group(1) if method else None}


def walk(part, found=None):
    """Every MIME part of a full message (the structure the existing BODY_FIELDS request returns)."""
    found = [] if found is None else found
    if isinstance(part, dict):
        found.append(part)
        for sub in part.get('parts') or []:
            walk(sub, found)
    return found


def decode(data):
    try:
        return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode('utf-8', errors='replace')
    except ValueError:
        return ''


def analyse_message(meta):
    """Structure of one full message. `text` is local and dropped."""
    parts = walk((meta or {}).get('payload'))
    mimes = Counter(str(p.get('mimeType') or '').lower() for p in parts)
    calendar_parts, ics_names = [], 0
    for part in parts:
        body = part.get('body') if isinstance(part.get('body'), dict) else {}
        mime, name = str(part.get('mimeType') or '').lower(), str(part.get('filename') or '').lower()
        if name.endswith('.ics'):
            ics_names += 1
        if mime == 'text/calendar':
            calendar_parts.append({'size': body.get('size') if isinstance(body.get('size'), int) else 0, 'inline': isinstance(body.get('data'), str) and bool(body.get('data')),
                                   'attachment': bool(name), **(scan_calendar(decode(body['data'])) if isinstance(body.get('data'), str) else {})})
    found, stats = {}, {'total': 0, 'truncated': False}
    extract.collect_parts((meta or {}).get('payload'), 0, found, stats)
    texts = [extract.sanitize(t) for t, _ in found.get('text/plain', [])] + [extract.sanitize(extract.html_text(t)[0]) for t, _ in found.get('text/html', [])]
    raw = ' '.join(t for kind in found.values() for t, _ in kind)                     # raw markup keeps hrefs, which visible text lacks
    sources = [scan_text(t) for t in texts]
    best = max(sources, key=lambda s: (s['date_time_pairs'], s['distinct_dates']), default=scan_text(''))
    return {'mimes': mimes, 'calendar': calendar_parts, 'ics_files': ics_names, 'scan': best, 'conference': conference_domains(raw),
            'keywords': sorted({k.lower() for t in texts for k in KEYWORD.findall(t)}), 'truncated': stats['truncated']}


def classify(info, context):
    """(class, reasons). `context` = a P_* rule or an invitation keyword in the subject; body keywords count too. A date alone is not an invitation
    (security notices carry date+time+zone as well). Deterministic only: an ICS with one event and a UTC/TZID start, or ONE unambiguous dated+timed+zoned text."""
    ready = [c for c in info['calendar'] if c.get('inline') and c.get('events') == 1 and set(c.get('dtstart', {})) <= {'UTC', 'TZID'} and c.get('dtstart')]
    if ready:
        return 'DETERMINISTIK_ICS', []
    scan, reasons = info['scan'], []
    if info['ics_files'] or any(not c.get('inline') for c in info['calendar']):
        return 'ICS_LAMPIRAN', ['isi .ics ada di lampiran (jalur lampiran belum ada)']
    dated = scan['distinct_dates'] > 0 or scan['time_formats']
    if scan['distinct_dates'] > 1:
        reasons.append('beberapa_tanggal')
    if scan['distinct_dates'] and not scan['date_time_pairs']:
        reasons.append('tanpa_jam_dekat_tanggal')
    if scan['no_year']:
        reasons.append('tanpa_tahun')
    if scan['ambiguous_numeric']:
        reasons.append('format_numerik_ambigu')
    if scan['distinct_dates'] and not scan['zones']:
        reasons.append('tanpa_zona_waktu')
    if info['calendar']:
        reasons.append('ics_tanpa_dtstart_pasti')
    context = context or bool(info['keywords'])
    if not context:
        return 'TIDAK_ADA_UNDANGAN', ['tanggal_tanpa_kata_kunci_undangan'] if dated else []
    if scan['distinct_dates'] == 1 and scan['date_time_pairs'] and scan['zones'] and not reasons:
        return 'DETERMINISTIK_TEKS', []
    if dated or info['calendar']:
        return 'AMBIGU', reasons
    return 'BUTUH_MODEL', ['kata_kunci_tanpa_tanggal']


# ---------------------------------------------------------------- survey

def known_domains():
    return {d for rule in triage.RULES for d in rule.domains}


def is_known(domain):
    domain = (domain or '').lower()
    return any(domain == d or domain.endswith('.' + d) for d in known_domains())


def candidates(queue, rows):
    """Rows whose body is worth a look: the P_* rules, NEEDS_REVIEW, UNMATCHED, and any row whose SUBJECT (read locally, never printed) has a keyword."""
    by_id = {r['message_id']: r for r in queue}
    chosen = []
    for row in rows:
        subject = triage.normalize((by_id.get(row['message_id']) or {}).get('subject'))
        reasons = [name for name, hit in (('rule_P', row['rule_id'] in CANDIDATE_RULES), ('label_review', row['label'] in ('NEEDS_REVIEW', 'UNMATCHED')),
                                          ('kata_kunci_subjek', bool(KEYWORD.search(subject)))) if hit]
        if reasons and row['label'] not in ('AUTH_FAIL',):
            chosen.append((row, reasons))
    return chosen, by_id


def fetch(deps, token, row):
    if row['label'] == 'PROGRESS':
        return probe.gmail_get_body(deps, token, row['message_id'], [row])
    return probe.gmail_get(deps, token, f"users/me/messages/{row['message_id']}", {'format': 'full', 'fields': probe.BODY_FIELDS})


def line(row, by_id, reasons, info, klass, why):
    queue_row = by_id.get(row['message_id']) or {}
    auth = 'gagal' if row.get('spoof_suspect') or row['label'] == 'AUTH_FAIL' else ('lemah' if row.get('auth_weak') else 'ok')
    parts = [row['message_id'][:8], f"{row['label']}/{row['rule_id']}", f"domain={probe.printable(queue_row.get('from_domain'), 60) or '-'}",
             'domain_dikenal=' + ('ya' if is_known(queue_row.get('from_domain')) else 'tidak'), 'auth=' + auth, 'sebab=' + ','.join(reasons)]
    if info is None:
        parts.append('body=tidak_diambil')
    else:
        scan = info['scan']
        parts += ['mime=' + ','.join(f'{m}x{n}' for m, n in sorted(info['mimes'].items()) if m.startswith(('text/', 'multipart/alt'))) or '-',
                  'ics_inline=' + (';'.join(f"{c.get('size')}B/{c.get('events', '?')}ev/{'+'.join(sorted(c.get('dtstart', {}))) or 'tanpa_dtstart'}/{c.get('method') or '-'}"
                                             for c in info['calendar'] if c.get('inline')) or 'tidak'),
                  f"ics_lampiran={info['ics_files'] + sum(not c.get('inline') for c in info['calendar'])}",
                  'format_tanggal=' + (','.join(f'{n}x{c}' for n, c in scan['date_formats'].items()) or '-'), f"tanggal_berbeda={scan['distinct_dates']}",
                  'format_jam=' + (','.join(f'{n}x{c}' for n, c in scan['time_formats'].items()) or '-'), f"pasangan_tgl_jam={scan['date_time_pairs']}",
                  'zona=' + (','.join(scan['zones']) or '-'), 'konferensi=' + (','.join(info['conference']) or '-'), 'kata_kunci_isi=' + (','.join(info['keywords']) or '-')]
    parts.append('KELAS=' + klass + (f" ({','.join(why)})" if why else ''))
    return ' | '.join(parts)


def survey(deps, queue, rows, extractions, fetch_bodies=True, out=print):
    out(f'== 1. Hitungan triage ({len(rows)} email)')
    for key, n in sorted(Counter(f"{r['label']}/{r['rule_id']}" for r in rows).items(), key=lambda kv: (-kv[1], kv[0])):
        out(f'  {key}: {n}')
    by_id = {r['message_id']: r for r in queue}
    relevant = [r for r in rows if r['label'] in ('PROGRESS', 'NEEDS_REVIEW', 'UNMATCHED') or r['rule_id'] == 'KEYWORD']
    out(f'== 1b. Domain pengirim untuk PROGRESS / NEEDS_REVIEW / UNMATCHED / KEYWORD ({len(relevant)} email)')
    for domain, n in Counter(probe.printable((by_id.get(r['message_id']) or {}).get('from_domain'), 60) or '-' for r in relevant).most_common():
        out(f"  {domain}: {n}  ({'dikenal rule' if is_known(domain) else 'tidak dikenal rule'})")
    extracted = {e.get('message_id') for e in extractions if isinstance(e, dict)}
    chosen, by_id = candidates(queue, rows)
    out(f'== 2/3. Email kandidat undangan: {len(chosen)} (sudah punya ekstraksi: {sum(r["message_id"] in extracted for r, _ in chosen)})')
    token, results = (probe.usable_token(deps) if fetch_bodies and chosen else None), []
    for row, reasons in chosen:
        info = None
        if token:
            try:
                info = analyse_message(fetch(deps, token, row))
            except (probe.MailError, KeyError, ValueError, TypeError) as error:
                reasons = reasons + [f'gagal_ambil:{getattr(error, "label", type(error).__name__)}']
        klass, why = classify(info, 'rule_P' in reasons or 'kata_kunci_subjek' in reasons) if info else ('BODY_TIDAK_DIAMBIL', [])
        if klass in ('DETERMINISTIK_TEKS', 'AMBIGU', 'BUTUH_MODEL') and row['label'] in NOISE_LABELS:        # the rules already call it noise/confirmation: report apart
            klass, why = 'NOISE_BERKATA_KUNCI', [f'asli={klass}']
        results.append((row, klass, why, info)); out('  ' + line(row, by_id, reasons, info, klass, why))
    counts = Counter(k for _, k, _, _ in results)
    out('== 4. Kesimpulan kandidat')
    for klass in CLASSES:
        out(f'  {klass}: {counts.get(klass, 0)}')
    reasons = Counter(r for _, k, why, _ in results if k == 'AMBIGU' for r in why)
    out('  alasan AMBIGU: ' + (', '.join(f'{r}={n}' for r, n in reasons.most_common()) or '-'))
    out('  known: domain dikenal=' + str(sum(is_known((by_id.get(r['message_id']) or {}).get('from_domain')) for r, *_ in results)) + f' dari {len(results)}')
    return counts


def main(argv=None, deps=None):
    parser = argparse.ArgumentParser(description='Survei struktur email progres (hanya baca; tanpa subjek/isi).')
    parser.add_argument('--no-body', action='store_true', help='jangan ambil body dari Gmail (hanya queue/triage/extractions)')
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    deps = deps or probe.Deps()
    try:
        base = Path(deps.directory or probe.mail_dir())
        queue = collector.load_queue(probe.Deps(directory=base))
        rows = triage.load_triage(probe.Deps(directory=base))
        try:
            extractions = [json.loads(l) for l in (base / 'extractions.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
        except FileNotFoundError:
            extractions = []
        survey(deps, queue, rows, extractions, not args.no_body)
        return 0
    except (probe.MailError, ValueError) as error:
        print('Gagal:', probe.EXPLAIN.get(getattr(error, 'label', ''), getattr(error, 'label', 'data tidak terbaca')))
        return 1
    finally:
        getattr(deps.http, 'close', lambda: None)()


if __name__ == '__main__':
    raise SystemExit(main())
