"""CareerPilot email intelligence, stage C1: local body reader WITHOUT a model, for triage rows labelled PROGRESS only.

The only road to Gmail is careerpilot_mail_probe.gmail_get_body (GET, fixed fields). Email text lives in memory only; what is stored
is a fixed-phrase verdict plus <=200 characters of evidence (a literal substring of the normalized text). Nothing here writes to Sheets.
"""
import argparse
import base64
import json
import re
import unicodedata
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path

import careerpilot_mail_collector as collector
import careerpilot_mail_probe as probe
import careerpilot_mail_triage as triage
from careerpilot_reminder import LockBusy, run_lock

EXTRACTOR_VERSION = 2                                      # 2: both text/plain and text/html are analysed and merged
MAX_PART, MAX_TOTAL, MAX_DEPTH, MAX_TEXT, MAX_EVIDENCE = 200 * 1024, 400_000, 4, 3000, 200
STATUSES = ('Rejected', 'Offer', 'Unknown')
LOG_FILE = Path(__file__).resolve().parent / '.careerpilot-mail-extract.log'
EXPLAIN = {**triage.EXPLAIN, 'awalan_id_tidak_valid': 'Awalan ID harus 6-16 karakter heksadesimal.', 'id_tidak_ditemukan': 'Tidak ada baris triase PROGRESS dengan awalan itu.',
           'id_ambigu': 'Awalan cocok lebih dari satu baris PROGRESS; pakai awalan lebih panjang.', 'ekstraksi_rusak': 'extractions.jsonl rusak/tak terbaca; tidak dibangun ulang otomatis. Periksa atau hapus manual.',
           'id_ditolak': 'ID pesan ditolak (bukan PROGRESS di triage).'}

# Everything from the first marker on is boilerplate (recommendations, footer); status sentences are read only BEFORE it.
BOILERPLATE = ('top jobs looking for your skills', 'jobs similar to', 'unsubscribe', 'you are receiving this', 'this email was intended for',
               'learn why we included this', 'help center', 'lowongan lain untuk kamu', 'berhenti berlangganan')
STRONG_REJECT = ('will not be moving forward', 'not be moving forward', 'decided to move forward with other candidates', 'regret to inform you',
                 'decided not to proceed', 'tidak dapat melanjutkan', 'tidak melanjutkan', 'belum sesuai', 'kandidat lain')
STRONG_OFFER = ('pleased to offer', 'offer letter', 'job offer', 'penawaran kerja')
INVITE = ('invite you', 'invited you', 'we would like to invite', 'kami mengundang', 'undangan', 'schedule an interview', 'schedule a call')
SUPPORT = ('unfortunately', 'sayangnya')                       # supporting only: never decides
CONDITIONAL = re.compile(r'\b(?:if|should|unless|in case|in the event|whether|never|jika|apabila|bila|seandainya|kalau|belum memutuskan)\b', re.I)
NOISE_COMPANY = {'pt', 'tbk', 'inc', 'ltd', 'llc'}
APPLIED = re.compile(r'\bapplied on (?:([a-z]{3,9})\.?\s+(\d{1,2})|(\d{1,2})\s+([a-z]{3,9})\.?)\b', re.I)
URL = re.compile(r'(?:https?://|www\.)\S+', re.I)


# ---------------------------------------------------------------- text from the payload (memory only)

INVISIBLE = frozenset([0x034F, 0x00AD, 0xFEFF, 0x2060] + list(range(0x200B, 0x2010)) + list(range(0xFE00, 0xFE10)))
INVISIBLE_NAMED = (0x034F, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0xFEFF, 0x00AD)
MIN_CUT_MEANINGFUL = 200    # a boilerplate marker may cut only after this many letters/digits of real text (header "Help Center" must not cut)
MARKERS = [(m, re.compile(re.escape(m), re.I)) for m in BOILERPLATE]


VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
ALWAYS_HIDDEN = frozenset(('head', 'title', 'script', 'style', 'noscript', 'template'))
MAX_NESTING = 200                                          # deeper than this: doubt, so hidden
ZERO = re.compile(r'\+?(?:0+\.?0*|\.0+)(?:px|pt|em|rem|ex|ch|%|vh|vw|cm|mm|in|pc)?')
RAW_TAG = re.compile(r'\s*<[a-z/!?]', re.I)


