"""CareerPilot email intelligence, stage B: deterministic triage of queue.jsonl metadata (no network, no body, no model).

Rules are DATA (RULES below). Order of evaluation: AUTH_FAIL, then STAGES (PROGRESS, CONFIRMATION/INFO, IGNORE_NOISE),
then strong-keyword fallback (NEEDS_REVIEW), then UNMATCHED. queue.jsonl is only read; results go to triage.jsonl.
"""
import argparse
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import careerpilot_mail_collector as collector
import careerpilot_mail_probe as probe          # Deps / MailError / printable / bounded only; nothing that talks to a network
from careerpilot_reminder import LockBusy, run_lock

LABELS = ('IGNORE_NOISE', 'CONFIRMATION', 'INFO', 'PROGRESS', 'NEEDS_REVIEW', 'AUTH_FAIL', 'UNMATCHED')
STAGES = (('PROGRESS',), ('CONFIRMATION', 'INFO'), ('IGNORE_NOISE',))
MAX_FIELD = 120
LOG_FILE = Path(__file__).resolve().parent / '.careerpilot-mail-triage.log'
EXPLAIN = {**collector.EXPLAIN, 'triage_rusak': 'triage.jsonl rusak/tak terbaca; tidak diproses ulang otomatis. Periksa atau hapus manual.'}


@dataclass(frozen=True)
class Rule:
    id: str
    label: str
    subject: re.Pattern
    domains: tuple = ()                 # allowed sender-domain suffixes; empty = unrestricted
    name: re.Pattern = None             # optional sender display-name pattern
    status_hint: str = None
    body_needed: bool = False
    reminder: bool = False


def R(rule_id, label, pattern, domains=(), name=None, **extra):
    return Rule(rule_id, label, re.compile(pattern, re.I | re.U), tuple(domains), re.compile(name, re.I | re.U) if name else None, **extra)


