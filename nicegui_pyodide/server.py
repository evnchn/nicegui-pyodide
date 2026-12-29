"""Run the unmodified NiceGUI server inside a browser tab.

The service worker in ``static/server/sw.js`` hands every HTTP request of the app's pages to the
engine tab, where this module feeds it to NiceGUI's real ASGI app. Only what a browser cannot do is
replaced: listening on a socket and starting threads or processes.

``install()`` must run before ``import nicegui``. After that, a normal NiceGUI script works as it is,
including ``@ui.page``, static files, storage and ``ui.run()``.
"""
from __future__ import annotations

import asyncio
import contextvars
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from http.client import responses
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from ._shims import _STUB_MODULES, _StubFinder, _real_importable

_STUB_ROOTS = {'watchfiles'}  # native code for auto-reload, which needs processes

_PAGE_SCRIPT = b'''<script>
// Without a WebSocket, Chrome may keep a page for the back button, but its connection to the server is gone.
addEventListener("pageshow", (event) => event.persisted && location.reload());
// Chrome loads the target of <a download> from the network, past the service worker, so fetch it and save the result.
addEventListener("click", async (event) => {
  const link = event.target.closest?.("a[download]");
  if (!link || link.origin !== location.origin || link.protocol === "blob:") return;
  event.preventDefault();
  const name = link.download || new URL(link.href).pathname.split("/").pop();
  const response = await fetch(link.href);
  if (!response.ok) return;
  const copy = document.createElement("a");
  copy.href = URL.createObjectURL(await response.blob());
  copy.download = name;
  copy.click();
  setTimeout(() => URL.revokeObjectURL(copy.href), 60_000);
}, true);
</script>'''

# Only one tab can hold these locks, and they are free again when it is closed. The name of the second one tells
# the service worker which tab that is. It has to provide this id, because a lock's clientId is a different one in Chrome.
_CLAIM = '''async () => {
  const lock = (name) => new Promise((resolve) => navigator.locks.request(name, { ifAvailable: true }, (lock) => {
    resolve(lock !== null);
    return lock && new Promise(() => {});
  }));
  if (!(await lock("nicegui-engine"))) return false;
  const { port1, port2 } = new MessageChannel();
  const id = new Promise((resolve) => (port1.onmessage = ({ data }) => resolve(data)));
  (await navigator.serviceWorker.ready).active.postMessage("id", [port2]);
  return lock(`nicegui-engine ${await id}`);
}'''

_app: Any = None
_claim: asyncio.Task | None = None
_ready: asyncio.Future | None = None
_lifespan: asyncio.Task | None = None
_stop: asyncio.Event | None = None
_cookies: dict[tuple[str, str], tuple[str, float]] = {}  # value and expiry by name and path; the browser neither shows cookies to a service worker nor stores the ones it answers with


def install() -> None:
    """Make ``import nicegui`` and ``ui.run()`` work in the browser."""
    global _claim  # pylint: disable=global-statement
    roots = {name for name in _STUB_ROOTS if not _real_importable(name)}
    modules = {name for name in _STUB_MODULES if not _real_importable(name)}
    sys.meta_path.insert(0, _StubFinder(roots, modules))
    if not _real_importable('ssl'):
        sys.modules['ssl'] = _fake_ssl()

    import anyio.to_thread
    import uvicorn

    async def run_inline(func, *args, **_) -> Any:
        return contextvars.copy_context().run(func, *args)
    anyio.to_thread.run_sync = run_inline  # type: ignore[assignment]

    uvicorn.Server.run = _run  # type: ignore[method-assign]
    uvicorn.Config.should_reload = False  # type: ignore[assignment, misc]  # it would start a process

    from nicegui import helpers
    helpers.schedule_browser = lambda *_, **__: None  # type: ignore[assignment, return-value]  # it would start a thread

    from js import navigator  # type: ignore
    from pyodide.ffi import create_proxy  # type: ignore
    navigator.serviceWorker.addEventListener('message', create_proxy(
        lambda event: asyncio.ensure_future(_handle(event.data, event.ports[0]))))
    navigator.serviceWorker.startMessages()
    _claim = asyncio.ensure_future(_claim_origin())


async def _claim_origin() -> None:
    from js import location  # type: ignore
    from pyodide.code import run_js  # type: ignore
    if not await run_js(_CLAIM)():
        location.replace(wanted_path())  # another tab already runs the server, so this one only shows the page
        await asyncio.Event().wait()


def wanted_path() -> str:
    """Return the path the user asked for before the service worker sent them to the engine."""
    from js import location  # type: ignore
    path = unquote(location.search[1:])
    return path if path.startswith('/') and not path.startswith('//') else '/'


def _fake_ssl() -> types.ModuleType:
    module = types.ModuleType('ssl')
    module.__getattr__ = lambda name: 0 if name.isupper() else type(name, (Exception,), {})  # type: ignore[method-assign]
    return module


def _run(server, sockets=None) -> None:  # pylint: disable=unused-argument
    """Replace ``uvicorn.Server.run``: start the app and return, the event loop is already running."""
    global _app  # pylint: disable=global-statement
    from nicegui import core
    from nicegui import run as nicegui_run
    core.app.config.reload = False
    nicegui_run._create_process_pool = ThreadPoolExecutor  # type: ignore  # never starts a thread, Pyodide's event loop runs all inline
    core.app.config.socket_io_js_transports = ['polling']  # a service worker never sees WebSockets
    _app = core.app  # not server.config.app, which is an import string if ui.run(reload=True)
    server.started = True

    async def serve() -> None:
        await start()
        lifespan = _lifespan
        while _lifespan is lifespan:
            if server.should_exit:  # set by app.shutdown()
                await stop()
            await asyncio.sleep(0.1)
    asyncio.ensure_future(serve())


