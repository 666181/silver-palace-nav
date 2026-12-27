import pytest
from urllib.error import URLError
from tracker.mobile_assets import MobileAssetManager, FetchResponse
HTML = b'<html><head><link rel="stylesheet" href="style.css?v=1"></head><body><div id="map"></div><script src="assets/vendor/leaflet/leaflet.js"></script><script src="data.js?v=1"></script><script src="main.js?v=1"></script></body></html>'
DATA = b'const markersData = [{"id":"BC0901","categoryId":"chest","itemId":"chest_white","pos":[100,100]}];'
DATA2 = DATA.replace(b"BC0901", b"BC0902")
PORTAL = b"<html><body>Login portal</body></html>"
@pytest.mark.parametrize("bad_name,bad", [
    ("main.js", URLError("offline")), ("main.js", PORTAL),
    ("style.css", PORTAL), ("data.js", PORTAL),
    ("assets/vendor/leaflet/leaflet.js", FetchResponse(404,b"")),
])
def test_partial_update_keeps_entire_working_site(tmp_path,bad_name,bad):
    payload = {"":HTML,"main.js":b"window.mapReady=true;","style.css":b"#map{height:100%}","data.js":DATA,"assets/vendor/leaflet/leaflet.js":b"window.L={};"}
    def fetch(url,etag):
        name=url.split("pages.dev/",1)[1].split("?")[0]
        value=payload[name]
        if isinstance(value,Exception): raise value
        if isinstance(value,FetchResponse): return value
        return FetchResponse(200,value,f'"{len(value)}"')
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    paths=[mgr.get_or_fetch_gucia_file(p or "index.html") for p in payload]
    old={p:p.read_bytes() for p in paths}
    old_etags=mgr.get_all_etags()
    good_new=payload[bad_name]
    payload[""]=HTML.replace(b"v=1",b"v=2")
    payload["data.js"]=DATA2
    payload["main.js"]=b"window.mapReady=2;"
    payload[bad_name]=bad
    assert mgr.refresh_gucia_site_index()==[]
    assert all(p.exists() and p.read_bytes()==body for p,body in old.items())
    assert mgr.get_all_etags()==old_etags
    assert mgr.get_marker_sets()[0]=={"BC0901"}
    payload[bad_name]=DATA2 if bad_name=="data.js" else good_new
    assert "index.html" in mgr.refresh_gucia_site_index()
    assert mgr.get_or_fetch_gucia_file("index.html").read_bytes()==payload[""]
    assert mgr.get_or_fetch_gucia_file("data.js").read_bytes()==DATA2

@pytest.mark.parametrize("name",["main.js","style.css","assets/vendor/leaflet/leaflet.js"])
def test_cold_portal_is_not_a_script_or_stylesheet(tmp_path,name):
    body=PORTAL
    def fetch(url,etag): return FetchResponse(200,body,'"content"')
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    assert mgr.get_or_fetch_gucia_file(name) is None
    assert not (mgr.gucia_dir/name).exists()
    body=b"body{color:red}" if name.endswith(".css") else b"window.example=1;"
    assert mgr.get_or_fetch_gucia_file(name).read_bytes()==body

@pytest.mark.asyncio
async def test_explicit_update_rejects_bad_map_before_committing_page_or_markers(tmp_path):
    from tracker.server import create_app
    from tracker.state_machine import NavStateMachine
    from tracker.config import AppConfig
    from aiohttp.test_utils import TestClient, TestServer
    payload={"":HTML,"main.js":b"window.mapReady=true;","style.css":b"#map{height:100%}","data.js":DATA,"assets/vendor/leaflet/leaflet.js":b"window.L={};","assets/vendor/leaflet/leaflet.css":b".leaflet-container{}"}
    def fetch(url,etag):
        name=url.split("pages.dev/",1)[1].split("?")[0]
        return FetchResponse(200,payload.get(name,PORTAL),'"fixture"')
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    for n in payload:
        mgr.get_or_fetch_gucia_file(n or "index.html")
    payload[""]=HTML.replace(b"v=1",b"v=2")
    payload["data.js"]=DATA2
    app=create_app(NavStateMachine(AppConfig(),object(),object()),asset_manager=mgr,loopback_checker=lambda _:True)
    async with TestClient(TestServer(app)) as client:
        r=await client.post("/api/assets/refresh")
        assert r.status==200
        result=await r.json()
        assert result["warning"]
        assert result["updated_files"]==[]
        assert mgr.get_or_fetch_gucia_file("index.html").read_bytes()==HTML
        assert mgr.get_marker_sets()[0]=={"BC0901"}

