#!/usr/bin/env python3
"""Rebuild a published session in a scratch folder and compare it with what was
published. Writes nothing to this checkout, commits nothing, publishes nothing.

    python3 scripts/compare-themes.py 0a87081      # the commit that published the session
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {'adr': .02, 'dv': None, 'ext': .02, 'ema10': .02, 'ema21': .02, 'sma200': .02, 'dist52h': .02}


def show(ref, path):
    return subprocess.run(['git', '-C', str(ROOT), 'show', f'{ref}:{path}'], capture_output=True, check=True).stdout


def close(a, b, tolerance):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= (tolerance if tolerance is not None else max(abs(b) * .002, 1))


def main():
    ref = sys.argv[1] if len(sys.argv) > 1 else '0a87081'
    want = json.loads(show(ref, 'data/daily-scan.json'))
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        for name in ('scripts', 'data'):
            shutil.copytree(ROOT / name, work / name)
        # Start from the day before, as the real run would.
        for path in ('data/daily-scan.json', 'data/theme-ranks.json', 'data/theme-roster.json'):
            (work / path).write_bytes(show(f'{ref}~1' if 'roster' not in path else ref, path))
        run = subprocess.run([sys.executable, 'scripts/refresh-themes.py', '--as-of', want['asOf']],
                             cwd=work, capture_output=True, text=True)
        if run.returncode:
            sys.exit(f'The rebuild failed: {run.stderr[-800:]}')
        got = json.loads((work / 'data/daily-scan.json').read_text())
        got_rank = next(s for s in json.loads((work / 'data/theme-ranks.json').read_text())['sessions'] if s['asOf'] == want['asOf'])
    want_rank = next(s for s in json.loads(show(ref, 'data/theme-ranks.json'))['sessions'] if s['asOf'] == want['asOf'])

    report = {'asOf': [want['asOf'], got['asOf']], 'themes': [len(want['themes']), len(got['themes'])]}
    # The published page left out names under these floors; the new data keeps them.
    mag7 = {'AAPL', 'MSFT', 'AMZN', 'GOOGL', 'META', 'NVDA', 'TSLA'}
    opening = got['browse']

    def passes(symbol, adr, dv, price):
        row = got['companies'][symbol]
        return row['adr'] >= adr and row['dv'] >= dv and row['last'] >= price

    report['openingFilters'] = {t['name']: [sum(t['id'] == 'mag-7' or passes(s, opening['minAdr'], opening['minDv'], opening['minPrice']) for s in t['tickers']), len(t['tickers'])] for t in got['themes']}
    kept = {s for s in got['companies'] if s in mag7 or passes(s, 1.5, 5e6, 1)}
    report['keptButNotPublishedBefore'] = sorted(set(got['companies']) - kept)
    got['companies'] = {s: c for s, c in got['companies'].items() if s in kept}
    got['themes'] = [{**t, 'tickers': [s for s in t['tickers'] if s in kept]} for t in got['themes']]
    ours = {t['id']: t['tickers'] for t in got['themes']}
    report['themesWithDifferentTickers'] = {
        t['id']: {'missing': sorted(set(t['tickers']) - set(ours.get(t['id'], []))), 'extra': sorted(set(ours.get(t['id'], [])) - set(t['tickers']))}
        for t in want['themes'] if t['tickers'] != ours.get(t['id'])}
    a, b = want['companies'], got['companies']
    both = sorted(set(a) & set(b))
    report['companies'] = {'published': len(a), 'rebuilt': len(b), 'missing': sorted(set(a) - set(b)), 'extra': sorted(set(b) - set(a))}
    report['unassigned'] = {'published': len(want['unassigned']), 'rebuilt': len(got['unassigned'])}
    report['differentNames'] = [s for s in both if a[s]['name'] != b[s]['name']]
    report['differentBlurbs'] = [s for s in both if a[s]['does'] != b[s]['does']]
    numbers = {}
    for field, tolerance in FIELDS.items():
        off = [s for s in both if not close(b[s][field], a[s][field], tolerance)]
        numbers[field] = {'off': len(off), 'examples': [[s, a[s][field], b[s][field]] for s in off[:5]]}
    for window in 'dwmqhy':
        off = [s for s in both if not close(b[s]['ret'][window], a[s]['ret'][window], .02)]
        numbers[f'ret.{window}'] = {'off': len(off), 'examples': [[s, a[s]['ret'][window], b[s]['ret'][window]] for s in off[:5]]}
    report['numbers'] = numbers
    report['themeRanksThatDiffer'] = {w: sum(got_rank['ranks'].get(w, {}).get(k) != v for k, v in ranks.items()) for w, ranks in want_rank['ranks'].items()}
    report['benchmarks'] = [want_rank.get('benchmarks'), got_rank.get('benchmarks')]
    report['refresh'] = json.loads(run.stdout)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
