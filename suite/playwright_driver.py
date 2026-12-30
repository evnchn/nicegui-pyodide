"""The part of WebDriver that NiceGUI's tests use, for the browsers of Playwright.

Selenium needs geckodriver for Firefox and has nothing for a headless WebKit. ``serve('firefox')`` answers the same
HTTP requests as ChromeDriver. Run the tests with ``--browser chromium`` as well: what fails there but not with
ChromeDriver is the fault of this file and not of the browser.

Playwright's WebKit is the engine of Safari, but not Safari itself.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.async_api import Error, async_playwright

ELEMENT = 'element-6066-11e4-a52e-4f735466cecf'
KEYS = {'\ue002': 'Help', '\ue003': 'Backspace', '\ue004': 'Tab', '\ue006': 'Enter', '\ue007': 'Enter', '\ue008': 'Shift', '\ue009': 'Control',
        '\ue00a': 'Alt', '\ue00c': 'Escape', '\ue00d': ' ', '\ue00e': 'PageUp', '\ue00f': 'PageDown', '\ue010': 'End', '\ue011': 'Home',
        '\ue012': 'ArrowLeft', '\ue013': 'ArrowUp', '\ue014': 'ArrowRight', '\ue015': 'ArrowDown', '\ue016': 'Insert', '\ue017': 'Delete',
        '\ue03d': 'Meta', '\n': 'Enter'}
MODIFIERS = {'Shift', 'Control', 'Alt', 'Meta'}
BUTTONS = {0: 'left', 1: 'middle', 2: 'right'}

EXECUTE = '''async ({ script, args, isAsync }) => {
  const elements = [];
  const pack = (value) => {
    if (value === undefined || value === null) return null;
    if (value instanceof Node) return { "%s": elements.push(value) - 1 };
    if (Array.isArray(value) || value instanceof NodeList || value instanceof HTMLCollection) return [...value].map(pack);
    if (typeof value === "function") return {};
    if (typeof value !== "object") return value;
    if (typeof value.toJSON === "function") return value.toJSON();
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, pack(item)]));
  };
  const run = new Function(script);
  const value = await (isAsync ? new Promise((resolve) => run.apply(window, [...args, resolve])) : run.apply(window, args));
  const packed = JSON.stringify(pack(value));
  window.__webdriverElements = elements;
  return [packed, elements.length];
}''' % ELEMENT

FIND = '''([root, using, value]) => {
  root ??= document;
  let found = [];
  if (using === "xpath") {
    const result = document.evaluate(value, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE);
    for (let i = 0; i < result.snapshotLength; i++) found.push(result.snapshotItem(i));
  } else found = [...root.querySelectorAll(value)];
  window.__webdriverElements = found;
  return found.length;
}'''

CENTER = '''(element) => {
  const visible = () => {
    const { left, top, right, bottom } = element.getClientRects()[0] ?? {};
    return [Math.max(0, left), Math.max(0, top), Math.min(innerWidth, right), Math.min(innerHeight, bottom)];
  };
  if (!element.getClientRects().length) return { error: "element not interactable" };
  let [left, top, right, bottom] = visible();
  const inside = (x, y) => document.elementsFromPoint(x, y).some((hit) => element.contains(hit) || hit.contains(element) && hit.shadowRoot);
  if (right <= left || bottom <= top || !inside((left + right) / 2, (top + bottom) / 2)) {
    element.scrollIntoView({ behavior: "instant", block: "end", inline: "nearest" });
    [left, top, right, bottom] = visible();
  }
  if (right <= left || bottom <= top) return { error: "element not interactable" };
  const [x, y] = [(left + right) / 2, (top + bottom) / 2];
  const hit = document.elementFromPoint(x, y);
  if (hit && !element.contains(hit)) return { error: "element click intercepted", by: hit.outerHTML.slice(0, 200) };
  return { x, y };
}'''


class WebDriverError(Exception):
    def __init__(self, kind: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.kind, self.status = kind, status


class Session:
    """One browser context and everything WebDriver remembers about it."""

    def __init__(self, browser, context, downloads: str | None) -> None:
        self.browser, self.context, self.downloads = browser, context, downloads
        self.pages: dict = {}
        self.elements: dict = {}
        self.logs: list[dict] = []
        self.timeouts = {'implicit': 0, 'pageLoad': 300_000, 'script': 30_000}
        self.current = ''
        self.frame = None
        self.mouse = [0.0, 0.0]
        self.last_down = (0.0, [0.0, 0.0], 0)

    def add(self, page) -> str:
        for handle, known in self.pages.items():
            if known is page:
                return handle
        handle = uuid.uuid4().hex.upper()
        self.pages[handle] = page
        page.on('close', lambda _: self.pages.pop(handle, None))
        page.on('pageerror', lambda error: self._log('SEVERE', f'{page.url} Uncaught {error}', 'javascript'))
        page.on('download', lambda download: asyncio.ensure_future(self._save(download)))
        return handle

    def log_console(self, message) -> None:
        location = message.location
        separator = '-' if message.text.startswith('Failed to load resource') else f'{location["lineNumber"]}:{location["columnNumber"]}'
        level = {'error': 'SEVERE', 'assert': 'SEVERE', 'warning': 'WARNING', 'debug': 'DEBUG'}.get(message.type, 'INFO')
        self._log(level, f'{location["url"]} {separator} {message.text}', 'console-api')

    def _log(self, level: str, message: str, source: str) -> None:
        self.logs.append({'level': level, 'message': message, 'source': source, 'timestamp': int(time.time() * 1000)})

    async def _save(self, download) -> None:
        if self.downloads:
            hidden = Path(self.downloads) / f'.{uuid.uuid4().hex}'
            await download.save_as(hidden)
            hidden.rename(hidden.with_name(download.suggested_filename))

    @property
    def page(self):
        if self.current not in self.pages:
            raise WebDriverError('no such window', 'no such window: target window already closed', 404)
        return self.pages[self.current]

    @property
    def scope(self):
        return self.frame or self.page.main_frame

    async def element(self, key: str):
        if key not in self.elements:
            raise WebDriverError('stale element reference', 'stale element reference: unknown element', 404)
        element = self.elements[key]
        try:
            connected = await element.evaluate('(element) => element.isConnected')
        except Error:
            connected = False
        if not connected:
            raise WebDriverError('stale element reference', 'stale element reference: stale element not found', 404)
        return element

    async def _collect(self, count: int) -> list[str]:
        keys = []
        for i in range(count):
            handle = (await self.scope.evaluate_handle('(i) => window.__webdriverElements[i]', i)).as_element()
            keys.append(uuid.uuid4().hex)
            self.elements[keys[-1]] = handle
        return keys

    async def find(self, using: str, value: str, root=None) -> list[dict]:
        if using not in {'css selector', 'tag name', 'xpath'}:  # selenium turns ids, names and classes into css
            raise WebDriverError('invalid selector', f'{using} is not implemented')
        deadline = time.time() + self.timeouts['implicit'] / 1000
        while True:
            try:
                keys = await self._collect(await self.scope.evaluate(FIND, [root, using, value]))
            except Error as error:
                if 'context was destroyed' not in str(error) and 'navigat' not in str(error):
                    raise
                keys = []
            if keys or time.time() >= deadline:
                return [{ELEMENT: key} for key in keys]
            await asyncio.sleep(0.05)

    async def execute(self, script: str, args: list, is_async: bool):
        async def unpack(value):
            if isinstance(value, dict):
                if ELEMENT in value:
                    return await self.element(value[ELEMENT])
                return {key: await unpack(item) for key, item in value.items()}
            return [await unpack(item) for item in value] if isinstance(value, list) else value

        call = self.scope.evaluate(EXECUTE, {'script': script, 'args': await unpack(args), 'isAsync': is_async})
        try:
            packed, count = await asyncio.wait_for(call, self.timeouts['script'] / 1000)
        except TimeoutError:
            raise WebDriverError('script timeout', 'script timeout', 500) from None
        except Error as error:
            text = re.sub(r'^\w+\.evaluate: (\w*Error: )?', '', error.message).split('\n')[0]
            raise WebDriverError('javascript error', f'javascript error: {text}', 500) from None
        keys = await self._collect(count)

        def insert(value):
            if isinstance(value, dict):
                return {ELEMENT: keys[value[ELEMENT]]} if ELEMENT in value else {key: insert(item) for key, item in value.items()}
            return [insert(item) for item in value] if isinstance(value, list) else value
        return insert(json.loads(packed))

    async def move(self, x: float, y: float, steps: int = 1) -> None:
        self.mouse = [x, y]
        await self.page.mouse.move(x, y, steps=steps)

    async def down(self, button: int) -> None:
        when, where, count = self.last_down
        count = count + 1 if time.time() - when < 0.5 and where == self.mouse else 1
        self.last_down = time.time(), self.mouse, count
        await self.page.mouse.down(button=BUTTONS[button], click_count=count)

    async def up(self, button: int) -> None:
        await self.page.mouse.up(button=BUTTONS[button], click_count=self.last_down[2])

    async def click(self, element) -> None:
        if self.frame:  # something in the outer page could cover it
            raise WebDriverError('unknown command', 'clicking inside of frames is not implemented')
        deadline = time.time() + self.timeouts['implicit'] / 1000
        while 'error' in (center := await element.evaluate(CENTER)):
            if time.time() >= deadline or center['error'] == 'element click intercepted':
                raise WebDriverError(center['error'], f'{center["error"]}: {center.get("by", "it has no size and location")}')
            await asyncio.sleep(0.05)
        await self.move(center['x'], center['y'])
        self.last_down = (0.0, [0.0, 0.0], 0)
        opens_tab = await element.evaluate('(element) => !!element.closest("a[target=_blank]")')
        known = len(self.pages)
        await self.down(0)
        await self.up(0)
        while opens_tab and len(self.pages) == known and time.time() < deadline + 2:
            await asyncio.sleep(0.02)

    async def type(self, element, text: str) -> None:
        if await element.evaluate('(element) => element.type === "file"'):
            await element.set_input_files(text.split('\n'))
            return
        focused = await element.evaluate('''(element) => {
          if (!element.getClientRects().length) return false;
          if (element.getRootNode().activeElement === element) return true;
          element.focus();
          try { element.setSelectionRange(element.value.length, element.value.length); } catch {}
          return element.getRootNode().activeElement === element;
        }''')
        if not focused:
            raise WebDriverError('element not interactable', 'element not interactable')
        held: list[str] = []
        for char in text:
            key = KEYS.get(char)
            if char == '\ue000':
                while held:
                    await self.page.keyboard.up(held.pop())
            elif key in MODIFIERS:
                held.append(key)
                await self.page.keyboard.down(key)
            elif key or held:
                await self.page.keyboard.press(key or char)
            else:
                await self.page.keyboard.type(char)
        while held:
            await self.page.keyboard.up(held.pop())

    async def act(self, sources: list[dict]) -> None:
        for tick in range(max(len(source['actions']) for source in sources)):
            pause = 0
            for source in sources:
                action = source['actions'][tick] if tick < len(source['actions']) else {'type': 'pause'}
                kind = action['type']
                if kind == 'pause':
                    pause = max(pause, action.get('duration') or 0)
                elif kind in {'keyDown', 'keyUp'}:
                    keyboard, key = self.page.keyboard, KEYS.get(action['value'], action['value'])
                    await (keyboard.down if kind == 'keyDown' else keyboard.up)(key)
                elif kind == 'pointerDown':
                    await self.down(action['button'])
                elif kind == 'pointerUp':
                    await self.up(action['button'])
                else:  # pointerMove or scroll
                    x, y, origin = action['x'], action['y'], action.get('origin', 'viewport')
                    if isinstance(origin, dict):
                        element = await self.element(origin[ELEMENT])
                        box = await element.evaluate('(element) => { const { x, y, width, height } = element.getBoundingClientRect(); return [x + width / 2, y + height / 2]; }')
                        x, y = x + box[0], y + box[1]
                    elif origin == 'pointer':
                        x, y = x + self.mouse[0], y + self.mouse[1]
                    if kind == 'pointerMove':
                        await self.move(x, y, steps=5)
                    else:
                        await self.move(x, y)
                        await self.page.mouse.wheel(action['deltaX'], action['deltaY'])
            await asyncio.sleep(pause / 1000)

    async def cdp(self, command: str, params: dict):
        if command == 'Storage.clearDataForOrigin':
            await self.context.clear_cookies()
            for page in list(self.pages.values()):
                if page.url.startswith('http') and '/__engine/' not in page.url:
                    await page.evaluate('() => { localStorage.clear(); sessionStorage.clear(); }')
        elif command == 'Page.addScriptToEvaluateOnNewDocument':
            await self.page.add_init_script(params['source'])
            return {'identifier': '1'}
        elif command != 'Page.bringToFront':
            raise WebDriverError('unknown command', f'{command} is not implemented')
        return {}

    async def handle(self, method: str, path: list[str], data: dict):  # pylint: disable=too-many-return-statements
        """Answer one command, whose path starts behind the session id."""
        match method, *path:
            case 'POST', 'timeouts':
                self.timeouts.update({key: value for key, value in data.items() if value is not None})
            case 'GET', 'timeouts':
                return self.timeouts
            case 'POST', 'url':
                self.frame = None
                await self.page.goto(data['url'], timeout=self.timeouts['pageLoad'])
            case 'GET', 'url':
                return self.page.url
            case 'POST', ('back' | 'forward' | 'refresh') as command:
                self.frame = None
                await {'back': self.page.go_back, 'forward': self.page.go_forward, 'refresh': self.page.reload}[command]()
            case 'GET', 'title':
                return await self.page.title()
            case 'GET', 'source':
                return await self.scope.content()
            case 'GET', 'window':
                return self.page and self.current
            case 'POST', 'window':
                if data['handle'] not in self.pages:
                    raise WebDriverError('no such window', 'no such window', 404)
                self.current, self.frame = data['handle'], None
                await self.page.bring_to_front()
            case 'DELETE', 'window':
                await self.page.close()
                return list(self.pages)
            case 'GET', 'window', 'handles':
                return list(self.pages)
            case 'POST', 'window', 'new':
                return {'handle': self.add(await self.context.new_page()), 'type': 'tab'}
            case _, 'window', 'rect':
                if method == 'POST' and data.get('width'):
                    await self.page.set_viewport_size({'width': data['width'], 'height': data['height']})
                return {'x': 0, 'y': 0, **self.page.viewport_size}
            case 'POST', 'frame':
                target = data['id']
                if target is None:
                    self.frame = None
                elif isinstance(target, dict):
                    self.frame = await (await self.element(target[ELEMENT])).content_frame()
                else:
                    self.frame = self.scope.child_frames[target]
            case 'POST', 'frame', 'parent':
                self.frame = self.scope.parent_frame
            case 'POST', 'element':
                return self._first(await self.find(**data), data)
            case 'POST', 'elements':
                return await self.find(**data)
            case 'GET', 'element', 'active':
                return await self.execute('return document.activeElement', [], False)
            case 'POST', 'element', key, 'element':
                return self._first(await self.find(**data, root=await self.element(key)), data)
            case 'POST', 'element', key, 'elements':
                return await self.find(**data, root=await self.element(key))
            case 'POST', 'element', key, 'click':
                await self.click(await self.element(key))
            case 'POST', 'element', key, 'clear':
                error = await (await self.element(key)).evaluate('''(element) => {
                  if (!element.isContentEditable && (element.disabled || element.readOnly || !("value" in element))) return "invalid element state";
                  if (!element.getClientRects().length) return "element not interactable";
                  if (!(element.isContentEditable ? element.innerHTML : element.value)) return null;
                  element.focus();
                  if (element.isContentEditable) element.innerHTML = ""; else element.value = "";
                  element.dispatchEvent(new Event("input", { bubbles: true }));
                  element.dispatchEvent(new Event("change", { bubbles: true }));
                  element.blur();
                  return null;
                }''')
                if error:
                    raise WebDriverError(error, error)
            case 'POST', 'element', key, 'value':
                await self.type(await self.element(key), data['text'])
            case 'GET', 'element', key, 'text':
                element = await self.element(key)
                return (await element.evaluate('(element) => element.getClientRects().length && getComputedStyle(element).visibility !== "hidden" ? element.innerText : ""') or '').strip()
            case 'GET', 'element', key, 'name':
                return await (await self.element(key)).evaluate('(element) => element.tagName.toLowerCase()')
            case 'GET', 'element', key, 'attribute', name:
                return await (await self.element(key)).get_attribute(name)
            case 'GET', 'element', key, 'property', name:
                return await self.execute('return arguments[0][arguments[1]]', [{ELEMENT: key}, name], False)
            case 'GET', 'element', key, 'css', name:
                value = await (await self.element(key)).evaluate('(element, name) => getComputedStyle(element).getPropertyValue(name)', name)
                return _as_rgba(value) if name.endswith('color') else value
            case 'GET', 'element', key, 'rect':
                return await (await self.element(key)).evaluate('''(element) => {
                  const { x, y, width, height } = element.getBoundingClientRect();
                  return { x: x + scrollX, y: y + scrollY, width, height };
                }''')
            case 'GET', 'element', key, 'enabled':
                return await (await self.element(key)).is_enabled()
            case 'GET', 'element', key, 'selected':
                return await (await self.element(key)).evaluate('(element) => !!(element.checked ?? element.selected)')
            case 'POST', 'execute', ('sync' | 'async') as mode:
                return await self.execute(data['script'], data['args'], mode == 'async')
            case 'POST', 'actions':
                await self.act(data['actions'])
            case 'DELETE', 'actions':
                for key in MODIFIERS:
                    await self.page.keyboard.up(key)
            case 'GET', 'screenshot':
                return base64.b64encode(await self.page.screenshot()).decode()
            case 'DELETE', 'cookie':
                await self.context.clear_cookies()
            case 'GET', 'cookie':
                return await self.context.cookies()
            case 'POST', 'se', 'log':
                logs, self.logs = self.logs, []
                return logs
            case 'POST', 'goog', 'cdp', 'execute':
                return await self.cdp(data['cmd'], data['params'])
            case _:
                raise WebDriverError('unknown command', f'{method} {"/".join(path)} is not implemented', 404)
        return None

    @staticmethod
    def _first(found: list[dict], data: dict) -> dict:
        if not found:
            raise WebDriverError('no such element', f'no such element: Unable to locate element: {json.dumps(data)}', 404)
        return found[0]


def _as_rgba(value: str) -> str:
    return re.sub(r'^rgb\((.+)\)$', r'rgba(\1, 1)', value)  # as ChromeDriver does


def serve(browser_name: str) -> int:
    """Answer WebDriver requests for this browser in background threads and return the port."""
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    sessions: dict[str, Session] = {}

    async def create(capabilities: dict) -> dict:
        wanted = capabilities['alwaysMatch']
        playwright = await async_playwright().start()
        browser = await getattr(playwright, browser_name).launch()
        # the size that Chrome's headless window of 600x600 has inside, on macOS
        context = await browser.new_context(viewport={'width': 756, 'height': 356}, color_scheme='light', accept_downloads=True)
        session = Session(browser, context, wanted.get('nicegui:downloads'))
        context.on('page', session.add)
        context.on('console', session.log_console)  # not per page, which could miss the first messages of a new tab
        session.current = session.add(await context.new_page())
        key = uuid.uuid4().hex
        sessions[key] = session
        # selenium refuses the commands of Chrome if this names another browser
        return {'sessionId': key, 'capabilities': {'browserName': 'chrome', 'browserVersion': browser.version, 'platformName': sys.platform}}

    async def answer(method: str, path: str, data: dict):
        parts = path.strip('/').split('/')
        if parts == ['session']:
            return await create(data['capabilities'])
        if parts[1] not in sessions:
            raise WebDriverError('invalid session id', 'invalid session id', 404)
        if method == 'DELETE' and len(parts) == 2:
            await sessions.pop(parts[1]).browser.close()
            return None
        return await sessions[parts[1]].handle(method, parts[2:], data)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_) -> None:
            pass

        def answer(self) -> None:
            data = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
            status = 200
            try:
                value = asyncio.run_coroutine_threadsafe(answer(self.command, self.path, data), loop).result(120)
            except WebDriverError as error:
                status, value = error.status, {'error': error.kind, 'message': str(error), 'stacktrace': ''}
            except Exception as error:  # pylint: disable=broad-exception-caught
                kind = 'timeout' if 'Timeout' in type(error).__name__ else 'unknown error'
                status, value = 500, {'error': kind, 'message': f'{self.command} {self.path}: {error}', 'stacktrace': ''}
            body = json.dumps({'value': value}).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_DELETE = answer

    server = ThreadingHTTPServer(('localhost', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]
