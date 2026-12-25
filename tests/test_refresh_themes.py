"""Runs the refresh end to end against a local stand-in for Alpaca."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('refresh_themes', ROOT / 'scripts/refresh-themes.py')
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)
SESSION = '2026-12-24'


def sessions(count):
    day, out = date.fromisoformat(SESSION), []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return out[::-1]


DAYS = sessions(290)


class Alpaca(BaseHTTPRequestHandler):
    skip, quiet, volume = set(), set(), 5_000_000

    def do_GET(self):
        query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        names = [s for s in query['symbols'].split(',') if s not in self.skip]
        half = len(names) // 2
        page = names[half:] if query.get('page_token') else names[:half]
        bars = {}
        for s in page:
            width = 1.005 if s in self.quiet else 1.04
            bars[s] = [{'t': f'{d}T05:00:00Z', 'h': (100 + i) * width, 'l': 100 + i, 'c': 100 + i, 'v': self.volume} for i, d in enumerate(DAYS)]
        body = json.dumps({'bars': bars, 'next_page_token': None if query.get('page_token') else 'next'}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.work = Path(self.folder.name)
        for name in ('scripts', 'data'):
            shutil.copytree(ROOT / name, self.work / name)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Alpaca)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        Alpaca.skip, Alpaca.quiet, Alpaca.volume = set(), set(), 5_000_000
        # Published data must not decide these tests, so start one session back.
        catalog = self.read('daily-scan')
        catalog['asOf'] = '2026-12-23'
        for company in catalog['companies'].values():
            company.update(adr=4.0, dv=1_900_000_000)
        self.write('daily-scan', catalog)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()

    def read(self, name):
        return json.loads((self.work / f'data/{name}.json').read_text())

    def write(self, name, data):
        (self.work / f'data/{name}.json').write_text(json.dumps(data))

    def run_refresh(self):
        env = {**os.environ, 'ALPACA_DATA_URL': f'http://127.0.0.1:{self.server.server_port}', 'APCA_API_KEY_ID': 'test', 'no_proxy': '*'}
        return subprocess.run([sys.executable, 'scripts/refresh-themes.py', '--as-of', SESSION], cwd=self.work, env=env, capture_output=True, text=True)

    def test_full_refresh(self):
        Alpaca.quiet = {'AVAV', 'AAPL'}
        done = self.run_refresh()
        self.assertEqual(done.returncode, 0, done.stderr)
        catalog = self.read('daily-scan')
        self.assertEqual(catalog['asOf'], SESSION)
        self.assertIn('AVAV', catalog['companies'])  # a quiet name is hidden on the page, not left out of the data
        self.assertEqual(catalog['companies']['AVAV']['last'], 389)
        row = catalog['companies']['NVDA']
        self.assertAlmostEqual(row['adr'], 4.0)
        self.assertAlmostEqual(row['ret']['w'], (389 / 384 - 1) * 100)
        self.assertAlmostEqual(row['ext'], (389 / 364.5 - 1) * 100)
        self.assertEqual(self.read('theme-ranks')['sessions'][-1]['asOf'], SESSION)

    def test_a_partial_answer_changes_nothing(self):
        roster = self.read('theme-roster')
        Alpaca.skip = {s for t in roster['themes'][:12] for s in t['tickers']}
        before = (self.work / 'data/daily-scan.json').read_bytes()
        done = self.run_refresh()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('Nothing was changed', done.stderr)
        self.assertEqual((self.work / 'data/daily-scan.json').read_bytes(), before)

    def test_wrong_looking_numbers_change_nothing(self):
        Alpaca.volume = 5_000
        before = (self.work / 'data/daily-scan.json').read_bytes()
        done = self.run_refresh()
        self.assertIn('look wrong', done.stderr)
        self.assertEqual((self.work / 'data/daily-scan.json').read_bytes(), before)

    def test_broken_json_changes_nothing(self):
        path = self.work / 'data/theme-roster.json'
        path.write_text(path.read_text().replace('"tickers": [', '"tickers": ', 1))
        done = self.run_refresh()
        self.assertIn('not valid JSON at line', done.stderr)


class DefaultsTests(unittest.TestCase):
    def test_page_and_data_agree(self):
        source = (ROOT / 'themes.js').read_text()
        self.assertIn('DEFAULTS = { minAdr: 3.5, minDv: 10, minPrice: 3 }', source)
        self.assertEqual(refresh.BROWSE, {'minAdr': 3.5, 'minDv': 10_000_000, 'minPrice': 3})


class RosterTests(unittest.TestCase):
    def test_the_committed_list_is_clean(self):
        self.assertEqual(refresh.roster_problems(json.loads((ROOT / 'data/theme-roster.json').read_text())), [])

    def test_typos_and_repeats_are_named(self):
        problems = refresh.roster_problems({'themes': [{'id': 'drones', 'name': 'Drones', 'tickers': ['AVAV', 'avav', 'AVAV', 'KT OS']}, {'id': 'drones', 'name': 'Other', 'tickers': []}]})
        self.assertEqual(len(problems), 5)


if __name__ == '__main__':
    unittest.main()