LI, GL, DE, WF = ('linkedin.com',), ('glints.com',), ('dealls.com', 'kantorku.id'), ('wellfound.com',)      # Dealls also mails from notification.kantorku.id
RULES = [
    # --- PROGRESS: templates; the platform ones only from the platform's own domain
    R('P_LINKEDIN_APP', 'PROGRESS', r'^your application to (?P<role>(?:(?! at ).)+?) at (?P<company>.+)$', LI, status_hint='Unknown', body_needed=True),
    R('P_GLINTS_REJECT', 'PROGRESS', r'^maaf, lamaranmu untuk (?P<role>.+?) di (?P<company>.+?) belum sesuai\b', GL, status_hint='Rejected'),
    R('P_DEALLS_UPDATE', 'PROGRESS', r'^update of your application for (?P<role>.+?) in (?P<company>.+)$', DE, status_hint='Unknown', body_needed=True),
    R('P_WELLFOUND_FOLLOWUP', 'PROGRESS', r'^follow-up from your successful application to (?P<company>.+)$', WF, status_hint='Unknown', body_needed=True),
    R('P_CAL_INTERVIEW', 'PROGRESS', r'^invitation(?: from an unknown sender)?: (?=.*(?:interview|wawancara).* @ ).+? @ (?P<when>.+)$', status_hint='Interview', body_needed=True),
    R('P_CAL_INVITE', 'PROGRESS', r'^invitation(?: from an unknown sender)?: .+? @ (?P<when>.+)$', status_hint='Unknown', body_needed=True),
    R('P_ASSESSMENT_INVITE', 'PROGRESS', r'^undangan assessment\b', status_hint='Assessment', body_needed=True),
    R('P_TEST_INVITE', 'PROGRESS', r'^undangan tes\b|\bonline entry test\b|^you.?re invited to take the online test', status_hint='Technical Test', body_needed=True),
    R('P_TEST_REMINDER', 'PROGRESS', r'^\d+ days? left to complete\b', status_hint='Unknown', body_needed=True, reminder=True),
    R('P_RESULT_GENERIC', 'PROGRESS', r'^(?:online test result|your application status|interview stage)\b', status_hint='Unknown', body_needed=True),
    # --- CONFIRMATION / INFO
    R('C_LINKEDIN_SENT', 'CONFIRMATION', r'^[^,]{1,80}, your application was sent to (?P<company>.+)$', LI),
    R('C_WELLFOUND_SUBMITTED', 'CONFIRMATION', r'^application to (?P<company>.+?) successfully submitted\b', WF),
    R('C_THANKS', 'CONFIRMATION', r'^thank you for (?:applying|your application)\b'),
    R('C_RECEIVED', 'CONFIRMATION', r'^application received\b|^terima kasih atas lamaran anda\b|^vacancies applied\b|^indeed application:'),
    R('I_LINKEDIN_VIEWED', 'INFO', r'^your application was viewed by (?P<company>.+)$', LI),
    R('I_DEALLS_VIEWED', 'INFO', r'^(?P<company>.+?) has recently viewed your application for (?P<role>.+)$', DE),
    R('I_WELLFOUND_ACCEPTED', 'INFO', r'^your application to (?P<company>.+?) was accepted!?$', WF),
    R('C_ROADMAP', 'CONFIRMATION', r'^thanks for putting (?P<company>.+?) on your roadmap'),
    R('I_WELCOME', 'INFO', r'^welcome to the .+ careers portal\b|^account activation \(aktivasi akun\)'),
    # --- IGNORE_NOISE
    R('N_LINKEDIN_INVITES', 'IGNORE_NOISE', r'^you have \d+ new invitations?$'),
    R('N_LINKEDIN_SOCIAL', 'IGNORE_NOISE', r'reacted to this post$|is popular in your network$|accepted your invitation|^view .+.s post\b'),
    R('N_LINKEDIN_ALERTS', 'IGNORE_NOISE', r'', LI, name=r'linkedin job alerts'),
    R('N_LINKEDIN_HIRING', 'IGNORE_NOISE', r'^.+ is hiring for\b|^you may be a fit for\b', LI),
    R('N_BOUNCE', 'IGNORE_NOISE', r'^delivery status notification\b', ('googlemail.com', 'google.com')),
    R('N_WEBINAR', 'IGNORE_NOISE', r'^kamu diundang:'),
    R('N_JOBSTREET', 'IGNORE_NOISE', r'^rekomendasi\b|^pengingat jobstreet\b|masih menerima lamaran|\[kamu kandidat kuat!?\]|\[kandidat yang sangat kuat\]'
                                    r'|\+ ?\d+ lowongan|peringatan pekerjaan'),
    R('N_JOBSTREET_SENDER', 'IGNORE_NOISE', r'', ('e.jobstreet.com',)),       # digest sender: any subject (PROGRESS templates still win: stage order)
    R('N_PROMO', 'IGNORE_NOISE', r'\b(?:promo|diskon|discount|flash sale|special offer|limited time)\b|\d+% off'),
]
STRONG = re.compile(r'\b(?:interview|wawancara|assessment|test|tes|psikotes|result|hasil|seleksi|pengumuman|offer|penawaran kerja|kontrak|contract'
                    r'|application status|your application)\b', re.I | re.U)
PREFIX = re.compile(r'(?:re|fwd?|fw|aw|tr|balas|bls)\s*:\s*', re.I)

MONTHS = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'mei': 5, 'jun': 6, 'jul': 7, 'aug': 8, 'agu': 8, 'ags': 8, 'sep': 9, 'oct': 10, 'okt': 10,
          'nov': 11, 'dec': 12, 'des': 12}
MONTH_WORDS = set(MONTHS) | {'sept', 'january', 'february', 'march', 'june', 'july', 'august', 'september', 'october', 'november', 'december',
                             'januari', 'februari', 'maret', 'juni', 'juli', 'agustus', 'oktober', 'desember'}
WEEKDAYS = {'mon': 0, 'monday': 0, 'senin': 0, 'tue': 1, 'tuesday': 1, 'selasa': 1, 'wed': 2, 'wednesday': 2, 'rabu': 2, 'thu': 3, 'thursday': 3,
            'kamis': 3, 'fri': 4, 'friday': 4, 'jumat': 4, 'sat': 5, 'saturday': 5, 'sabtu': 5, 'sun': 6, 'sunday': 6, 'minggu': 6}
DATE = re.compile(r'\b(?:(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})|([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4}))\b')
NUMERIC_DATE = re.compile(r'\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b')


