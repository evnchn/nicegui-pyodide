"""Builds real scripts with demo.py and uses them. Needs ``INPUTS``, the folder filled by prepare.sh.

NiceGUI forces ``ui.run(show=False, reload=False)`` under pytest and refuses scripts without pages there, so its own
tests, which run inside the browser with pytest, cannot notice when the most common ways to use it are broken.
"""
import functools
import os
import subprocess
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from selenium import webdriver
from selenium.webdriver.common.by import By

SCRIPT = '''
from nicegui import ui
name = ui.input('Name')
ui.label().bind_text_from(name, 'value', lambda value: f'Hello {value}!')
ui.run()
'''
PAGES = '''
from nicegui import app, ui

@ui.page('/')
def index():
    app.storage.user['visits'] = app.storage.user.get('visits', 0) + 1
    ui.label(f'visit {app.storage.user["visits"]}')
    ui.link('Next', '/second/42')

@ui.page('/second/{number}')
def second(number: int):
    ui.label(f'number {number + 1}')
    ui.link('Back', '/')

ui.run(storage_secret='test')
'''


@pytest.fixture
def browser():
    options = webdriver.ChromeOptions()
    options.binary_location = os.environ.get('CHROME_BINARY_LOCATION', '')
    for flag in ('headless', 'no-sandbox'):
        options.add_argument(flag)
    driver = webdriver.Chrome(options=options)
    driver.implicitly_wait(60)
    yield driver
    driver.quit()


@pytest.fixture
def serve(tmp_path: Path):
    requests: list[str] = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, format, *args) -> None:  # pylint: disable=redefined-builtin
            requests.append(str(args[0]))

    def start(script: str) -> tuple[str, list[str]]:
        (tmp_path / 'main.py').write_text(script)
        subprocess.run([sys.executable, Path(__file__).with_name('demo.py'), tmp_path / 'main.py', tmp_path / 'out',
                        '--inputs', os.environ['INPUTS']], check=True)
        server.RequestHandlerClass = functools.partial(Handler, directory=tmp_path / 'out')
        return f'http://localhost:{server.server_address[1]}', requests

    server = ThreadingHTTPServer(('localhost', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield start
    server.shutdown()


def find(browser, text: str):
    return browser.find_element(By.XPATH, f'//*[not(self::script)]/text()[contains(., "{text}")]/..')


def test_script_without_pages(browser, serve):
    url, _ = serve(SCRIPT)
    browser.get(url)
    browser.switch_to.frame(browser.find_element(By.TAG_NAME, 'iframe'))
    browser.find_element(By.CSS_SELECTOR, 'input[aria-label=Name]').send_keys('Ada')
    find(browser, 'Hello Ada!')


def test_pages_storage_and_deep_link(browser, serve):
    url, requests = serve(PAGES)
    browser.get(url)
    browser.switch_to.frame(browser.find_element(By.TAG_NAME, 'iframe'))
    find(browser, 'visit 1')
    requests.clear()
    find(browser, 'Next').click()
    find(browser, 'number 43')
    find(browser, 'Back').click()
    find(browser, 'visit 2')
    assert not requests, 'the pages must not need the file server'

    first = browser.current_window_handle
    browser.switch_to.new_window('tab')
    browser.get(f'{url}/__engine/')  # a second engine makes way for the first
    find(browser, 'visit 3')
    browser.close()
    browser.switch_to.window(first)

    browser.get(f'{url}/second/1')  # the only tab, so this also closes the server
    # Firefox asks the service worker for this icon before the new server has started, and must not get a reload for it
    status = browser.execute_script('window.same = true; return fetch("/favicon.ico").then((response) => response.status)')
    assert status == 503, 'the server has already started, so this does not test it'
    browser.switch_to.frame(browser.find_element(By.TAG_NAME, 'iframe'))
    find(browser, 'number 2')
    browser.switch_to.default_content()
    assert browser.execute_script('return window.same')
