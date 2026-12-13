"""Drive the recommended app over real HTTP/WebSocket (uvicorn) -- or via TestClient with --testclient."""
import json, sys, time, asyncio
import httpx, websockets
BASE = 'http://127.0.0.1:8765'

async def main():
    async with httpx.AsyncClient(base_url=BASE) as c:
        r = await c.get('/panel'); print('GET /panel', r.status_code, '<html data-theme="dark">' in r.text, '| ws-connect' , 'ws-connect="/ws"' in r.text)
        r = await c.get('/admin'); print('GET /admin (no session)', r.status_code, r.text.strip()[-60:].replace('\n',' '))
        await c.get('/login'); r = await c.get('/admin'); print('GET /admin (session)', r.status_code, 'admin page' in r.text)
        r = await c.get('/api/v1/status'); print('GET /api/v1/status', r.json())
        r = await c.get('/api/openapi.json'); print('OpenAPI paths', list(r.json()['paths']))
        r = await c.get('/api/docs'); print('Swagger UI', r.status_code)
        r = await c.get('/static/app.css'); print('static', r.status_code, r.text.strip())
        async with websockets.connect(BASE.replace('http', 'ws') + '/ws') as ws:
            first = await asyncio.wait_for(ws.recv(), 2); print('ws recv (background tick):', first.strip())
            r = await c.post('/api/v1/volume', json={'value': 72}); print('POST /api/v1/volume', r.json())
            for _ in range(5):
                m = await asyncio.wait_for(ws.recv(), 2)
                if 'volume' in m: print('ws recv (API-triggered broadcast):', ' '.join(m.split())[:140]); break
        r = await c.get('/api/v1/status'); print('lifespan_starts after all requests:', r.json()['lifespan_starts'])
asyncio.run(main())