def normalize(subject):
    text = unicodedata.normalize('NFKC', str(subject or ''))
    text = ''.join(c for c in text if c.isprintable() or c.isspace())          # drops zero-width / bidi / control characters
    previous = None
    while previous != text:
        previous = text
        text = ' '.join(text.split())
        i = 0
        while i < len(text) and (unicodedata.category(text[i])[0] in 'SZCM' or text[i] in '-–—•*|>'):     # leading emoji, bullets
            i += 1
        text = PREFIX.sub('', text[i:], count=1)
    return text


def clean(text):
    if text is None:
        return None
    text = ' '.join(''.join(c for c in text if c.isprintable()).split()).strip(' .!?,;:-–—"\'')
    return text[:MAX_FIELD].rstrip() or None


def parse_event_date(text):
    """ISO date only when exactly one unambiguous 'month-name day year' date is present; weekday (if any) must agree. Never guesses."""
    if NUMERIC_DATE.search(text):
        return None
    found = set()
    for day, m1, y1, m2, d2, y2 in DATE.findall(text):
        word, d, y = (m1, day, y1) if m1 else (m2, d2, y2)
        if word.lower() not in MONTH_WORDS:
            continue
        try:
            found.add(date(int(y), MONTHS[word.lower()[:3]], int(d)))
        except ValueError:
            return None
    if len(found) != 1:
        return None
    (only,) = found
    days = {WEEKDAYS[w.lower()] for w in re.findall(r'[A-Za-z]+', text) if w.lower() in WEEKDAYS}
    return only.isoformat() if days <= {only.weekday()} else None


def domain_allowed(rule, domain):
    return not rule.domains or any(domain == s or domain.endswith('.' + s) for s in rule.domains)


def classify(row):
    subject = normalize(row.get('subject'))
    domain, name = str(row.get('from_domain') or '').lower(), str(row.get('from_name') or '')
    auth = [str(row.get(k) or 'tidak ada') for k in ('spf', 'dkim', 'dmarc')]
    out = {'message_id': row['message_id'], 'internal_date_ms': row['internal_date_ms'], 'label': 'UNMATCHED', 'rule_id': 'NONE', 'status_hint': None,
           'company': None, 'role': None, 'event_date': None, 'reminder': False, 'body_needed': False,
           'auth_weak': any(a in ('none', 'tidak ada') for a in auth), 'spoof_suspect': False}
    if 'fail' in auth:
        return {**out, 'label': 'AUTH_FAIL', 'rule_id': 'AUTH_FAIL'}
    spoof = False
    for stage in STAGES:
        for rule in (r for r in RULES if r.label in stage):
            found = rule.subject.search(subject)
            if not found or (rule.name and not rule.name.search(name)):
                continue
            if not domain_allowed(rule, domain):
                spoof = spoof or rule.label == 'PROGRESS'              # a progress template from a foreign domain
                continue
            groups = found.groupdict()
            event = parse_event_date(groups['when']) if 'when' in groups else None
            return {**out, 'label': rule.label, 'rule_id': rule.id, 'status_hint': rule.status_hint, 'company': clean(groups.get('company')),
                    'role': clean(groups.get('role')), 'event_date': event, 'reminder': rule.reminder,
                    'body_needed': (event is None) if 'when' in groups else rule.body_needed}
        if spoof:
            return {**out, 'label': 'NEEDS_REVIEW', 'rule_id': 'SPOOF_SUSPECT', 'spoof_suspect': True}
    if STRONG.search(subject):
        return {**out, 'label': 'NEEDS_REVIEW', 'rule_id': 'KEYWORD'}
    return out


# ---------------------------------------------------------------- storage

def paths(deps):
    base = collector.paths(deps)[0]
    return base / 'triage.jsonl', base / 'triage.lock'


def load_triage(deps):
    try:
        lines = paths(deps)[0].read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        raise probe.MailError('triage_rusak') from None
    try:
        rows = [json.loads(line) for line in lines if line.strip()]
        if not all(isinstance(r, dict) and isinstance(r.get('message_id'), str) and r.get('label') in LABELS and isinstance(r.get('rule_id'), str) for r in rows):
            raise ValueError
    except ValueError:
        raise probe.MailError('triage_rusak') from None
    return rows


def log(line):
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as handle:
            handle.write(f'{collector.datetime.now(collector.JAKARTA):%Y-%m-%d %H:%M:%S} {line}\n')
    except OSError:
        pass


def counts(rows):
    return Counter(r['label'] for r in rows), Counter(r['rule_id'] for r in rows)