async def start() -> None:
    """Run the app's startup, once per ``ui.run()``."""
    global _lifespan, _ready, _stop  # pylint: disable=global-statement
    if _claim is not None:
        await _claim
    if _lifespan is not None and _ready is not None:
        await asyncio.shield(_ready)
        return
    ready = _ready = asyncio.get_running_loop().create_future()
    _stop = asyncio.Event()

    async def send(message: dict) -> None:
        if message['type'].endswith('.failed'):
            print('NiceGUI failed:', message.get('message'), file=sys.stderr)
        if ready.done():
            return
        if message['type'] == 'lifespan.startup.failed':
            ready.set_exception(RuntimeError('NiceGUI failed to start'))
        else:
            ready.set_result(None)

    messages = iter(['lifespan.startup', 'lifespan.shutdown'])

    async def receive() -> dict:
        message = next(messages)
        if message == 'lifespan.shutdown':
            await _stop.wait()
        return {'type': message}

    _lifespan = asyncio.ensure_future(_app({'type': 'lifespan', 'asgi': {'version': '3.0'}, 'state': {}}, receive, send))
    await asyncio.shield(ready)


async def stop() -> None:
    """Run the app's shutdown, after which ``ui.run()`` can start another one."""
    global _app, _lifespan  # pylint: disable=global-statement
    lifespan = _lifespan
    if lifespan is None or _stop is None:
        return
    _stop.set()
    await asyncio.wait([lifespan])  # does not raise if the startup failed
    if _lifespan is lifespan:  # otherwise a concurrent call was faster
        _app = _lifespan = None


async def _handle(request: Any, port: Any) -> None:
    from js import Object  # type: ignore
    from nicegui import core
    from pyodide.ffi import create_proxy, to_js  # type: ignore

    def post(message: dict) -> None:
        port.postMessage(to_js(message, dict_converter=Object.fromEntries))

    if _app is None:
        post({'status': 503, 'headers': []})
        post({'end': True})
        return

    url = urlsplit(request.url)
    headers = [(str(name).lower(), str(value)) for name, value in request.headers.to_py()]
    body = request.body.to_bytes() if request.body else b''
    headers += [('host', url.netloc), ('content-length', str(len(body)))]  # which a service worker cannot see
    if not request.fromEngine:  # Python's own HTTP clients are not the user's browser
        cookies = [f'{name}={value}' for (name, path), (value, expires) in _cookies.items()
                   if expires > time.time() and f'{url.path}/'.startswith(f'{path.rstrip("/")}/')]
        if cookies:
            headers.append(('cookie', '; '.join(cookies)))
    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'}, 'http_version': '1.1',
        'method': request.method, 'scheme': url.scheme, 'server': (url.hostname, url.port or 80), 'client': ('127.0.0.1', 0),
        'path': unquote(url.path), 'raw_path': url.path.encode(), 'query_string': url.query.encode(), 'root_path': '',
        'headers': [(name.encode('latin-1'), value.encode('latin-1')) for name, value in headers], 'state': {},
    }
    incoming: asyncio.Queue = asyncio.Queue()
    incoming.put_nowait({'type': 'http.request', 'body': body, 'more_body': False})

    async def receive() -> dict:
        message = await incoming.get()
        if message['type'] == 'http.disconnect':
            incoming.put_nowait(message)  # for everybody else who asks
        return message

    @create_proxy
    def on_disconnect(_) -> None:
        incoming.put_nowait({'type': 'http.disconnect'})
        query = parse_qs(url.query)
        if request.method == 'GET' and query.get('transport') == ['polling'] and 'sid' in query:
            # the page is gone; a closed WebSocket would tell the server at once, an abandoned poll does not
            asyncio.ensure_future(core.sio.eio.disconnect(query['sid'][0]))
    port.onmessage = on_disconnect
    started = completed = False
    is_page = False

    async def send(message: dict) -> None:
        nonlocal started, completed, is_page
        if message['type'] == 'http.response.start':
            started = True
            pairs = [(name.decode('latin-1'), value.decode('latin-1')) for name, value in message.get('headers', [])]
            for name, value in pairs:
                if name.lower() == 'set-cookie' and not request.fromEngine:
                    _store_cookie(value)
            is_page = request.navigate and dict(pairs).get('content-type', '').startswith('text/html')
            post({'status': message['status'], 'statusText': responses.get(message['status'], ''), 'headers': pairs})
        elif message['type'] == 'http.response.body':
            if message.get('body'):
                post({'chunk': message['body']})
            if not message.get('more_body'):
                if is_page:
                    post({'chunk': _PAGE_SCRIPT})
                post({'end': True})
                completed = True

    try:
        await start()
        await _app(scope, receive, send)
    except Exception:  # pylint: disable=broad-exception-caught  # as uvicorn does
        import logging
        logging.getLogger('uvicorn.error').exception('Exception in ASGI application')
        if not started:
            post({'status': 500, 'headers': [('content-type', 'text/plain')]})
            post({'chunk': b'Internal Server Error'})
        if not completed:
            post({'end': True})
    finally:
        port.onmessage = None
        on_disconnect.destroy()


def _store_cookie(header: str) -> None:
    for name, morsel in SimpleCookie(header).items():
        expires = float('inf')
        try:
            if morsel['max-age']:
                expires = time.time() + int(morsel['max-age'])
            elif morsel['expires']:
                expires = parsedate_to_datetime(morsel['expires']).timestamp()
        except ValueError:
            pass  # browsers ignore such an attribute, too
        _cookies[name, morsel['path'] or '/'] = morsel.coded_value, expires
