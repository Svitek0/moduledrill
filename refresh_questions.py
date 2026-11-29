#!/usr/bin/env python3
"""Pull the SAT Suite Educator Question Bank into a single questions.js blob."""
import json, os, random, re, sys, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

LIST_URL = 'https://qbank-api.collegeboard.org/msreportingquestionbank-prod/questionbank/digital/get-questions'
ITEM_URL = 'https://qbank-api.collegeboard.org/msreportingquestionbank-prod/questionbank/digital/get-question'
# Powers the bank UI's "Exclude Active Questions" checkbox: two lists of
# external_ids that College Board flags as in active use on test forms.
LOOKUP_URL = 'https://qbank-api.collegeboard.org/msreportingquestionbank-prod/questionbank/lookup'

SECTIONS = {
    'rw':   {'test': 1, 'domain': 'INI,CAS,EOI,SEC', 'live': 'readingLiveItems'},
    'math': {'test': 2, 'domain': 'H,P,Q,S',         'live': 'mathLiveItems'},
}


def post(url, payload, tries=5):
    """Retry with exponential backoff and jitter.

    This used to retry immediately. Under throttling every worker then retried
    at once, which is the worst thing to do to a server that is already asking
    you to slow down: a refresh lost 1620 of 2030 questions that way. The
    jitter matters as much as the delay — it stops the pool retrying in lockstep.
    """
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode(),
                headers={'Content-Type': 'application/json'})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except Exception:
            if attempt == tries - 1:
                return None
            time.sleep((2 ** attempt) * 0.5 + random.random())
    return None


# --- HTML cleanup -----------------------------------------------------------
# <mfenced> is left alone: the app rewrites it with a real DOM parser when it
# loads a bundle (fixMathML in index.html), which handles nesting and
# separators that a regex can't.
ALTTEXT = re.compile(r'\s+alttext="[^"]*"')


def clean(html):
    if not html:
        return ''
    return ALTTEXT.sub('', html)


# --- fetch ------------------------------------------------------------------
def fetch_one(meta):
    d = post(ITEM_URL, {'external_id': meta['external_id']})
    if not d:
        return None
    opts = d.get('answerOptions') or []
    ans = d.get('correct_answer') or []
    qtype = d.get('type') or 'mcq'
    if qtype == 'mcq' and (not opts or not ans):
        return None
    return {
        'id': meta['questionId'],
        # the live app keys cache, resume and mistakes by external_id; without
        # it a bundle falls back to questionId and none of those line up
        'ext': meta['external_id'],
        'dom': meta['primary_class_cd'],
        'domName': meta['primary_class_cd_desc'],
        'skill': meta['skill_desc'],
        'diff': meta['difficulty'],
        'type': qtype,
        'sti': clean(d.get('stimulus')),
        'stem': clean(d.get('stem')),
        'opts': [clean(o.get('content')) for o in opts],
        'ans': ans,
        'rat': clean(d.get('rationale')),
        'live': 1 if meta['_live'] else 0,
    }


def live_sets():
    """external_ids College Board flags as in active use, per section."""
    look = json.load(urllib.request.urlopen(LOOKUP_URL, timeout=30))
    return {name: set(look[p['live']]) for name, p in SECTIONS.items()}


def get_meta(name, params, live):
    rows = post(LIST_URL, {'asmtEventId': 99, 'test': params['test'],
                           'domain': params['domain']})
    if rows is None:
        sys.exit('could not fetch the %s question list' % name)
    meta = [m for m in rows if m.get('external_id')]
    for m in meta:
        m['_live'] = m['external_id'] in live[name]
    return meta


def write_gridins(out, path='gridins.js'):
    """Math question ids that are grid-ins (student-produced response).

    The metadata endpoint doesn't expose question type, but module building needs
    to know it *before* fetching bodies in order to place exactly 6 grid-ins per
    math module. These are bare identifiers, not question content. R&W is 100%
    multiple choice, so only math needs a list.
    """
    ids = sorted(q['id'] for q in out['math'] if q['type'] == 'spr')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('window.GRIDINS=')
        json.dump(ids, f, separators=(',', ':'))
        f.write(';\n')
    print('wrote %s (%d grid-in ids, %.1f KB)' % (path, len(ids),
                                                  len(json.dumps(ids)) / 1024))


def write(dest, out):
    with open(dest, 'w', encoding='utf-8') as f:
        f.write('window.QBANK=')
        json.dump(out, f, separators=(',', ':'), ensure_ascii=False)
        f.write(';\n')
    import os
    print('wrote %s (%.1f MB)' % (dest, os.path.getsize(dest) / 1e6))


def annotate(dest, live):
    """Refresh only the `live` flags on an existing questions.js — no bodies."""
    src = open(dest, encoding='utf-8').read()
    out = json.loads(src[src.index('=') + 1:src.rstrip().rstrip(';').rindex('}') + 1])
    for name, params in SECTIONS.items():
        flag = {m['questionId']: m['_live'] for m in get_meta(name, params, live)}
        n = 0
        for q in out[name]:
            q['live'] = 1 if flag.get(q['id']) else 0
            n += q['live']
        print('%s: %d active, %d safe' % (name, n, len(out[name]) - n))
    write(dest, out)


def main():
    if len(sys.argv) < 2:
        sys.exit('usage: refresh_questions.py questions.js [--annotate]')
    dest = sys.argv[1]
    live = live_sets()
    print('active items: ' + ', '.join('%s %d' % (k, len(v)) for k, v in live.items()))

    if '--annotate' in sys.argv:
        return annotate(dest, live)

    out = {}
    for name, params in SECTIONS.items():
        meta = get_meta(name, params, live)
        print('%s: fetching %d questions...' % (name, len(meta)), flush=True)
        # gentle on their servers, as the README asks; the wall time is
        # dominated by latency anyway, so this costs about a minute
        with ThreadPoolExecutor(max_workers=6) as pool:
            got = list(pool.map(fetch_one, meta))
        qs = [q for q in got if q]
        dropped = len(got) - len(qs)
        print('  -> %d ok, %d dropped, %d active' % (
            len(qs), dropped, sum(q['live'] for q in qs)), flush=True)
        # A throttled run that still wrote its output would produce a bundle and
        # a gridins.js built from whatever happened to arrive — quietly wrong,
        # which is worse than no file at all.
        if dropped > len(got) * 0.02:
            sys.exit('\nAborting: %d of %d %s questions failed to download (%.0f%%).\n'
                     'Nothing was written. This is usually rate limiting — wait a '
                     'few minutes and run it again.' % (dropped, len(got), name,
                                                        100.0 * dropped / len(got)))
        out[name] = qs
    write(dest, out)
    # keep the shipped grid-in id list in step with the bank it came from
    write_gridins(out, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'gridins.js'))


if __name__ == '__main__':
    main()
