"""What NiceGUI's own tests do not cover, because it only goes wrong without a real server."""
import httpx2
from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from nicegui import app, ui
from nicegui.testing import Screen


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


def test_broken_stream_is_not_complete(screen: Screen):
    ui.page('/')(lambda: ui.label('Hello'))

    @app.get('/broken')
    def broken():
        async def chunks():
            yield 'first'
            raise RuntimeError('planted')
        return StreamingResponse(chunks())

    screen.open('/')
    assert fetch_text(screen, '/broken') == 'failed'
    screen.caplog.clear()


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
