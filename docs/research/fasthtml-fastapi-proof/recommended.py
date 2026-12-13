"""Recommended wiring (Option A'): FastAPI is the outer ASGI app and owns lifespan, OpenAPI and the
single SessionMiddleware; FastHTML is mounted at "/" LAST and serves HTML + the htmx websocket.
Run:  uvicorn recommended:app --port 8765     (one worker!)"""
from __future__ import annotations
import asyncio, contextlib, os
from pathlib import Path

# Explicit imports: never `from fasthtml.common import *` next to FastAPI (APIRouter/Request/... clash).
from fastapi import APIRouter, FastAPI, Request
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles
from fasthtml.common import FastHTML, Beforeware, Button, Div, Input, Link, Main, Script, Span, Title

HERE = Path(__file__).parent
SECRET = os.environ.get('AS_SECRET', 'dev-only-secret')
COUNTERS = {'lifespan_starts': 0, 'ticks': 0}

# ---------------- service layer (no web imports needed) ----------------
class Hub:
    "Registry of connected websocket `send` callables + broadcast."
    def __init__(self): self.clients: set = set()
    async def broadcast(self, ft):
        dead = []
        for send in list(self.clients):
            try: await send(ft)
            except Exception: dead.append(send)
        for d in dead: self.clients.discard(d)

class Devices:
    "Stand-in for QLC+/X32 drivers: owns state + background tasks; started once by lifespan."
    def __init__(self, hub: Hub): self.hub, self.volume, self._tasks = hub, 50, []
    async def start(self): self._tasks.append(asyncio.create_task(self._poll()))
    async def stop(self):
        for t in self._tasks: t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
    async def _poll(self):                       # e.g. X32 /xremote keep-alive + meter polling
        while True:
            await asyncio.sleep(0.2); COUNTERS['ticks'] += 1
            await self.hub.broadcast(Span(f"tick {COUNTERS['ticks']}", id='tick'))
    async def set_volume(self, v: int):
        self.volume = max(0, min(100, v))
        await self.hub.broadcast(volume_widget(self.volume))   # every panel updates live

@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    COUNTERS['lifespan_starts'] += 1; print('LIFESPAN START pid', os.getpid(), flush=True)
    hub = Hub(); devices = Devices(hub); await devices.start()
    try: yield {'hub': hub, 'devices': devices}   # lifespan *state* -> request.state / websocket.state
    finally: await devices.stop()

# ---------------- JSON API (FastAPI) ----------------
class VolumeIn(BaseModel): value: int
api_v1 = APIRouter(prefix='/api/v1', tags=['v1'])

@api_v1.get('/status')
async def status(request: Request):
    return {'volume': request.state.devices.volume, 'lifespan_starts': COUNTERS['lifespan_starts'],
            'session_user': request.session.get('user')}

@api_v1.post('/volume')
async def set_volume(body: VolumeIn, request: Request):
    await request.state.devices.set_volume(body.value); return {'volume': request.state.devices.volume}

# ---------------- HTML UI (FastHTML) ----------------
def volume_widget(v: int):
    return Div(Input(type='range', min=0, max=100, value=v, name='value', id='vol-slider',
                     hx_post='/ui/volume', hx_trigger='input changed throttle:120ms', hx_swap='none'),
               Span(f'{v}%', cls='readout'), id='volume')

def create_ui() -> FastHTML:
    def require_user(req, sess):
        if not sess.get('user'): return Div('login required', id='denied')
    ui = FastHTML(
        secret_key=SECRET,          # pass it even with sess_cls=None, else FastHTML writes ./.sesskey
        sess_cls=None,              # the outer FastAPI SessionMiddleware already fills scope['session']
        default_hdrs=False,         # no CDN scripts: kiosks may be offline -> vendor htmx locally
        hdrs=[Script(src='/static/vendor/htmx.min.js'), Script(src='/static/vendor/htmx-ext-ws.js'),
              Link(rel='stylesheet', href='/static/app.css')],
        canonical=False, title='Control Panel',
        before=Beforeware(require_user, skip=[r'/', r'/panel', r'/ui/volume', r'/login', r'/ws']))

    @ui.route('/panel', methods=['get'])
    def panel(req, htmlkw):
        htmlkw['data-theme'] = 'dark'           # kiosk pages default to dark
        return Title('Gym Panel'), Main(
            Div(hx_ext='ws', ws_connect='/ws')(Span(id='tick'), volume_widget(req.state.devices.volume)))

    @ui.route('/ui/volume', methods=['post'])
    async def ui_volume(req, value: int): await req.state.devices.set_volume(value)  # broadcast does the UI

    @ui.route('/login', methods=['get'])
    def login(sess): sess['user'] = 'admin'; return 'logged in'

    @ui.route('/admin', methods=['get'])
    def admin(): return Title('Admin'), Main('admin page')   # follows system theme (no data-theme)

    async def on_conn(ws, send): ws.state.hub.clients.add(send)
    async def on_disconn(ws, send): ws.state.hub.clients.discard(send)
    @ui.ws('/ws', conn=on_conn, disconn=on_disconn)
    async def ws(msg: str = '', send=None): pass
    return ui

def create_app() -> FastAPI:
    app = FastAPI(title='Control API', version='0.1.0', lifespan=lifespan,
                  docs_url='/api/docs', openapi_url='/api/openapi.json', redoc_url=None)
    app.add_middleware(SessionMiddleware, secret_key=SECRET, session_cookie='as_session', same_site='lax')
    app.include_router(api_v1)
    app.mount('/static', StaticFiles(directory=HERE / 'static'), name='static')
    app.mount('/', create_ui(), name='ui')       # MUST be the last route
    return app

app = create_app()
