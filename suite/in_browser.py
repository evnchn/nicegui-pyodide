"""Runs in the engine tab: NiceGUI's own pytest suite, with its Screen fixture driving the app tab.

The real ``selenium`` package runs here too. Its commands leave through ``fetch`` to ``run.py``, which passes
them to ChromeDriver. Only what needs an operating system is replaced: the server thread and the driver start.
"""
import asyncio
import json
import os
import sys
import threading
import time

from js import Object, fetch, location  # type: ignore
from pyodide.ffi import can_run_sync, run_sync, to_js  # type: ignore

JOB: dict = {}
_busy_sleep = time.sleep


def _sleep(seconds: float) -> None:
    if can_run_sync():
        run_sync(asyncio.sleep(seconds))
    else:
        _busy_sleep(seconds)


async def _post(path: str, data) -> str:
    response = await fetch(path, to_js({'method': 'POST', 'body': json.dumps(data)}, dict_converter=Object.fromEntries))
    return await response.text()


class _Event(threading.Event):
    def wait(self, timeout=None) -> bool:
        deadline = time.time() + (timeout or 1e9)
        while not self.is_set() and time.time() < deadline:
            _sleep(0.01)
        return self.is_set()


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
            result = super().execute(command, params)
            if command == 'w3cGetWindowHandles':
                result['value'] = [handle for handle in result['value'] if handle != JOB['engine']]
            return result

        def _request(self, method, url, body=None):
            return json.loads(run_sync(_post('webdriver', [method, url, body])))

    class Driver(ChromiumDriver):
        def __init__(self) -> None:  # pylint: disable=super-init-not-called
            WebDriver.__init__(self, command_executor=Relay('http://chromedriver'), options=Options())

    return Driver()


class Plugin:
    """Reports every test to ``run.py`` and runs coroutine tests on the browser's event loop."""

    def __init__(self) -> None:
        self.reports: dict = {}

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


async def main(job: dict) -> None:
    """Run the tests of this job and report each of them."""
    import pytest
    JOB.update(job)
    os.environ['MPLBACKEND'] = 'Agg'
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    sys.dont_write_bytecode = True
    time.sleep = _sleep
    if job['packages']:
        import pyodide_js  # type: ignore
        await pyodide_js.loadPackage(to_js(job['packages']))

    os.environ['NICEGUI_PYODIDE_MODE'] = 'server'
    from nicegui_pyodide import server
    server.install()

    from nicegui import helpers
    helpers.find_free_port = lambda *_, **__: int(location.port)  # type: ignore[assignment]
    from nicegui.testing import Screen
    from nicegui.testing import screen as screen_module
    from nicegui.testing import screen_plugin
    screen_plugin.WebDriver = lambda **_: _make_driver()  # type: ignore
    screen_module.threading.Event = _Event  # type: ignore[misc]

    def start_server(self, timeout: float = 3.0) -> None:  # pylint: disable=unused-argument
        screen_module.prepare_simulation()
        screen_module.ui.run(**self.ui_run_kwargs)
        run_sync(server.start())
        self.server_thread = _ServerThread()

    def stop_server(self) -> None:
        self.close()
        self.caplog.clear()
        run_sync(server.stop())

    Screen.start_server = start_server  # type: ignore[method-assign]
    Screen.stop_server = stop_server  # type: ignore[method-assign]

    os.chdir(os.path.dirname(__file__))
    pytest.main(['-p', 'no:cacheprovider', '-q', '--tb=short', '--rootdir=.', '-c', 'suite.ini', '--continue-on-collection-errors', *job['tests']], plugins=[Plugin()])
    await _post('event', {'kind': 'end'})
