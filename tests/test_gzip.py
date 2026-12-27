"""Big pages are compressed when the browser asks for it."""
from fastapi.testclient import TestClient

from app.main import app


def test_large_response_is_gzipped():
    r = TestClient(app).get('/static/style.css', headers={'Accept-Encoding': 'gzip'})
    assert r.status_code == 200
    assert r.headers.get('content-encoding') == 'gzip'
    assert 'body' in r.text          # still decodes to the stylesheet


def test_client_without_gzip_gets_plain_text():
    r = TestClient(app).get('/static/style.css', headers={'Accept-Encoding': 'identity'})
    assert r.status_code == 200 and 'content-encoding' not in r.headers
