"""Score nicegui-pyodide with NiceGUI's own browser tests. See RECORD.md for usage."""
from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import queue
import signal
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from selenium import webdriver

HERE = Path(__file__).parent
PACKAGE = HERE.parent / 'nicegui_pyodide'
TYPES = {'.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.wasm': 'application/wasm', '.json': 'application/json'}
TEST_TIMEOUT = 90


def bundle(wheels: Path, tests: Path) -> bytes:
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
        for path in sorted(tests.rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:
                z.write(path, Path('tests') / path.relative_to(tests))
        z.write(HERE / 'in_browser.py', 'in_browser.py')
        z.writestr('suite.ini', '[pytest]\nmain_file =\nmarkers =\n    asyncio\n    screen\n    order\n')
    return buffer.getvalue()


class Shard:
    """One Chrome with an engine tab and an app tab, plus the small static server they load from."""

    def __init__(self, tests: list[str], site: bytes, args: argparse.Namespace, results: dict) -> None:
        self.todo, self.site, self.args, self.results = tests, site, args, results
        self.events: queue.Queue = queue.Queue()
        self.job: dict = {}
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
                if path == '/__engine/job':
                    return self.reply(json.dumps(shard.job).encode())
                file = {'/sw.js': PACKAGE / 'static/server/sw.js', '/__engine/': HERE / 'engine.html'}.get(path)
                if path.startswith('/__engine/pyodide/'):
                    file = args.pyodide / path.rsplit('/', 1)[1]
                    if not file.exists():
                        fetch_from_cdn(file)
                if file is None:
                    return self.reply(b'not found', 'text/plain', 404)
                return self.reply(file.read_bytes(), TYPES.get(file.suffix, 'application/octet-stream'))

            def do_POST(self) -> None:
                data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.path == '/__engine/event':
                    shard.events.put(data)
                    if 'TRACE' in os.environ:
                        print(f'{time.time() % 1000:.2f}', str(data)[:200], flush=True)
                    return self.reply(b'{}')
                method, url, body = data
                connection = http.client.HTTPConnection('localhost', shard.driver.service.port, timeout=120)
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

    def start_chrome(self) -> None:
        options = webdriver.ChromeOptions()
        options.binary_location = os.environ.get('CHROME_BINARY_LOCATION', '')
        for flag in ('headless', 'no-sandbox', 'window-size=600x600', 'use-gl=angle', 'disable-search-engine-choice-screen',
                     'disable-background-timer-throttling', 'disable-backgrounding-occluded-windows', 'disable-renderer-backgrounding'):
            options.add_argument(flag)
        options.set_capability('goog:loggingPrefs', {'browser': 'ALL'})
        self.driver = webdriver.Chrome(options=options)
        self.driver.set_script_timeout(30)

    def boot(self, tests: list[str]) -> None:
        self.start_chrome()
        engine = self.driver.current_window_handle
        self.job = {'tests': tests, 'session': self.driver.session_id, 'capabilities': self.driver.capabilities,
                    'engine': engine, 'packages': self.args.packages}
        self.driver.get(f'http://localhost:{self.httpd.server_address[1]}/__engine/')
        self.driver.switch_to.new_window('tab')

    def run(self) -> None:
        """Run all tests; after a hang or crash, restart Chrome and go on behind the culprit."""
        while self.todo:
            self.events = queue.Queue()
            self.boot(self.todo)
            current, started = None, time.time()
            try:
                while True:
                    event = self.events.get(timeout=TEST_TIMEOUT)
                    if event['kind'] == 'start':
                        current = event['test']
                    elif event['kind'] == 'finish':
                        self.record(event.pop('test'), event)
                        current = None
                    else:
                        break
                text = event.get('text', 'the engine ended without running this test')
            except queue.Empty:
                text = f'no answer for {TEST_TIMEOUT} s'
            self.driver.quit()
            if self.todo:
                print(f'restart after {time.time() - started:.0f} s at {current}: {text[-1500:]}', flush=True)
                self.record(current or self.todo[0], {'outcome': 'hang', 'text': text, 'seconds': TEST_TIMEOUT})
        self.httpd.shutdown()

    def record(self, test: str, result: dict) -> None:
        self.results[test] = result
        self.args.out.write_text(json.dumps(self.results, indent=1))
        if test in self.todo:
            self.todo.remove(test)
        if self.args.verbose or result['outcome'] == 'hang':
            print(result['outcome'], test, f'{result["seconds"]:.1f}s', flush=True)


def fetch_from_cdn(file: Path) -> None:
    version = json.loads((file.parent / 'pyodide-lock.json').read_text())['info'].get('version') or '314.0.3'
    with urllib.request.urlopen(f'https://cdn.jsdelivr.net/pyodide/v{version}/full/{file.name}') as response:
        partial = file.with_suffix(f'.{threading.get_ident()}')
        partial.write_bytes(response.read())
        partial.rename(file)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tests', nargs='+', help='node ids or files with one node id per line')
    parser.add_argument('--suite', type=Path, required=True, help="NiceGUI's tests folder")
    parser.add_argument('--wheels', type=Path, required=True)
    parser.add_argument('--pyodide', type=Path, required=True)
    parser.add_argument('--packages', nargs='*', default=[], help='Pyodide packages the tests need')
    parser.add_argument('--shards', type=int, default=3)
    parser.add_argument('--out', type=Path, default=Path('results.json'))
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()
    tests = [line for item in args.tests for line in (Path(item).read_text().splitlines() if item.endswith('.txt') else [item])]
    site = bundle(args.wheels, args.suite)
    results: dict = {}
    start = time.time()
    shards = [Shard(tests[i::args.shards], site, args, results) for i in range(min(args.shards, len(tests)))]
    signal.signal(signal.SIGTERM, lambda *_: [shard.driver.service.process.terminate() for shard in shards] and os._exit(1))
    threads = [threading.Thread(target=shard.run) for shard in shards]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    passed = sum(result['outcome'] in {'passed', 'xfailed', 'skipped'} for result in results.values())
    print(f'{passed} of {len(results)} passed ({passed / len(results):.1%}) in {time.time() - start:.0f} s')


if __name__ == '__main__':
    main()
