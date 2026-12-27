import asyncio
import json
import socket
import ssl
from urllib.error import URLError, HTTPError
import pytest
from aiohttp.test_utils import TestClient, TestServer

from tracker.config import AppConfig
from tracker.mobile_assets import FetchResponse, MobileAssetManager
from tracker.progress_store import ProgressStore
from tracker.server import create_app
from tracker.state_machine import NavStateMachine

HTML = b'<!doctype html><html><head><title>Gucia</title></head><body><div id="map"></div><script src="./assets/vendor/leaflet/leaflet.js?v=1"></script><script src="./data.js?v=1"></script><script src="./main.js?v=1"></script></body></html>'
DATA = b'const markersData = [{"id":"BC0901","categoryId":"chest","itemId":"chest_white","pos":[100,100]}];'
BAD_PAGES = [
    b'<html><body>Maintenance</body></html>',
    HTML[:HTML.index(b'</body>')],
    b'<html><body><!-- <div id="map"></div><script src="main.js"></script> --></body></html>',
    HTML.replace(b'id="map"', b'id="wrong"'),
    HTML.replace(b'./data.js?v=1', b'./bad.js'),
    b'',
    b'\xff\xfe',
]

@pytest.mark.parametrize("bad", BAD_PAGES)
def test_cold_invalid_homepage_not_cached_and_reloads(tmp_path, bad):
    body = bad
    seen = []
    def fetch(url, etag):
        seen.append(etag)
        return FetchResponse(200, body, '"current"')
    mgr = MobileAssetManager(tmp_path, fetcher=fetch)
    assert mgr.get_or_fetch_gucia_file("index.html") is None
    assert not mgr.get_asset_path("index.html").exists()
    body = HTML
    assert mgr.get_or_fetch_gucia_file("index.html").read_bytes() == HTML
    assert seen == [None, None]

@pytest.mark.parametrize("bad", BAD_PAGES)
def test_warm_refresh_preserves_valid_homepage_etag_and_assets(tmp_path, bad):
    body = HTML
    seen = []
    def fetch(url, etag):
        seen.append(etag)
        return FetchResponse(200, body, '"good"' if body == HTML else '"bad"')
    mgr = MobileAssetManager(tmp_path, fetcher=fetch)
    path = mgr.get_or_fetch_gucia_file("index.html")
    script = mgr.gucia_dir / "main.js"
    script.write_bytes(b"valid script")
    body = bad
    assert mgr.refresh_gucia_site_index() == []
    assert path.read_bytes() == HTML
    assert script.read_bytes() == b"valid script"
    assert mgr.get_etag("gucia:index.html") == '"good"'

def test_bad_existing_cache_ignores_invalid_etag_and_repairs(tmp_path):
    body = HTML
    seen = []
    def fetch(url, etag):
        seen.append(etag)
        return FetchResponse(200, body, '"good"')
    mgr = MobileAssetManager(tmp_path, fetcher=fetch)
    path = mgr.get_or_fetch_gucia_file("index.html")
    path.write_bytes(BAD_PAGES[0])
    assert mgr.get_or_fetch_gucia_file("index.html").read_bytes() == HTML
    assert seen == [None, None]