def is_zero(value):
    return bool(value) and ZERO.fullmatch(value) is not None


def style_hidden(style):
    """True if inline CSS hides the element: display:none, visibility:hidden, opacity:0, font-size:0, max-height:0, height:0 + overflow:hidden, width:0, mso-hide:all."""
    props = {}
    for declaration in re.sub(r'/\*.*?\*/', '', str(style).lower(), flags=re.S).split(';'):
        name, _, value = declaration.partition(':')
        props[''.join(name.split())] = ''.join(re.sub(r'!\s*important', '', value).split())
    return (props.get('display') == 'none' or props.get('visibility') in ('hidden', 'collapse') or is_zero(props.get('opacity'))
            or is_zero(props.get('font-size')) or is_zero(props.get('max-height')) or is_zero(props.get('width'))
            or (is_zero(props.get('height')) and 'hidden' in (props.get('overflow'), props.get('overflow-y'))) or props.get('mso-hide') == 'all')


def tag_hidden(tag, attrs):
    names = {k.lower(): (v or '') for k, v in attrs}
    return (tag in ALWAYS_HIDDEN or 'hidden' in names or names.get('aria-hidden', '').strip().lower() == 'true'
            or style_hidden(' ; '.join(v or '' for k, v in attrs if k.lower() == 'style')))


def tag_malformed(raw, attrs):
    """A tag that does not end in ">" (the parser gave up mid-tag) or has a junk attribute name (e.g. stray quotes) means a browser may read this tag differently (e.g. swallow the rest): doubt, so hidden."""
    return not raw.rstrip().endswith('>') or any(not re.fullmatch(r'[a-z0-9_:.@-]+', k, re.I) for k, _ in attrs)


