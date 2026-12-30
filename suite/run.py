"""Score nicegui-pyodide with NiceGUI's own browser tests. See RECORD.md for usage."""
from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import os
import queue
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from selenium import webdriver

HERE = Path(__file__).parent
PACKAGE = HERE.parent / 'nicegui_pyodide'
TYPES = {'.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.mjs': 'text/javascript', '.wasm': 'application/wasm', '.json': 'application/json'}
TEST_TIMEOUT = 90
PYODIDE = '314.0.3'
PYODIDE_PACKAGES = 'tzdata ipython pyarrow numpy pandas polars pillow matplotlib simplejson rpds-py python-dateutil lxml beautifulsoup4'
LOCK = threading.Lock()


def bundle(wheels: Path, nicegui: Path | None) -> bytes:
    """Zip everything the engine tab imports into one archive."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for wheel in sorted(wheels.rglob('*.whl')):
            with zipfile.ZipFile(wheel) as source:
                for name in source.namelist():
                    if not name.endswith(('.map', '/')) and '/selenium-manager' not in name:
                        z.writestr(name, source.read(name))
        for path in sorted(PACKAGE.rglob('*.py')):
            z.write(path, path.relative_to(PACKAGE.parent))
        for folder in ['tests', 'examples/slideshow', 'website/static'] if nicegui else []:
            for path in sorted((nicegui / folder).rglob('*')):
                if path.is_file() and '__pycache__' not in path.parts:
                    z.write(path, path.relative_to(nicegui))
        z.write(HERE / 'test_server_mode.py', 'tests/test_server_mode.py')
        z.write(HERE / 'in_browser.py', 'in_browser.py')
        z.writestr('suite.ini', '[pytest]\nmain_file =\nmarkers =\n    asyncio\n    screen\n    order\n')
    return buffer.getvalue()


class Shard:
    """One Chrome with an engine tab and an app tab, plus the small static server they load from."""

    def __init__(self, tests: list[str], site: bytes, args: argparse.Namespace, results: dict) -> None:
        self.tests, self.site, self.args, self.results = tests, site, args, results
        self.events: queue.Queue = queue.Queue()
        self.job: dict = {}
        self.downloads = Path(tempfile.mkdtemp(prefix='nicegui-suite-'))
        self.uploads = tempfile.TemporaryDirectory(prefix='nicegui-suite-')
        shard = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_) -> None:
                pass

            def reply(self, data: bytes, type_: str = 'application/json', status: int = 200) -> None:
                self.send_response(status)
                self.send_header('Content-Type', type_)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'max-age=3600' if '/pyodide/' in self.path else 'no-store')
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = self.path.split('?')[0]
                if path == '/__engine/site.zip':
                    return self.reply(shard.site, 'application/zip')
                if path == '/__engine/downloads':  # hands each finished download over once
                    files = [file for file in shard.downloads.iterdir() if file.suffix != '.crdownload' and file.name[0] != '.']
                    contents = {file.name: base64.b64encode(file.read_bytes()).decode() for file in files}
                    for file in files:
                        file.unlink()
                    return self.reply(json.dumps(contents).encode())
                if path == '/__engine/job':
                    return self.reply(json.dumps(shard.job).encode())
                file = {'/sw.js': PACKAGE / 'static/server/sw.js', '/__engine/': HERE / 'engine.html',
                        '/__engine/engine.js': HERE / 'engine.js'}.get(path)
                if args.bridge and path == '/index.html':
                    page = re.sub(r'<script type="(module|py)" [^>]*></script>', '', (args.bridge / 'index.html').read_text())
                    return self.reply(page.replace('</body>', '<script type="module" src="/__engine/engine.js"></script></body>').encode(), 'text/html')
                if args.bridge and file is None and (args.bridge / path[1:]).is_file():
                    file = args.bridge / path[1:]
                if path.startswith('/__engine/pyodide/'):
                    file = args.inputs / 'pyodide' / path.rsplit('/', 1)[1]
                    if not file.exists():
                        fetch_from_cdn(file)
                if path == '/favicon.ico':
                    return self.reply(b'', 'image/x-icon')
                if file is None:
                    if 'TRACE' in os.environ:
                        print('not answered by the engine:', path, flush=True)
                    return self.reply(b'not found', 'text/plain', 404)
                return self.reply(file.read_bytes(), TYPES.get(file.suffix, 'application/octet-stream'))

            def do_POST(self) -> None:
                data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.path == '/__engine/event':
                    shard.events.put(data)
                    if 'TRACE' in os.environ:
                        print(f'{time.time() % 1000:.2f}', str(data)[:200], flush=True)
                    return self.reply(b'{}')
                if self.path == '/__engine/upload':  # what ChromeDriver's remote end does: unzip, answer the path
                    folder = Path(tempfile.mkdtemp(dir=shard.uploads.name))
                    with zipfile.ZipFile(io.BytesIO(base64.b64decode(data))) as z:
                        z.extractall(folder)
                    return self.reply(str(next(folder.iterdir())).encode(), 'text/plain')
                method, url, body = data
                connection = http.client.HTTPConnection('localhost', shard.port, timeout=120)
                try:
                    connection.request(method, url.removeprefix('http://chromedriver'), body, {'Content-Type': 'application/json'})
                    sent = time.time()
                    answer = connection.getresponse()
                    value = json.loads(answer.read())
                    if 'TRACE' in os.environ:
                        print(f'{sent % 1000:.2f} {time.time() - sent:.2f}s', url[-40:], (body or '')[:120], str(value)[:120], flush=True)
                    # as selenium's RemoteConnection does, so that its error handler finds what it expects
                    self.reply(json.dumps({'status': answer.status, 'value': json.dumps(value)} if answer.status >= 400 else value).encode())
                finally:
                    connection.close()

        self.httpd = ThreadingHTTPServer(('localhost', 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def start_browser(self) -> None:
        if self.args.browser != 'chrome':
            from playwright_driver import serve
            self.port = serve(self.args.browser)
            options = webdriver.ChromeOptions()
            options.set_capability('nicegui:downloads', str(self.downloads))
            self.driver = webdriver.Remote(f'http://localhost:{self.port}', options=options)
            return
        options = webdriver.ChromeOptions()
        options.binary_location = os.environ.get('CHROME_BINARY_LOCATION', '')
        # like NiceGUI's own nicegui_chrome_options, whose runners on GitHub have no GPU either
        graphics = ('disable-gpu', 'enable-unsafe-swiftshader') if 'GITHUB_ACTIONS' in os.environ else ('use-gl=angle',)
        for flag in (*graphics, 'headless', 'no-sandbox', 'disable-dev-shm-usage', 'window-size=600x600', 'disable-search-engine-choice-screen', 'blink-settings=preferredColorScheme=1',
                     'disable-background-timer-throttling', 'disable-backgrounding-occluded-windows', 'disable-renderer-backgrounding'):
            options.add_argument(flag)
        options.add_experimental_option('prefs', {'download.default_directory': str(self.downloads),
                                                  'download.prompt_for_download': False})
        options.set_capability('goog:loggingPrefs', {'browser': 'ALL'})
        self.driver = webdriver.Chrome(options=options)
        self.port = self.driver.service.port
        self.driver.set_script_timeout(30)

    def boot(self, tests: list[str]) -> None:
        self.start_browser()
        engine = self.driver.current_window_handle
        self.job = {'tests': tests, 'session': self.driver.session_id, 'capabilities': self.driver.capabilities,
                    'engine': engine, 'mac': sys.platform == 'darwin', 'packages': PYODIDE_PACKAGES.split(),
                    'design': 'bridge' if self.args.bridge else 'server'}
        self.driver.get(f'http://localhost:{self.httpd.server_address[1]}/{"index.html" if self.args.bridge else "__engine/"}')
        if not self.args.bridge:
            self.driver.switch_to.new_window('tab')
            if self.args.browser == 'chrome':
                self.driver.execute_cdp_cmd('Page.bringToFront', {})

    def run(self) -> None:
        """Run all tests; after a hang or crash, restart Chrome and go on behind the culprit."""
        while todo := [test for test in self.tests if test not in self.results]:
            batch = todo[:1] if self.args.bridge else todo  # the bridge can only show one page per process
            self.events = queue.Queue()
            self.boot(batch)
            current = None
            event: dict = {}
            try:
                while event.get('kind') not in {'end', 'crash'}:
                    event = self.events.get(timeout=TEST_TIMEOUT)
                    if event['kind'] == 'start':
                        current = event['test']
                    elif event['kind'] == 'finish':
                        current = None
                        self.record(event['test'], event['outcome'], event['text'], event['seconds'])
                    elif event['kind'] == 'uncollected':
                        for test in batch:
                            if test.startswith(event['test']):
                                self.record(test, 'uncollected', event['text'])
            except queue.Empty:
                event = {'kind': 'hang', 'text': f'no answer for {TEST_TIMEOUT} s'}
            self.driver.quit()
            left = [test for test in batch if test not in self.results]
            if event['kind'] == 'end':
                for test in left:
                    self.record(test, 'uncollected', 'pytest did not find this test')
            elif left:
                self.record(current or left[0], event['kind'], event['text'])
        self.httpd.shutdown()
        shutil.rmtree(self.downloads)
        self.uploads.cleanup()

    def record(self, test: str, outcome: str, text: str, seconds: float = 0) -> None:
        with LOCK:
            self.results[test] = {'outcome': outcome, 'seconds': round(seconds, 1), 'text': text}
            self.args.out.write_text(json.dumps(self.results, indent=1))
        if self.args.verbose or outcome in {'hang', 'crash'}:
            print(f'{outcome:11} {seconds:4.1f} s  {test}', flush=True)


def fetch_from_cdn(file: Path) -> None:
    with urllib.request.urlopen(f'https://cdn.jsdelivr.net/pyodide/v{PYODIDE}/full/{file.name}') as response:
        partial = file.with_suffix(f'.{threading.get_ident()}')
        partial.write_bytes(response.read())
        partial.rename(file)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tests', nargs='+', help='node ids or files with one node id per line')
    parser.add_argument('--inputs', type=Path, required=True, help='folder filled by prepare.sh')
    parser.add_argument('--bridge', type=Path, help='score the bridge design instead, built into this folder')
    parser.add_argument('--browser', default='chrome', choices=['chrome', 'chromium', 'firefox', 'webkit'], help='all but chrome need Playwright')
    parser.add_argument('--shards', type=int, default=3)
    parser.add_argument('--out', type=Path, default=Path('results.json'))
    parser.add_argument('--at-least', type=int, default=0, help='fail if fewer tests pass')
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()
    tests = [line for item in args.tests for line in (Path(item).read_text().splitlines() if item.endswith('.txt') else [item])]
    site = bundle(args.inputs / 'wheels', args.inputs / 'nicegui')
    results: dict = {}
    start = time.time()
    shards = [Shard(tests[i::args.shards], site, args, results) for i in range(min(args.shards, len(tests)))]

    def quit_all(*_) -> None:
        Shard.start_browser = None  # type: ignore  # so that no shard starts another one meanwhile
        for shard in shards:
            shard.driver.quit()  # killing ChromeDriver alone would leave its Chrome running
        os._exit(1)
    signal.signal(signal.SIGTERM, quit_all)
    threads = [threading.Thread(target=shard.run) for shard in shards]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for test in tests:
        results.setdefault(test, {'outcome': 'not run', 'seconds': 0, 'text': 'its shard died'})
    failed = {test: result for test, result in results.items() if result['outcome'] not in {'passed', 'xfailed'}}
    for test, result in failed.items():
        print(f'{result["outcome"]:11} {test}')
    passed = len(results) - len(failed)
    expected = sum(result['outcome'] == 'xfailed' for result in results.values())
    print(f'{passed} of {len(results)} passed ({passed / len(results):.1%}) in {time.time() - start:.0f} s'
          + (f', including {expected} expected to fail' if expected else ''))
    if passed < args.at_least:
        sys.exit(f'expected at least {args.at_least}')


if __name__ == '__main__':
    main()
