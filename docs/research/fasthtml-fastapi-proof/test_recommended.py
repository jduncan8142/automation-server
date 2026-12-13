from starlette.testclient import TestClient
import recommended

def test_end_to_end():
    with TestClient(recommended.create_app()) as c:          # `with` => lifespan runs exactly once
        assert '<html data-theme="dark">' in c.get('/panel').text
        assert c.get('/api/v1/status').json()['volume'] == 50
        with c.websocket_connect('/ws') as ws:
            assert 'tick' in ws.receive_text()
            assert c.post('/api/v1/volume', json={'value': 30}).json() == {'volume': 30}
            msgs = [ws.receive_text() for _ in range(3)]
            assert any('value="30"' in m for m in msgs)
        assert c.get('/api/v1/nope').status_code == 404
        print('\n404 body for unknown /api path:', repr(c.get('/api/v1/nope').text))