class _Html(HTMLParser):
    """HTML -> text without hidden text. Doubt means hidden: an unclosed hidden element stays open to the end, unmatched end tags
    pop nothing, nesting beyond MAX_NESTING counts as hidden, and a chunk that looks like raw markup (an unfinished tag) hides everything after it."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.stack, self.hidden_open, self.hidden_elements, self.hidden_chars = [], [], 0, 0, 0

    def handle_starttag(self, tag, attrs):
        self.parts.append(' ')                                 # a space at every element boundary: "Applied on" + "Nov 7" must not fuse
        if tag in VOID:
            return
        hidden = self.hidden_open > 0 or len(self.stack) >= MAX_NESTING or tag_hidden(tag, attrs) or tag_malformed(self.get_starttag_text() or '', attrs)
        self.stack.append((tag, hidden))
        self.hidden_open += hidden
        self.hidden_elements += hidden

    def handle_endtag(self, tag):
        self.parts.append(' ')
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self.hidden_open -= sum(h for _, h in self.stack[i:])
                del self.stack[i:]
                return

    def handle_data(self, data):
        if RAW_TAG.match(data) and self.hidden_open == 0:         # the parser gave up on a tag: a browser may read the rest as its attribute; hide to the end
            self.stack.append(('<raw>', True)); self.hidden_open += 1; self.hidden_elements += 1
        if self.hidden_open > 0 or RAW_TAG.match(data):
            self.hidden_chars += len(data)
        else:
            self.parts.append(data)


def html_text(markup):
    """(visible text, hidden elements dropped, hidden characters dropped)"""
    parser = _Html()
    parser.feed(markup); parser.close()
    return ''.join(parser.parts), parser.hidden_elements, parser.hidden_chars


def collect_parts(part, depth, found, stats, nodes=None):
    """Text parts only; attachments (filename), oversize parts and anything deeper than MAX_DEPTH are skipped. No attachment is ever requested."""
    if not isinstance(part, dict):
        return
    mime, body = str(part.get('mimeType') or '').lower(), part.get('body') if isinstance(part.get('body'), dict) else {}
    data, size = body.get('data'), body.get('size')
    node = {'depth': depth, 'mime': mime, 'size': size if isinstance(size, int) else (len(data) * 3 // 4 if isinstance(data, str) else 0),
            'filename': bool(part.get('filename')), 'data': isinstance(data, str) and bool(data), 'status': 'bukan_teks'}
    if nodes is not None:
        nodes.append(node)
    if depth > MAX_DEPTH:
        node['status'] = 'terlalu_dalam'
        return
    if part.get('filename'):
        node['status'] = 'lampiran'
        return
    if mime in ('text/plain', 'text/html') and node['data']:
        if (isinstance(size, int) and size > MAX_PART) or len(data) > MAX_PART * 4 // 3 + 4 or stats['total'] + len(data) > MAX_TOTAL:
            stats['truncated'] = True
            node['status'] = 'terlalu_besar'
        else:
            try:
                text = base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode('utf-8', errors='replace')
            except ValueError:
                text = ''
            stats['total'] += len(data)
            found.setdefault(mime, []).append((text, node))
            node['status'] = 'terbaca'
    for sub in part.get('parts') or []:
        collect_parts(sub, depth + 1, found, stats, nodes)


def strip_invisible(text):
    """Invisible characters (U+034F, U+200B..U+200F, U+2060, U+FEFF, U+00AD, variation selectors) and control/format characters."""
    return ''.join(c for c in text if ord(c) not in INVISIBLE and (c.isspace() or unicodedata.category(c)[0] != 'C'))


def sanitize_stages(text):
    """decode -> drop invisible -> NFKC -> URL -> collapse every kind of space to one; returns (text, lengths after each stage)."""
    a = strip_invisible(text)
    b = unicodedata.normalize('NFKC', a)
    c = ' '.join(URL.sub('<url>', b).split())
    return c, (len(a), len(b), len(c))


def sanitize(text):
    return sanitize_stages(text)[0]


def meaningful(text):
    return sum(c.isalnum() for c in text)


def find_cut(text):
    """({marker: first offset or None}, (marker, offset) of the earliest USABLE cut or None). A marker is usable at the first
    occurrence that has at least MIN_CUT_MEANINGFUL letters/digits before it; earlier occurrences (headers) are ignored."""
    cumulative, total = [], 0
    for c in text:
        total += c.isalnum(); cumulative.append(total)
    first, usable = {}, []
    for name, pattern in MARKERS:
        offsets = [m.start() for m in pattern.finditer(text)]
        first[name] = offsets[0] if offsets else None
        at = next((o for o in offsets if (cumulative[o - 1] if o else 0) >= MIN_CUT_MEANINGFUL), None)
        if at is not None:
            usable.append((at, name))
    best = min(usable) if usable else None
    return first, ((best[1], best[0]) if best else None)


def pipeline(meta):
    """Clean text for EVERY available source (text/plain and text/html); the text itself stays in memory."""
    found, stats, nodes = {}, {'total': 0, 'truncated': False}, []
    collect_parts((meta or {}).get('payload'), 0, found, stats, nodes)
    sources, flags = {}, set()
    for kind, mime in (('plain', 'text/plain'), ('html', 'text/html')):
        if not found.get(mime):
            continue
        hidden = (0, 0)
        if kind == 'plain':
            raw = '\n'.join(t for t, _ in found[mime])
        else:
            pieces = [html_text(t) for t, _ in found[mime]]
            raw, hidden = '\n'.join(p[0] for p in pieces), (sum(p[1] for p in pieces), sum(p[2] for p in pieces))
        text, stages = sanitize_stages(raw)
        first, cut = find_cut(text)
        final = text[:cut[1]] if cut else text
        sources[kind] = {'raw': raw, 'stages': stages, 'cleaned': text, 'first': first, 'cut': cut, 'text': final[:MAX_TEXT].strip(),
                         'capped': len(final.strip()) > MAX_TEXT, 'hidden': hidden}
        if sources[kind]['capped']:
            flags.add('truncated')
    if stats['truncated']:
        flags.add('truncated')
    if not any(src['text'] for src in sources.values()):
        flags.add('body_unavailable')
    return {'sources': sources, 'flags': flags, 'nodes': nodes, 'stats': stats, 'parts_found': sum(len(v) for v in found.values())}


# ---------------------------------------------------------------- fixed-sentence extraction

def norm_company(name):
    words = re.sub(r'[^\w]+', ' ', unicodedata.normalize('NFKC', str(name or '')).lower()).split()
    return ' '.join(w for w in words if w not in NOISE_COMPANY)


def make_evidence(sentence, phrase):
    at = sentence.lower().find(phrase)
    start = max(0, at - 60) if len(sentence) > MAX_EVIDENCE else 0
    return sentence[start:start + MAX_EVIDENCE].strip()


def applied_on(text, internal_ms):
    seen = set()
    when = datetime.fromtimestamp(internal_ms / 1000, collector.JAKARTA).date()
    for m1, d1, d2, m2 in APPLIED.findall(text):
        word, day = (m1, d1) if m1 else (m2, d2)
        if word.lower() not in triage.MONTH_WORDS:
            continue
        try:
            found = date(when.year, triage.MONTHS[word.lower()[:3]], int(day))
            seen.add(found if found <= when else date(found.year - 1, found.month, found.day))
        except ValueError:
            return None
    return next(iter(seen)).isoformat() if len(seen) == 1 else None


def analyze(text, company, internal_ms):
    """Conservative verdict: strong phrases in the main text only; any doubt gives Unknown."""
    sentences = re.split(r'(?<=[.!?])\s+', text)
    lowered = [s.lower() for s in sentences]
    def hits(phrases): return [(s, p) for s, low in zip(sentences, lowered) for p in phrases if p in low]
    rejects, offers = hits(STRONG_REJECT), hits(STRONG_OFFER)
    flags = set()
    needle = norm_company(company)
    if not needle or f' {needle} ' not in f' {norm_company(text)} ':
        flags.add('mismatch')                                  # company of the triage row must appear in the text (anti-spoof)
    conflict = bool(rejects and (offers or hits(INVITE))) or any(CONDITIONAL.search(s) for s, _ in rejects + offers)
    if conflict:
        flags.add('conflict')
    status, evidence, extractor, reason = 'Unknown', None, 'EX_UNKNOWN', 'EMPTY_BODY' if not text else 'COMPANY_MISMATCH' if 'mismatch' in flags else 'CONFLICT' if conflict else 'NO_STRONG_PHRASE'
    if not flags & {'mismatch', 'conflict'}:
        if rejects:
            status, extractor, reason, (sentence, phrase) = 'Rejected', 'EX_REJECT_PHRASE', 'STRONG_REJECT', rejects[0]
        elif offers:
            status, extractor, reason, (sentence, phrase) = 'Offer', 'EX_OFFER_PHRASE', 'STRONG_OFFER', offers[0]
        if status != 'Unknown':
            evidence = make_evidence(sentence, phrase)
            if not evidence or evidence not in text:           # evidence must be a literal substring of the normalized text
                status, evidence, extractor, reason = 'Unknown', None, 'EX_UNKNOWN', 'EVIDENCE_UNVERIFIED'
    return {'extractor_id': extractor, 'status_hint': status, 'applied_on': applied_on(text, internal_ms), 'evidence': evidence,
            'evidence_source': 'body', 'flags': flags, '_reason': reason}


def decide(results):
    """Merge per-source verdicts ({'plain': ..., 'html': ...}; only sources that have text).

    One strong source wins over an Unknown one; both strong and equal: accepted (evidence from plain); strong but different, or any source
    flagged conflict: Unknown + conflict. applied_on from whichever source has it; two different dates: null + applied_conflict."""
    if not results:
        return {'extractor_id': 'EX_UNKNOWN', 'status_hint': 'Unknown', 'applied_on': None, 'evidence': None, 'evidence_source': 'body', 'flags': set(),
                'source': None, '_reason': 'EMPTY_BODY'}
    strong = {k: r for k, r in results.items() if r['status_hint'] != 'Unknown'}
    flags = set().union(*(r['flags'] for r in results.values()))
    dates = {r['applied_on'] for r in results.values() if r['applied_on']}
    applied = next(iter(dates)) if len(dates) == 1 else None
    if len(dates) > 1:
        flags.add('applied_conflict')
    flagged = any('conflict' in r['flags'] for r in results.values())
    if flagged or len({r['status_hint'] for r in strong.values()}) > 1:
        return {'extractor_id': 'EX_UNKNOWN', 'status_hint': 'Unknown', 'applied_on': applied, 'evidence': None, 'evidence_source': 'body',
                'flags': flags | {'conflict'}, 'source': None, '_reason': 'CONFLICT' if flagged else 'SOURCE_CONFLICT'}
    if strong:
        first = 'plain' if 'plain' in strong else 'html'
        return {**strong[first], 'applied_on': applied, 'flags': set(strong[first]['flags']) | (flags & {'applied_conflict'}), 'source': first,
                '_reason': 'BOTH_AGREE' if len(strong) == 2 else 'DECIDED_BY_' + first.upper()}
    reasons = {r['_reason'] for r in results.values()}
    reason = 'EVIDENCE_UNVERIFIED' if 'EVIDENCE_UNVERIFIED' in reasons else 'COMPANY_MISMATCH' if reasons == {'COMPANY_MISMATCH'} else 'NO_STRONG_PHRASE'
    return {'extractor_id': 'EX_UNKNOWN', 'status_hint': 'Unknown', 'applied_on': applied, 'evidence': None, 'evidence_source': 'body', 'flags': flags,
            'source': None, '_reason': reason}


def analyze_meta(meta, company, internal_ms):
    built = pipeline(meta)
    results = {k: analyze(src['text'], company, internal_ms) for k, src in built['sources'].items() if src['text']}
    merged = decide(results)
    merged['flags'] = set(merged['flags']) | built['flags']
    return merged, built


def glints_subject(subject_row):
    subject = triage.normalize((subject_row or {}).get('subject'))
    rule = next(r for r in triage.RULES if r.id == 'P_GLINTS_REJECT')
    found = rule.subject.search(subject)
    return subject[:MAX_EVIDENCE] if found else None


# ---------------------------------------------------------------- storage

def paths(deps):
    base = collector.paths(deps)[0]
    return base / 'extractions.jsonl', base / 'extract.lock'


def load_extractions(deps):
    try:
        lines = paths(deps)[0].read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        raise probe.MailError('ekstraksi_rusak') from None
    try:
        rows = [json.loads(line) for line in lines if line.strip()]
        if not all(isinstance(r, dict) and isinstance(r.get('message_id'), str) and type(r.get('extractor_version')) is int
                   and r.get('status_hint') in STATUSES and isinstance(r.get('flags'), list) and isinstance(r.get('extractor_id'), str) for r in rows):
            raise ValueError
    except ValueError:
        raise probe.MailError('ekstraksi_rusak') from None
    return rows


def log(line):
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as handle:
            handle.write(f'{datetime.now(collector.JAKARTA):%Y-%m-%d %H:%M:%S} {line}\n')
    except OSError:
        pass


def extract(deps):
    started = deps.clock()
    collector.prepare(deps)                                    # ACL before extractions.jsonl / lock exist
    failed = 0
    try:
        with run_lock(paths(deps)[1]):
            done, rows = load_extractions(deps), triage.load_triage(deps)
            have = {r['message_id'] for r in done if r['extractor_version'] == EXTRACTOR_VERSION}
            pending = [r for r in rows if r['label'] == 'PROGRESS' and r['message_id'] not in have]
            queue = {r['message_id']: r for r in collector.load_queue(deps)} if any(r['rule_id'] == 'P_GLINTS_REJECT' for r in pending) else {}
            new, token = [], (probe.usable_token(deps) if pending else None)
            for row in pending:
                glints = row['rule_id'] == 'P_GLINTS_REJECT'
                fetched, result, abort = False, None, None
                try:
                    meta = probe.gmail_get_body(deps, token, row['message_id'], rows)
                    when = meta.get('internalDate')
                    result, _ = analyze_meta(meta, row.get('company'), int(when) if str(when).isdigit() else row['internal_date_ms'])
                    fetched = True
                except probe.MailError as error:
                    abort = None if error.label.startswith('http_') else error.label      # network-level trouble: stop after this row, retry next run
                except (ValueError, TypeError, KeyError, OverflowError):
                    result = None
                if glints:
                    subject = glints_subject(queue.get(row['message_id']))
                    if subject and not (result and result['status_hint'] == 'Rejected'):
                        result = {'extractor_id': 'EX_GLINTS_SUBJECT', 'status_hint': 'Rejected', 'applied_on': None, 'evidence': subject,
                                  'evidence_source': 'subject', 'flags': set() if fetched else {'body_unavailable'}, 'source': None}
                if result is None:
                    failed += 1                                 # no row: retried next run
                    if abort:
                        log(f'gagal kode={abort}'); break
                    continue
                result.pop('_reason', None)
                result['flags'] = sorted(result['flags'])
                new.append({'message_id': row['message_id'], 'extractor_version': EXTRACTOR_VERSION, **result, 'company': row.get('company'),
                            'role': row.get('role'), 'created_at': datetime.fromtimestamp(deps.now(), collector.JAKARTA).isoformat(timespec='seconds')})
                if abort:
                    log(f'gagal kode={abort}'); break
            if new:
                ids = {r['message_id'] for r in new}
                collector.atomic_write(paths(deps)[0], ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in [r for r in done if r['message_id'] not in ids] + new))
    except LockBusy:
        raise probe.MailError('sedang_berjalan') from None
    kinds = {s: sum(r['status_hint'] == s for r in new) for s in STATUSES}
    log(f'extract diproses={len(new)} ' + ' '.join(f'{k}={v}' for k, v in kinds.items()) + f' gagal={failed}')
    print(f'diproses={len(new)} ' + ' '.join(f'{k}={v}' for k, v in kinds.items()) + f' gagal={failed}')
    print(f'{deps.clock() - started:.1f} detik')
    return 1 if failed else 0


# ---------------------------------------------------------------- --diagnose (numbers and constant names only, never email text)

CLASS_ORDER = ('ascii_huruf_angka', 'spasi', 'kontrol', 'Cf', 'Mn', 'ascii_lain', 'non_ascii_lain')


def char_classes(text):
    counts = dict.fromkeys(CLASS_ORDER, 0)
    for c in text:
        category = unicodedata.category(c)
        counts['ascii_huruf_angka' if c.isascii() and c.isalnum() else 'spasi' if c.isspace() else 'kontrol' if category == 'Cc' else 'Cf' if category == 'Cf'
               else 'Mn' if category == 'Mn' else 'ascii_lain' if c.isascii() else 'non_ascii_lain'] += 1
    return counts


def at(text, pattern):
    found = re.search(pattern, text, re.I)
    return f'ya@{found.start()}' if found else 'tidak'


def diagnose_source(name, src, row, internal):
    pre, final = src['cleaned'], src['text']
    result = analyze(final, row.get('company'), internal)
    reason, strong = result['_reason'], STRONG_REJECT + STRONG_OFFER
    if reason == 'NO_STRONG_PHRASE' and any(re.search(re.escape(p), pre, re.I) for p in strong) and not any(re.search(re.escape(p), final, re.I) for p in strong):
        reason = 'BOILERPLATE_CUT_BEFORE_PHRASE' if src['cut'] else 'PHRASE_BEYOND_3000_CAP'
    print(f"== sumber {name}: panjang_mentah={len(src['raw'])} ==")
    classes = char_classes(src['raw'])
    print('kelas karakter (mentah): ' + ' '.join(f'{k}={classes[k]}' for k in CLASS_ORDER))
    print('tak terlihat (mentah): ' + ' '.join(f'U+{c:04X}={src["raw"].count(chr(c))}' for c in INVISIBLE_NAMED))
    if name == 'html':
        print(f"html tersembunyi dibuang: elemen={src['hidden'][0]} karakter={src['hidden'][1]}")
    a, b, c = src['stages']
    print(f"tahap: mentah={len(src['raw'])} tanpa_tak_terlihat={a} nfkc={b} rapat={c} potong={len(pre if not src['cut'] else pre[:src['cut'][1]])} "
          f"batas{MAX_TEXT}={len(final)} (memotong={'ya' if src['capped'] else 'tidak'})")
    for marker, offset in src['first'].items():
        print(f"penanda {marker!r}: pertama={'tidak ada' if offset is None else offset}")
    print('penanda dipakai memotong: ' + (f'{src["cut"][0]!r} offset={src["cut"][1]}' if src['cut'] else 'tidak ada') + f' (syarat >= {MIN_CUT_MEANINGFUL} huruf/angka sebelumnya, dihitung setelah URL diganti)')
    print('frasa: sebelum potong | sesudah potong+batas')
    for phrase in strong + INVITE:
        print(f'{phrase!r}: {at(pre, re.escape(phrase))} | {at(final, re.escape(phrase))}')
    print(f"'applied on': {at(pre, APPLIED.pattern)} | {at(final, APPLIED.pattern)}")
    needle = norm_company(row.get('company'))
    company = [f'ya@{m.start()}' if (m := re.search(rf'(?<!\w){re.escape(needle)}(?!\w)', norm_company(t))) and needle else 'tidak' for t in (pre, final)]
    print(f'perusahaan (triase, ternormalisasi): {company[0]} | {company[1]}')
    print(f"keputusan sumber {name}: status_hint={result['status_hint']} flags={','.join(sorted(result['flags'])) or '-'} alasan={reason}")
    return result, reason


def diagnose(deps, prefix):
    if not re.fullmatch(r'[0-9a-fA-F]{6,16}', prefix or ''):
        raise probe.MailError('awalan_id_tidak_valid')
    started = deps.clock()
    rows = triage.load_triage(deps)
    hits = [r for r in rows if r['label'] == 'PROGRESS' and r['message_id'].lower().startswith(prefix.lower())]
    if len(hits) != 1:
        raise probe.MailError('id_tidak_ditemukan' if not hits else 'id_ambigu')
    row = hits[0]
    meta = probe.gmail_get_body(deps, probe.usable_token(deps), row['message_id'], rows)
    built = pipeline(meta)
    when = (meta or {}).get('internalDate')
    internal = int(when) if str(when).isdigit() else row['internal_date_ms']
    print('== pohon MIME ==')
    for n in built['nodes']:
        mime = n['mime'] if re.fullmatch(r'[a-z0-9.+/-]{1,60}', n['mime']) else '?'
        print(f"d{n['depth']} {mime} ukuran={n['size']} filename={'ya' if n['filename'] else 'tidak'} data={'ya' if n['data'] else 'tidak'} -> {n['status']}")
    results, reasons = {}, {}
    for name in ('plain', 'html'):
        if name in built['sources']:
            results[name], reasons[name] = diagnose_source(name, built['sources'][name], row, internal)
        else:
            print(f'== sumber {name}: tidak ada ==')
    combined = decide({k: r for k, r in results.items() if built['sources'][k]['text']})
    reason = combined['_reason']
    if not built['parts_found']:
        reason = 'NO_TEXT_PARTS'
    elif reason == 'NO_STRONG_PHRASE':
        reason = next((r for r in reasons.values() if r in ('BOILERPLATE_CUT_BEFORE_PHRASE', 'PHRASE_BEYOND_3000_CAP')), reason)
    flags = sorted(combined['flags'] | built['flags'])
    print(f"== keputusan gabungan: status_hint={combined['status_hint']} sumber={combined['source'] or '-'} flags={','.join(flags) or '-'} alasan={reason} ==")
    log('diagnose dipanggil=1')
    print(f'{deps.clock() - started:.1f} detik')


def show(deps, limit):
    print('id | extractor | status | company | role | applied_on | flags | evidence')
    for r in load_extractions(deps)[-limit:]:
        print(' | '.join([r['message_id'][:8], r['extractor_id'], r['status_hint'], probe.printable(r.get('company') or '-', 60), probe.printable(r.get('role') or '-', 60),
                          r.get('applied_on') or '-', ','.join(r['flags']) or '-', probe.printable(r.get('evidence') or '-', MAX_EVIDENCE)]))


def main(argv=None, deps=None):
    parser = argparse.ArgumentParser(description='CareerPilot email extractor (tahap C1, isi email hanya untuk PROGRESS, tanpa model).')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--extract', action='store_true', help='baca isi email berlabel PROGRESS yang belum diekstrak')
    group.add_argument('--diagnose', metavar='ID', help='diagnosis pengolahan teks satu email PROGRESS (awalan ID 6-16 hex); hanya angka, tanpa kutipan isi')
    group.add_argument('--show-extractions', action='store_true', help='tampilkan hasil ekstraksi (terminal saja)')
    parser.add_argument('--limit', type=probe.bounded(1, 2000), default=None, metavar='N', help='--show-extractions: N terakhir (default 20)')
    args = parser.parse_args(argv)
    if args.limit is not None and not args.show_extractions:
        parser.error('--limit hanya untuk --show-extractions')
    deps = deps or probe.Deps()
    try:
        if args.extract:
            return extract(deps)
        if args.diagnose is not None:
            diagnose(deps, args.diagnose)
            return 0
        show(deps, args.limit or 20)
        return 0
    except probe.MailError as error:
        print('Gagal:', EXPLAIN.get(error.label, error.label))
        log(f'ditolak kode={error.label}')
        return 1
    finally:
        getattr(deps.http, 'close', lambda: None)()


if __name__ == '__main__':
    raise SystemExit(main())
