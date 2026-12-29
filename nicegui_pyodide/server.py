"""Run the unmodified NiceGUI server inside a browser tab.

The service worker in ``static/server/sw.js`` hands every HTTP request of the app's pages to the
engine tab, where this module feeds it to NiceGUI's real ASGI app. Nothing of NiceGUI is stubbed or
patched except what a browser cannot do: open a listening socket and start threads or processes.

``install()`` must run before ``import nicegui``. After that, a normal NiceGUI script works as it is,
including ``@ui.page``, static files, storage and ``ui.run()``.
"""
from __future__ import annotations

import asyncio
import contextvars
import sys
import types
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import unquote, urlsplit

from ._shims import _STUB_MODULES, _StubFinder, _real_importable

_STUB_ROOTS = {'watchfiles'}  # native code for auto-reload, which needs processes

_app: Any = None
_lifespan: asyncio.Task | None = None
_stop: asyncio.Event | None = None
_cookies = SimpleCookie()  # the browser neither shows cookies to a service worker nor stores the ones it answers with


def install() -> None:
    """Make ``import nicegui`` and ``ui.run()`` work in the browser."""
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

    from js import navigator  # type: ignore
    from pyodide.ffi import create_proxy  # type: ignore
    navigator.serviceWorker.addEventListener('message', create_proxy(
        lambda event: asyncio.ensure_future(_handle(event.data, event.ports[0]))))
    navigator.serviceWorker.startMessages()


def _fake_ssl() -> types.ModuleType:
    module = types.ModuleType('ssl')
    module.__getattr__ = lambda name: 0 if name.isupper() else type(name, (Exception,), {})  # type: ignore[method-assign]
    return module


def _run(server, sockets=None) -> None:  # pylint: disable=unused-argument
    """Replace ``uvicorn.Server.run``: start the app and return, the event loop is already running."""
    global _app  # pylint: disable=global-statement
    from nicegui import core
    core.app.config.socket_io_js_transports = ['polling']  # a service worker never sees WebSockets
    _app = server.config.app
    server.started = True
    asyncio.ensure_future(start())


async def start() -> None:
    """Run the app's startup, once per ``ui.run()``."""
    global _lifespan, _stop  # pylint: disable=global-statement
    if _lifespan is not None:
        return
    ready = asyncio.Event()
    _stop = asyncio.Event()

    async def send(message: dict) -> None:
        if message['type'].endswith('.failed'):
            print('NiceGUI startup failed:', message.get('message'), file=sys.stderr)
        ready.set()

    messages = iter(['lifespan.startup', 'lifespan.shutdown'])

    async def receive() -> dict:
        message = next(messages)
        if message == 'lifespan.shutdown':
            await _stop.wait()
        return {'type': message}

    _lifespan = asyncio.ensure_future(_app({'type': 'lifespan', 'asgi': {'version': '3.0'}, 'state': {}}, receive, send))
    await ready.wait()


async def stop() -> None:
    """Run the app's shutdown, after which ``ui.run()`` can start another one."""
    global _app, _lifespan  # pylint: disable=global-statement
    if _lifespan is not None and _stop is not None:
        _stop.set()
        await _lifespan
    _app = _lifespan = None


async def _handle(request: Any, port: Any) -> None:
    from js import Object  # type: ignore
    from pyodide.ffi import create_proxy, to_js  # type: ignore

    def post(message: dict) -> None:
        port.postMessage(to_js(message, dict_converter=Object.fromEntries))

    if _app is None:
        post({'status': 503, 'headers': []})
        post({'end': True})
        return
    await start()

    url = urlsplit(request.url)
    headers = [(str(name).lower(), str(value)) for name, value in request.headers.to_py()]
    body = request.body.to_bytes() if request.body else b''
    headers += [('host', url.netloc), ('content-length', str(len(body)))]  # which a service worker cannot see
    if _cookies:
        headers.append(('cookie', '; '.join(f'{name}={morsel.coded_value}' for name, morsel in _cookies.items())))
    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'http_version': '1.1',
        'method': request.method, 'scheme': url.scheme, 'server': (url.hostname, url.port or 80), 'client': ('127.0.0.1', 0),
        'path': unquote(url.path), 'raw_path': url.path.encode(), 'query_string': url.query.encode(), 'root_path': '',
        'headers': [(name.encode('latin-1'), value.encode('latin-1')) for name, value in headers], 'state': {},
    }
    incoming: asyncio.Queue = asyncio.Queue()
    incoming.put_nowait({'type': 'http.request', 'body': body, 'more_body': False})
    on_disconnect = create_proxy(lambda _: incoming.put_nowait({'type': 'http.disconnect'}))
    port.onmessage = on_disconnect
    started = False

    async def send(message: dict) -> None:
        nonlocal started
        if message['type'] == 'http.response.start':
            started = True
            pairs = [(name.decode('latin-1'), value.decode('latin-1')) for name, value in message.get('headers', [])]
            for name, value in pairs:
                if name.lower() == 'set-cookie':
                    _store_cookie(value)
            post({'status': message['status'], 'headers': pairs})
        elif message['type'] == 'http.response.body' and message.get('body'):
            post({'chunk': message['body']})

    try:
        await _app(scope, incoming.get, send)
    except Exception:  # pylint: disable=broad-exception-caught  # as uvicorn does
        import logging
        logging.getLogger('uvicorn.error').exception('Exception in ASGI application')
        if not started:
            post({'status': 500, 'headers': [('content-type', 'text/plain')]})
            post({'chunk': b'Internal Server Error'})
    finally:
        post({'end': True})
        port.onmessage = None
        on_disconnect.destroy()


def _store_cookie(header: str) -> None:
    for name, morsel in SimpleCookie(header).items():
        if morsel['max-age'] == '0' or morsel['expires'].startswith('Thu, 01 Jan 1970'):
            _cookies.pop(name, None)
        else:
            _cookies[name] = morsel.value