@pytest.mark.parametrize("error,code", [
    (URLError(socket.gaierror(11001, "private.example")), "DNS"),
    (URLError(ssl.SSLCertVerificationError("private-secret")), "TLS"),
    (TimeoutError("private-secret"), "TIMEOUT"),
    (HTTPError("https://secret:password@example.invalid/", 407, "private-secret", {}, None), "HTTP_407"),
    (HTTPError("https://example.invalid/", 503, "private-secret", {}, None), "HTTP_503"),
    (URLError("Tunnel connection failed: 407 Proxy Authentication Required"), "PROXY"),
    (URLError("private-secret"), "NETWORK"),
])
@pytest.mark.asyncio
async def test_homepage_failure_diagnostic_and_retry(tmp_path, error, code):
    online = False
    prog = tmp_path / "progress.json"
    prog.write_text(json.dumps({"__idScheme":"region-blocks-v1","collected":["BC0901"],"notes":{"BC0901":"sentinel"},"updated_at":1}))
    before = prog.read_bytes()
    def fetch(url, etag):
        if url.endswith("/"):
            if not online: raise error
            return FetchResponse(200, HTML)
        return FetchResponse(200, DATA)
    mgr = MobileAssetManager(tmp_path, fetcher=fetch)
    app = create_app(NavStateMachine(AppConfig(), object(), object()), progress_store=ProgressStore(prog), asset_manager=mgr, loopback_checker=lambda _:True)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/gucia/")
        msg = await r.text()
        assert r.status == 503
        assert code in msg
        assert "private-secret" not in msg and "password" not in msg and "private.example" not in msg
        assert r.headers["Cache-Control"] == "no-cache"
        online = True
        r = await client.get("/gucia/")
        assert r.status == 200
        assert 'id="map"' in await r.text()
        assert prog.read_bytes() == before

def test_cold_304_not_accepted(tmp_path):
    mgr = MobileAssetManager(tmp_path, fetcher=lambda u,e: FetchResponse(304,b''))
    assert mgr.get_or_fetch_gucia_file("index.html") is None
    assert not mgr.get_asset_path("index.html").exists()



def test_valid_homepage_warm_304_and_network_failure_preserve_bytes(tmp_path):
    mode = "ok"
    seen = []
    def fetch(url, etag):
        seen.append(etag)
        if mode == "304":
            return FetchResponse(304,b'','"good"')
        if mode == "offline":
            raise URLError(socket.gaierror(11001,"confidential"))
        return FetchResponse(200,HTML,'"good"')
    mgr = MobileAssetManager(tmp_path,fetcher=fetch)
    path = mgr.get_or_fetch_gucia_file("index.html")
    mode = "304"
    assert mgr.refresh_gucia_site_index() == []
    assert path.read_bytes() == HTML
    assert mgr.get_homepage_error() is None
    mode = "offline"
    assert mgr.refresh_gucia_site_index() == []
    assert path.read_bytes() == HTML
    assert mgr.get_homepage_error() == "DNS"
    assert mgr.get_or_fetch_gucia_file("index.html").read_bytes() == HTML
    assert seen == [None, '"good"', '"good"']

def test_homepage_revalidation_accepts_valid_change_with_updated_dependencies(tmp_path):
    body = HTML
    def fetch(url,etag):
        if url.endswith("/"):
            return FetchResponse(200,body)
        if "data.js" in url:
            return FetchResponse(200,DATA)
        return FetchResponse(200,b"window.mapReady=2;")
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    path=mgr.get_or_fetch_gucia_file("index.html")
    old=mgr.gucia_dir/"main.js"
    old.write_bytes(b"old")
    body=HTML.replace(b"main.js?v=1",b"main.js?v=2")
    assert mgr.refresh_gucia_site_index()==["index.html"]
    assert path.read_bytes()==body
    assert old.read_bytes()==b"window.mapReady=2;"


def test_homepage_200_with_external_critical_script_is_rejected(tmp_path):
    bad=HTML.replace(b'./main.js?v=1',b'https://example.invalid/main.js')
    mgr=MobileAssetManager(tmp_path,fetcher=lambda u,e:FetchResponse(200,bad))
    assert mgr.get_or_fetch_gucia_file("index.html") is None
    assert mgr.get_homepage_error()=="INVALID_HOMEPAGE"

def test_homepage_rejects_304_when_cached_copy_is_invalid(tmp_path):
    payload=HTML
    def fetch(u,e):
        return FetchResponse(200,payload,'"ok"') if payload else FetchResponse(304,b'')
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    path=mgr.get_or_fetch_gucia_file("index.html")
    path.write_bytes(BAD_PAGES[0])
    payload=b''
    assert mgr.get_or_fetch_gucia_file("index.html") is None
    assert mgr.get_homepage_error()=="HTTP_304"
