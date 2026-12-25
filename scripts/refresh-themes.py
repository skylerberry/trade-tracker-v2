#!/usr/bin/env python3
"""Rebuild the Themes page data from data/theme-roster.json and daily prices.

data/theme-roster.json is the one list of themes and tickers. Edit it by hand,
one theme at a time, then:

    python3 scripts/refresh-themes.py --check                 # typos, repeats, what changed since main
    python3 scripts/refresh-themes.py --check --prices        # also: does every changed ticker trade?
    python3 scripts/refresh-themes.py                         # rebuild data/daily-scan.json and theme-ranks.json

Every ticker that traded is written with its numbers. The page opens at 3.5% ADR,
$10M average volume and $3, and visitors change that in Filters (themes.js,
DEFAULTS). Theme returns use the fixed 3% ADR / $100M group whatever is shown.

Only data.alpaca.markets is contacted, for the roster's tickers plus SPY and QQQ.
The key ID is read from the environment. In a Claude Code cloud session the
secret is added to the request outside the session; elsewhere it is read from
APCA_API_SECRET_KEY or ALPACA_SECRET_KEY.
"""
import argparse
import importlib.util
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ROSTER, CATALOG, RANKS = 'data/theme-roster.json', 'data/daily-scan.json', 'data/theme-ranks.json'
BLURBS = 'data/company-descriptions.json'
MAG7 = ['AAPL', 'MSFT', 'AMZN', 'GOOGL', 'META', 'NVDA', 'TSLA']
INDEXES = ['SPY', 'QQQ']
BROWSE = {'minAdr': 3.5, 'minDv': 10_000_000, 'minPrice': 3}  # keep in step with DEFAULTS in themes.js
TICKER = re.compile(r'^[A-Z]{1,5}(\.[A-Z]{1,3})?$')
DATA_URL = os.environ.get('ALPACA_DATA_URL', 'https://data.alpaca.markets')
ET = ZoneInfo('America/New_York')


# ---------- roster ----------

def roster_problems(roster):
    problems, ids, names = [], set(), set()
    themes = roster.get('themes') if isinstance(roster, dict) else None
    if not isinstance(themes, list) or not themes:
        return ['The file has no "themes" list.']
    for n, theme in enumerate(themes, 1):
        if not isinstance(theme, dict):
            problems.append(f'Theme {n} is not an object.')
            continue
        name, tid, tickers = theme.get('name'), theme.get('id'), theme.get('tickers')
        label = name or tid or f'Theme {n}'
        if not name or not tid:
            problems.append(f'{label}: needs both "id" and "name".')
        if tid in ids or name in names:
            problems.append(f'{label}: this id or name is used twice.')
        ids.add(tid)
        names.add(name)
        if not isinstance(tickers, list) or not tickers:
            problems.append(f'{label}: has no tickers.')
            continue
        seen = set()
        for ticker in tickers:
            if not isinstance(ticker, str) or not TICKER.match(ticker):
                problems.append(f'{label}: {ticker!r} is not a ticker. Use capitals, like AVAV or BRK.B.')
            elif ticker in seen:
                problems.append(f'{label}: {ticker} is listed twice.')
            seen.add(ticker if isinstance(ticker, str) else None)
    return problems


def load_roster(path):
    try:
        roster = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as error:
        sys.exit(f'{ROSTER} is not valid JSON at line {error.lineno}, column {error.colno}: {error.msg}. Nothing was changed.')
    problems = roster_problems(roster)
    if problems:
        sys.exit('\n'.join(['The theme list has problems. Nothing was changed.', *(f'- {p}' for p in problems)]))
    return roster


def roster_changes(roster, ref):
    shown = subprocess.run(['git', '-C', str(ROOT), 'show', f'{ref}:{ROSTER}'], capture_output=True, text=True)
    if shown.returncode:
        sys.exit(f'Could not read the published list at {ref}: {shown.stderr.strip()}')
    before = {t['id']: t for t in json.loads(shown.stdout)['themes']}
    after = {t['id']: t for t in roster['themes']}
    changes = []
    for tid in [*after, *(t for t in before if t not in after)]:
        old, new = before.get(tid, {}).get('tickers', []), after.get(tid, {}).get('tickers', [])
        added, removed = [t for t in new if t not in old], [t for t in old if t not in new]
        renamed = tid in before and tid in after and before[tid]['name'] != after[tid]['name']
        if added or removed or renamed or (tid in before) != (tid in after):
            changes.append({'theme': (after.get(tid) or before[tid])['name'], 'added': added, 'removed': removed,
                            **({'newTheme': True} if tid not in before else {}), **({'themeRemoved': True} if tid not in after else {})})
    return changes


# ---------- prices ----------

def request_headers():
    key = os.environ.get('APCA_API_KEY_ID') or os.environ.get('ALPACA_API_KEY')
    if not key:
        sys.exit('No Alpaca key ID in the environment (APCA_API_KEY_ID). Nothing was changed.')
    headers = {'APCA-API-KEY-ID': key}
    secret = os.environ.get('APCA_API_SECRET_KEY') or os.environ.get('ALPACA_SECRET_KEY')
    if secret:
        headers['APCA-API-SECRET-KEY'] = secret
    return headers