@pytest.mark.asyncio
@pytest.mark.parametrize("broken",["main.js","style.css","assets/vendor/leaflet/leaflet.js"])
async def test_first_load_bad_required_file_fails_visibly_then_recovers(tmp_path,broken):
    from tracker.server import create_app
    from tracker.state_machine import NavStateMachine
    from tracker.config import AppConfig
    from aiohttp.test_utils import TestClient, TestServer
    payload={"":HTML,"main.js":b"window.mapReady=true;","style.css":b"#map{height:100%}","data.js":DATA,"assets/vendor/leaflet/leaflet.js":b"window.L={};"}
    old=payload[broken]
    payload[broken]=PORTAL
    def fetch(url,etag):
        name=url.split("pages.dev/",1)[1].split("?")[0]
        return FetchResponse(200,payload[name])
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    app=create_app(NavStateMachine(AppConfig(),object(),object()),asset_manager=mgr,loopback_checker=lambda _:True)
    async with TestClient(TestServer(app)) as client:
        r=await client.get("/gucia/")
        assert r.status==503
        assert broken in await r.text()
        assert not (mgr.gucia_dir/broken).exists()
        payload[broken]=old
        r=await client.get("/gucia/")
        assert r.status==200
        assert 'id="map"' in await r.text()

def test_failed_cache_write_restores_old_bundle_and_progress(tmp_path,monkeypatch):
    payload={"":HTML,"main.js":b"window.mapReady=true;","style.css":b"#map{height:100%}","data.js":DATA,"assets/vendor/leaflet/leaflet.js":b"window.L={};"}
    def fetch(url,etag):
        name=url.split("pages.dev/",1)[1].split("?")[0]
        return FetchResponse(200,payload[name],f'"{len(payload[name])}"')
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    assert not mgr.refresh_site_bundle(include_map_webp=False).warning
    before={p:p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    progress=tmp_path/"progress.json"
    progress.write_bytes(b'{"sentinel":"keep user data"}')
    payload[""]=HTML.replace(b"v=1",b"v=2")
    payload["data.js"]=DATA2
    payload["main.js"]=b"window.mapReady=2;"
    write=mgr._atomic_write_bytes
    def fail_index(path,body):
        if path.name=="index.html" and body==payload[""]:
            raise OSError("injected disk error")
        return write(path,body)
    monkeypatch.setattr(mgr,"_atomic_write_bytes",fail_index)
    result=mgr.refresh_site_bundle(include_map_webp=False)
    assert result.warning and "CACHE_WRITE" in result.warning
    assert result.updated_files==[]
    assert mgr.get_marker_sets()[0]=={"BC0901"}
    assert all(p.read_bytes()==b for p,b in before.items())
    assert progress.read_bytes()==b'{"sentinel":"keep user data"}'

def test_corrupt_cached_script_recovers_without_stale_etag(tmp_path):
    body=b"window.mapReady=1;"
    seen=[]
    def fetch(url,etag):
        seen.append(etag)
        return FetchResponse(200,body,'"good"')
    mgr=MobileAssetManager(tmp_path,fetcher=fetch)
    path=mgr.get_or_fetch_gucia_file("main.js")
    path.write_bytes(PORTAL)
    assert mgr.get_or_fetch_gucia_file("main.js").read_bytes()==body
    assert seen==[None,None]
