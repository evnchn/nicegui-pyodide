"""Runs in the engine tab: NiceGUI's own pytest suite, with its Screen fixture driving the app tab.

The real ``selenium`` package runs here too. Its commands leave through ``fetch`` to ``run.py``, which passes
them to ChromeDriver. Only what needs an operating system is replaced: the server thread and the driver start.
"""
import asyncio
import base64
import json
import os
import runpy
import sys
import threading
import time
from urllib.parse import unquote

from js import URL, Object, fetch, location  # type: ignore
from pyodide.ffi import can_run_sync, run_sync, to_js  # type: ignore

JOB: dict = {}
_busy_sleep = time.sleep


def _sleep(seconds: float) -> None:
    if can_run_sync():
        run_sync(asyncio.sleep(seconds))
    else:
        _busy_sleep(seconds)


async def _post(path: str, data) -> str:
    response = await fetch('/__engine/' + path, to_js({'method': 'POST', 'body': json.dumps(data)}, dict_converter=Object.fromEntries))
    return await response.text()


class _Event(threading.Event):
    def wait(self, timeout=None) -> bool:
        deadline = time.time() + (timeout or 1e9)
        while not self.is_set() and time.time() < deadline:
            _sleep(0.01)
        return self.is_set()


_failed_requests: list[str] = []


def _track_failed_requests() -> None:
    import httpx2

    def track(response) -> None:
        if response.status_code >= 400:
            _failed_requests.append(URL.new(str(response.url)).href)

    send, async_send = httpx2.Client.send, httpx2.AsyncClient.send

    def tracked_send(self, *args, **kwargs):
        response = send(self, *args, **kwargs)
        track(response)
        return response

    async def tracked_async_send(self, *args, **kwargs):
        response = await async_send(self, *args, **kwargs)
        track(response)
        return response

    httpx2.Client.send, httpx2.AsyncClient.send = tracked_send, tracked_async_send


class _ServerThread:
    def is_alive(self) -> bool:
        return True


def _make_driver():
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.remote_connection import ChromeRemoteConnection
    from selenium.webdriver.chromium.webdriver import ChromiumDriver
    from selenium.webdriver.remote.webdriver import WebDriver

    class Relay(ChromeRemoteConnection):
        def execute(self, command, params):
            if command == 'newSession':
                return {'value': {'sessionId': JOB['session'], 'capabilities': JOB['capabilities']}}
            if command == 'quit':
                return {'value': None}  # this tab would die with the driver; run.py quits it
            if command == 'uploadFile':
                return {'value': run_sync(_post('upload', params['file']))}
            if command == 'deleteAllCookies' or 'clearDataForOrigin' in str(params):
                sys.modules['nicegui_pyodide.server']._cookies.clear()  # the app's cookies are not in Chrome's jar
            result = super().execute(command, params)
            if command == 'getLog':
                # Python's own requests leave from the engine tab, so their errors end up in Chrome's console, too
                for url in _failed_requests:
                    own = next((entry for entry in result['value'] if entry['message'].startswith(f'{url} - Failed to load')), None)
                    if own:
                        result['value'].remove(own)
                _failed_requests.clear()
            if command == 'w3cGetWindowHandles':
                hidden = JOB['engine'] if JOB['design'] == 'server' else None
                result['value'] = [handle for handle in result['value'] if handle != hidden]
            return result

        def _request(self, method, url, body=None):
            if JOB['mac'] and url.endswith('/actions'):
                body = body.replace('\\ue009', '\\ue03d')  # Python sees no macOS here, but Chrome expects Cmd, not Ctrl
            return json.loads(run_sync(_post('webdriver', [method, url, body])))

    class Driver(ChromiumDriver):
        def __init__(self) -> None:  # pylint: disable=super-init-not-called
            WebDriver.__init__(self, command_executor=Relay('http://chromedriver'), options=Options())

    return Driver()


class Plugin:
    """Reports every test to ``run.py`` and runs coroutine tests on the browser's event loop."""

    def __init__(self) -> None:
        self.reports: dict = {}

    def pytest_collection_modifyitems(self, items) -> None:
        wanted = {test: i for i, test in enumerate(JOB['tests'])}
        items[:] = sorted((item for item in items if item.nodeid in wanted), key=lambda item: wanted[item.nodeid])

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            run_sync(_post('event', {'kind': 'uncollected', 'test': report.nodeid, 'text': str(report.longrepr)[-3000:]}))

    def pytest_runtest_logstart(self, nodeid) -> None:
        run_sync(_post('event', {'kind': 'start', 'test': nodeid}))

    def pytest_runtest_logreport(self, report) -> None:
        entry = self.reports.setdefault(report.nodeid, {'outcome': 'passed', 'text': '', 'seconds': 0})
        entry['seconds'] += report.duration
        if report.outcome != 'passed' and entry['outcome'] != 'failed':
            entry['outcome'] = 'xfailed' if hasattr(report, 'wasxfail') else report.outcome
            entry['text'] = str(report.longrepr)[-6000:] + ''.join(f'\n--- {name}\n{text[-3000:]}' for name, text in report.sections)

    def pytest_runtest_logfinish(self, nodeid) -> None:
        run_sync(_post('event', {'kind': 'finish', 'test': nodeid, **self.reports.pop(nodeid)}))

    def pytest_pyfunc_call(self, pyfuncitem):
        if not asyncio.iscoroutinefunction(pyfuncitem.obj):
            return None
        run_sync(pyfuncitem.obj(**{name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}))
        return True