def get_page(params, headers):
    request = urllib.request.Request(f'{DATA_URL}/v2/stocks/bars?{urllib.parse.urlencode(params)}', headers=headers)
    failure = ''
    for attempt in range(6):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500:
                sys.exit(f'Alpaca refused the request: HTTP {error.code} {error.read(200).decode("utf-8", "replace")}. Nothing was changed.')
            failure = f'HTTP {error.code}'
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            failure = str(error)
        time.sleep(2 ** attempt)
    sys.exit(f'Alpaca did not answer after 6 tries ({failure}). Nothing was changed.')


def daily_bars(symbols, start):
    """{symbol: [(date, high, low, close, volume), ...]} — SIP, adjusted for splits and dividends."""
    headers, out, symbols = request_headers(), {}, sorted(symbols)
    for i in range(0, len(symbols), 100):
        params = {'symbols': ','.join(symbols[i:i + 100]), 'timeframe': '1Day', 'start': start,
                  'feed': 'sip', 'adjustment': 'all', 'limit': 10000}
        while True:
            page = get_page(params, headers)
            for symbol, rows in (page.get('bars') or {}).items():
                out.setdefault(symbol, []).extend((r['t'][:10], r['h'], r['l'], r['c'], r['v']) for r in rows)
            if not page.get('next_page_token'):
                break
            params['page_token'] = page['next_page_token']
    return {symbol: sorted(rows) for symbol, rows in out.items()}


# ---------- measurements, as written in docs/themes-updates.md ----------

def percent(value, base):
    return (value / base - 1) * 100 if value and base else None


def rounded(value, places):
    return None if value is None else round(value, places)


def sma(values, length):
    return sum(values[-length:]) / length if len(values) >= length else None


def ema(values, length):
    if len(values) < length:
        return None
    level = sum(values[:length]) / length
    for value in values[length:]:
        level += (value - level) * 2 / (length + 1)
    return level


def measure(bars, session):
    """Every number the page shows for one stock, or None if it did not trade that session."""
    bars = [b for b in bars if b[0] <= session]
    if len(bars) < 2 or bars[-1][0] != session:
        return None
    closes = [b[3] for b in bars]
    last = closes[-1]
    recent = bars[-20:]
    if not last or any(not b[2] for b in recent):
        return None

    def back(sessions):
        return percent(last, closes[-1 - sessions]) if len(closes) > sessions else None

    prior = str(int(session[:4]) - 1)
    year_end = [b[3] for b in bars if b[0][:4] == prior and b[0] >= f'{prior}-12-24']
    high = max(b[1] for b in bars[-252:]) if len(bars) >= 252 else None
    row = {
        'last': last,
        'adr': round(100 * sum(b[1] / b[2] - 1 for b in recent) / len(recent), 3),
        'dv': round(sum(b[3] * b[4] for b in bars[-30:]) / len(bars[-30:])),
        'ext': percent(last, sma(closes, 50)),
        'ema10': rounded(percent(last, ema(closes, 10)), 3), 'ema21': rounded(percent(last, ema(closes, 21)), 3),
        'sma200': rounded(percent(last, sma(closes, 200)), 3),
        'dist52h': round(max(0, (1 - last / high) * 100), 2) if high else None,
        'ret': {'d': back(1), 'w': back(5), 'm': back(21), 'q': back(63), 'h': back(126),
                'y': rounded(percent(last, year_end[-1]) if year_end else None, 2)},
    }
    numbers = [v for v in [*row.values(), *row['ret'].values()] if isinstance(v, (int, float))]
    return row if all(math.isfinite(v) for v in numbers) else None


def latest_completed_session(now):
    day = now.date()
    if day.weekday() < 5 and (now.hour, now.minute) >= (16, 15):
        return day
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


# ---------- the refresh ----------

def write_json(path, data):
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    temporary.replace(path)


def looks_wrong(previous, companies, indexes):
    """Reasons not to trust the new numbers, judged against the last good page."""
    reasons = []
    for symbol, returns in indexes.items():
        if returns['d'] is None or abs(returns['d']) > 15:
            reasons.append(f'{symbol} shows a daily move of {returns["d"]}.')
    both = [s for s in companies if s in previous['companies']]
    if len(both) < 0.9 * len(previous['companies']):
        reasons.append(f'Only {len(both)} of {len(previous["companies"])} published names are left.')
    for field, label in (('dv', 'average volume'), ('adr', 'ADR')):
        ratios = [companies[s][field] / previous['companies'][s][field] for s in both if previous['companies'][s].get(field)]
        middle = statistics.median(ratios) if ratios else 0
        if not 0.5 <= middle <= 2:
            reasons.append(f'The typical {label} is {middle:.2f} times the last published one.')
    moves = [c['ret']['d'] for c in companies.values() if c['ret']['d'] is not None]
    if moves and sum(m == 0 for m in moves) > 0.2 * len(moves):
        reasons.append('More than a fifth of the names show no move at all.')
    return reasons


