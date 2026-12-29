"""What NiceGUI's own tests do not cover, because it only goes wrong without a real server."""
import asyncio

import httpx2
import pytest
from fastapi import BackgroundTasks, Request, Response
from fastapi.responses import StreamingResponse

from nicegui import app, ui
from nicegui.testing import Screen
from nicegui_pyodide import server


def fetch_text(screen: Screen, path: str) -> str:
    return screen.selenium.execute_async_script('''
        const [path, done] = arguments;
        fetch(path).then((response) => response.text()).then(done, () => done("failed"));
    ''', path)


def test_unknown_status_code(screen: Screen):
    @app.get('/odd')
    def odd():
        return Response('odd', status_code=599)

    screen.start_server()
    assert httpx2.get(f'{screen.url}/odd', timeout=3).status_code == 599


def test_cookie_path(screen: Screen):
    ui.page('/')(lambda: ui.label('Hello'))

    @app.get('/set')
    def set_cookies():
        response = Response()
        response.set_cookie('everywhere', '1')
        response.set_cookie('admin', '1', path='/admin')
        return response

    @app.get('/names')
    @app.get('/admin/names')
    @app.get('/administrator/names')
    def names(request: Request):
        return Response(' '.join(sorted(request.cookies)))

    screen.open('/')
    fetch_text(screen, '/set')
    assert fetch_text(screen, '/names') == 'everywhere'
    assert fetch_text(screen, '/admin/names') == 'admin everywhere'
    assert fetch_text(screen, '/administrator/names') == 'everywhere'


def test_background_task_does_not_hold_the_response(screen: Screen):
    ui.page('/')(lambda: ui.label('Hello'))

    @app.get('/task')
    def task(background_tasks: BackgroundTasks):
        background_tasks.add_task(asyncio.sleep, 20)
        return 'done'

    screen.open('/')
    assert fetch_text(screen, '/task') == '"done"'  # selenium gives up before the task ends


def test_page_from_the_back_button_is_alive(screen: Screen):
    ui.page('/other')(lambda: ui.label('Other'))

    @ui.page('/')
    def page():
        ui.button('Hello', on_click=lambda: ui.label('Clicked'))

    screen.open('/')
    screen.selenium.execute_script('location.href = "/other"')
    screen.should_contain('Other')
    screen.wait(1)
    screen.selenium.back()
    screen.click('Hello')
    screen.should_contain('Clicked')


def test_closed_page_is_noticed_at_once(screen: Screen):
    disconnects: list[str] = []

    @ui.page('/')
    def page():
        ui.label('Hello')
        ui.context.client.on_disconnect(lambda: disconnects.append('disconnect'))

    screen.ui_run_kwargs['reconnect_timeout'] = 60  # so socket.io's own ping timeout cannot be what notices it
    screen.open('/')
    screen.should_contain('Hello')
    screen.close()
    screen.wait_for(lambda: bool(disconnects))


def test_expired_cookies(screen: Screen):
    ui.page('/')(lambda: ui.label('Hello'))

    @app.get('/set')
    def set_cookies():
        response = Response()
        response.set_cookie('kept', '1', max_age=60)
        response.set_cookie('short', '1', max_age=1)
        response.set_cookie('past', '1', expires='Wed, 01 Jan 2020 00:00:00 GMT')
        response.set_cookie('odd', '1', expires='soon')
        return response

    @app.get('/names')
    def names(request: Request):
        return Response(' '.join(sorted(request.cookies)))

    screen.open('/')
    fetch_text(screen, '/set')
    screen.wait(1.1)
    assert fetch_text(screen, '/names') == 'kept odd'


def test_stream_ends_with_its_reader(screen: Screen):
    ui.page('/')(lambda: ui.label('Hello'))
    count = 0

    @app.get('/endless')
    def endless():
        async def chunks():
            nonlocal count
            while True:
                count += 1
                yield 'x'
                await asyncio.sleep(0.01)
        return StreamingResponse(chunks())

    screen.open('/')
    screen.selenium.execute_script(
        'fetch("/endless").then(async (r) => { const reader = r.body.getReader(); await reader.read(); reader.cancel(); })')
    screen.wait(1)
    seen = count
    assert seen > 0
    screen.wait(0.5)
    assert count == seen


def test_own_request_does_not_hide_the_error_of_a_page(screen: Screen):
    ui.page('/')(lambda: ui.label('Hello'))
    screen.open('/')
    assert httpx2.get(f'{screen.url}/missing').status_code == 404
    fetch_text(screen, '/missing')
    screen.wait(0.5)
    assert len([entry for entry in screen.selenium.get_log('browser') if '/missing' in entry['message']]) == 1


@pytest.mark.parametrize('outcome', ['complete', 'failed'])
async def test_every_start_waits_for_the_startup(monkeypatch, outcome: str):
    started = False

    async def slow_app(scope, receive, send):
        nonlocal started
        await receive()
        await asyncio.sleep(0.2)
        started = True
        await send({'type': f'lifespan.startup.{outcome}'})

    monkeypatch.setattr(server, '_app', slow_app)
    first = asyncio.ensure_future(server.start())
    await asyncio.sleep(0.05)
    result, = await asyncio.gather(server.start(), return_exceptions=True)
    assert started
    assert isinstance(result, RuntimeError) == (outcome == 'failed')
    await asyncio.gather(first, return_exceptions=True)
    await server.stop()