def _use_server() -> None:
    os.environ['NICEGUI_PYODIDE_MODE'] = 'server'
    from nicegui_pyodide import server
    server.install()
    _track_failed_requests()

    from nicegui import helpers
    helpers.find_free_port = lambda *_, **__: int(location.port)  # type: ignore[assignment]
    from nicegui.testing import Screen
    from nicegui.testing import screen as screen_module
    from nicegui.testing import screen_plugin
    screen_plugin.WebDriver = lambda **_: _make_driver()  # type: ignore
    screen_module.threading.Event = _Event  # type: ignore[misc]

    def start_server(self, timeout: float = 3.0) -> None:  # pylint: disable=unused-argument
        main_path = screen_module.get_path_to_main_file(self.pytest_request) if self.pytest_request else None
        if main_path is None:
            screen_module.prepare_simulation()
            screen_module.ui.run(**self.ui_run_kwargs)
        else:
            with screen_module.script_directory_on_sys_path(main_path):
                screen_module.runpy.run_path(str(main_path), run_name='__main__')
        run_sync(server.start())
        self.server_thread = _ServerThread()

    def stop_server(self) -> None:
        self.close()
        self.caplog.clear()
        screen_module.Server.instance.should_exit = True
        run_sync(server.stop())

    Screen.start_server = start_server  # type: ignore[method-assign]
    Screen.stop_server = stop_server  # type: ignore[method-assign]


def _receive_downloads() -> None:
    from nicegui.testing import screen_plugin

    async def receive() -> None:
        for name, content in json.loads(await (await fetch('/__engine/downloads')).text()).items():
            screen_plugin.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
            (screen_plugin.DOWNLOAD_DIR / name).write_bytes(base64.b64decode(content))
    run_sync(receive())


def _use_bridge() -> None:
    import nicegui_pyodide  # noqa: F401  # installs the shims
    import nicegui
    sys.modules['nicegui.nicegui']._on_handshake = None  # type: ignore[attr-defined]  # for nicegui.testing.user
    from nicegui.testing import Screen
    from nicegui.testing import screen as screen_module
    from nicegui.testing import screen_plugin
    screen_plugin.WebDriver = lambda **_: _make_driver()  # type: ignore
    screen_plugin._reset_browser_state = lambda driver: driver.get_log('browser')  # the page is fresh
    screen_module.threading.Event = _Event  # type: ignore[misc]

    def open_page(self, path: str, timeout: float = 3.0) -> None:  # pylint: disable=unused-argument
        assert self.server_thread is None, 'the bridge shows one page per process'
        self.server_thread = _ServerThread()
        pages = nicegui.Client.page_routes.pages
        builder = next((func for func, page in pages.items() if (page.path.rstrip('/') or '/') == (path.split('?')[0].rstrip('/') or '/')), None)
        assert builder is not None, f'the bridge has no page for {path}'

        async def show() -> None:
            client = nicegui.Client(pages[builder], request=None)
            runtime = nicegui_pyodide.PyodideRuntime(client)  # first, because it also provides the request
            with client:
                result = builder()
                if asyncio.iscoroutine(result):
                    await result
            await runtime.mount()
        run_sync(show())

    Screen.open = open_page  # type: ignore[method-assign]
    Screen.stop_server = lambda self: self.caplog.clear()  # type: ignore[method-assign]


async def _run_script(source: str) -> None:
    os.environ['NICEGUI_PYODIDE_MODE'] = 'server'
    from js import document  # type: ignore
    from nicegui_pyodide import server
    server.install()
    with open('main.py', 'w', encoding='utf-8') as file:
        file.write(source)
    sys.argv = ['main.py']  # which NiceGUI runs again for every visitor if the script has no pages
    runpy.run_path('main.py', run_name='__main__')
    await server.start()
    document.getElementById('loading').remove()
    frame = document.createElement('iframe')
    wanted = unquote(location.search[1:])  # set by the service worker
    frame.src = wanted if wanted.startswith('/') and not wanted.startswith('//') else '/'
    document.body.append(frame)


async def main(job: dict) -> None:
    """Run the script of this job, or its tests and report each of them."""
    JOB.update(job)
    os.environ['MPLBACKEND'] = 'Agg'
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    sys.dont_write_bytecode = True
    time.sleep = _sleep
    if job['packages']:
        import pyodide_js  # type: ignore
        await pyodide_js.loadPackage(to_js(job['packages']))

    if 'main' in job:
        await _run_script(job['main'])
        return

    import pytest
    (_use_server if job['design'] == 'server' else _use_bridge)()
    from nicegui.testing import Screen

    def wait(self, t: float) -> None:
        _sleep(t)
        _receive_downloads()
    Screen.wait = wait  # type: ignore[method-assign]

    os.chdir(os.path.dirname(__file__))
    files = list(dict.fromkeys(test.split('::')[0] for test in job['tests']))  # one unknown id would stop all
    pytest.main(['-p', 'no:cacheprovider', '-q', '--tb=short', '--rootdir=.', '-c', 'suite.ini', '--continue-on-collection-errors', *files], plugins=[Plugin()])
    await _post('event', {'kind': 'end'})