def print_counts(by_label, by_rule):
    for label in LABELS:
        if by_label[label]:
            print(f'label {label}: {by_label[label]}')
    for rule_id, n in sorted(by_rule.items()):
        print(f'aturan {rule_id}: {n}')


def triage(deps, retriage=False):
    collector.prepare(deps)                                  # ACL before triage.jsonl / lock exist
    try:
        with run_lock(paths(deps)[1]):
            done, queue = load_triage(deps), collector.load_queue(deps)
            old = {r['message_id']: r for r in done}
            seen, new = set() if retriage else set(old), []          # --retriage: every queue item is classified again
            for row in queue:
                if row['message_id'] not in seen:
                    seen.add(row['message_id']); new.append(classify(row))
            changed = sum(1 for r in new if r['message_id'] in old and old[r['message_id']]['label'] != r['label'])
            queued = {r['message_id'] for r in queue}
            rows = new + [r for r in done if r['message_id'] not in queued] if retriage else done + new     # keep rows whose queue row is gone
            if new or retriage:
                collector.atomic_write(paths(deps)[0], ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))
    except LockBusy:
        raise probe.MailError('sedang_berjalan') from None
    by_label, by_rule = counts(new)
    log(f'triage retriage={int(retriage)} baru={len(new)} berubah={changed} ' + ' '.join(f'{k}={v}' for k, v in sorted(by_label.items())))
    if retriage:
        print(f'retriage: diproses={len(new)} baru={sum(r["message_id"] not in old for r in new)} label_berubah={changed}')
    else:
        print(f'diproses={len(new)} sudah_ada={len(done)}')
    print_counts(by_label, by_rule)


def report(deps):
    rows, queue = load_triage(deps), {r['message_id']: r for r in collector.load_queue(deps)}
    by_label, by_rule = counts(rows)
    print(f'total triase: {len(rows)}')
    print_counts(by_label, by_rule)
    print(f'auth_weak: {sum(r["auth_weak"] for r in rows)} | spoof_suspect: {sum(r["spoof_suspect"] for r in rows)}')
    for label in ('NEEDS_REVIEW', 'UNMATCHED', 'AUTH_FAIL'):
        picked = [queue[r['message_id']] for r in rows if r['label'] == label and r['message_id'] in queue]
        print(f'== {label} ({len(picked)}) ==')
        for row in picked[:50]:
            collector.show_row(row)
        if len(picked) > 50:
            print(f'... +{len(picked) - 50} lagi')


def show(deps, label, limit):
    for r in [r for r in load_triage(deps) if label in (None, r['label'])][-limit:]:
        flags = ','.join(k for k in ('reminder', 'body_needed', 'auth_weak', 'spoof_suspect') if r[k]) or '-'
        print(' | '.join([collector.stamp(r['internal_date_ms'])[:16], r['label'], r['rule_id'], r['status_hint'] or '-', probe.printable(r['company'] or '-', 120),
                          probe.printable(r['role'] or '-', 120), r['event_date'] or '-', flags]))


def main(argv=None, deps=None):
    parser = argparse.ArgumentParser(description='CareerPilot email triage (tahap B, metadata saja, tanpa jaringan).')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--triage', action='store_true', help='beri label item queue yang belum diproses')
    group.add_argument('--report', action='store_true', help='hitungan per label/aturan + baris NEEDS_REVIEW, UNMATCHED, AUTH_FAIL')
    group.add_argument('--show', action='store_true', help='baris triase')
    parser.add_argument('--retriage', action='store_true', help='--triage: hitung ulang SEMUA item queue dengan aturan saat ini')
    parser.add_argument('--label', choices=LABELS, help='--show: saring label')
    parser.add_argument('--limit', type=probe.bounded(1, 2000), default=None, metavar='N', help='--show: N terakhir (default 20)')
    args = parser.parse_args(argv)
    if (args.label or args.limit) and not args.show:
        parser.error('--label dan --limit hanya untuk --show')
    if args.retriage and not args.triage:
        parser.error('--retriage hanya untuk --triage')
    deps = deps or probe.Deps()
    try:
        if args.triage:
            triage(deps, args.retriage)
        elif args.report:
            report(deps)
        else:
            show(deps, args.label, args.limit or 20)
        return 0
    except probe.MailError as error:
        print('Gagal:', EXPLAIN.get(error.label, error.label))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