def refresh(as_of=None):
    now = datetime.now(ET)
    target = date.fromisoformat(as_of) if as_of else latest_completed_session(now)
    if target > latest_completed_session(now):
        sys.exit(f'{target} has not closed yet (16:15 ET). Nothing was changed.')
    roster = load_roster(ROOT / ROSTER)
    previous = json.loads((ROOT / CATALOG).read_text(encoding='utf-8'))
    blurbs = json.loads((ROOT / BLURBS).read_text(encoding='utf-8'))
    themes = [t for t in roster['themes'] if t['id'] != 'mag-7'] + [{'id': 'mag-7', 'name': 'Mag 7', 'tickers': MAG7}]
    wanted = {s for t in themes for s in t['tickers']}

    start = min(target - timedelta(days=420), date(target.year - 1, 12, 20)).isoformat()
    bars = daily_bars(wanted | set(INDEXES), start)
    session = max((b[0] for b in bars.get('SPY', []) if b[0] <= target.isoformat()), default=None)
    if not session:
        sys.exit('No SPY price came back, so the session is unknown. Nothing was changed.')
    if session < previous.get('asOf', ''):
        sys.exit(f'The newest session is {session}, older than the published {previous["asOf"]}. Nothing was changed.')

    rows = {s: measure(bars.get(s, []), session) for s in wanted}
    priced = {s: r for s, r in rows.items() if r}
    no_price = sorted(wanted - set(priced))
    # A partial answer must never replace a good page.
    if not set(MAG7) <= set(priced) or len(priced) < 0.9 * len(wanted):
        sys.exit(f'Prices came back for only {len(priced)} of {len(wanted)} tickers. Nothing was changed.')

    companies = {}
    for symbol in sorted(priced):
        known, last = blurbs.get(symbol, {}), previous['companies'].get(symbol, {})
        companies[symbol] = {'ticker': symbol, 'name': known.get('name') or last.get('name') or symbol,
                             'does': known.get('does') or last.get('does') or '', **priced[symbol]}
    catalog = {
        'source': 'daily-scan', 'asOf': session, 'rosterAsOf': roster.get('asOf'),
        'browse': BROWSE,
        'rank': {'minAdr': 3, 'minDv': 100000000},
        'themes': [{**t, 'tickers': [s for s in t['tickers'] if s in priced]} for t in themes],
        'companies': companies, 'unassigned': [],
    }
    spec = importlib.util.spec_from_file_location('theme_ranks', ROOT / 'scripts/theme_ranks.py')
    theme_ranks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(theme_ranks)
    indexes = {s: r['ret'] for s in INDEXES if (r := measure(bars.get(s, []), session))}
    if len(indexes) < len(INDEXES):
        sys.exit('SPY or QQQ is missing. Nothing was changed.')
    reasons = looks_wrong(previous, companies, indexes)
    if reasons:
        sys.exit('\n'.join(['The new numbers look wrong. Nothing was changed.', *(f'- {r}' for r in reasons)]))
    history = theme_ranks.upsert_session(theme_ranks.load_history(ROOT / RANKS), theme_ranks.session_record(catalog, indexes))
    write_json(ROOT / CATALOG, catalog)
    write_json(ROOT / RANKS, history)
    print(json.dumps({
        'asOf': session, 'expected': target.isoformat(), 'newSession': session > previous.get('asOf', ''), 'themes': len(themes), 'tickers': len(priced),
        'noPrice': no_price,
        'noBlurb': [s for s, c in companies.items() if not c['does']], 'rankSessions': len(history['sessions']),
    }, indent=2))


def check(ref, prices):
    roster = load_roster(ROOT / ROSTER)
    changes = roster_changes(roster, ref)
    report = {'ok': True, 'themes': len(roster['themes']), 'tickers': len({s for t in roster['themes'] for s in t['tickers']}), 'changes': changes}
    added = sorted({s for c in changes for s in c['added']})
    if prices and added:
        session = latest_completed_session(datetime.now(ET))
        bars = daily_bars(set(added) | {'SPY'}, (session - timedelta(days=420)).isoformat())
        day = bars['SPY'][-1][0]
        rows = {s: measure(bars.get(s, []), day) for s in added}
        report['added'] = {s: r and {k: r[k] for k in ('last', 'adr', 'dv')} for s, r in rows.items()}
        report['ok'] = all(rows.values())
        if not report['ok']:
            report['noPrice'] = [s for s, r in rows.items() if not r]
    print(json.dumps(report, indent=2))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true', help='Check the theme list and show what changed. Writes nothing.')
    parser.add_argument('--prices', action='store_true', help='With --check: look up added tickers at Alpaca')
    parser.add_argument('--against', default='origin/main', help='With --check: the published version to compare with')
    parser.add_argument('--as-of', help='Rebuild one past session (YYYY-MM-DD)')
    options = parser.parse_args()
    if options.check:
        sys.exit(check(options.against, options.prices))
    refresh(options.as_of)
