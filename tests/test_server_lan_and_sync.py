from pathlib import Path
import asyncio
import pytest
from aiohttp.test_utils import TestClient, TestServer

from tracker.config import AppConfig
from tracker.mobile_assets import FetchResponse, MobileAssetManager
from tracker.progress_store import POINT_ID_SCHEME, ProgressStore
from tracker.server import LanAuthManager, create_app
from tracker.state_machine import NavStateMachine


class DummyBig:
    def match_frame(self, *a, **kw):
        raise NotImplementedError


class DummyMini:
    def calibrate(self, *a, **kw):
        raise NotImplementedError

    def track(self, *a, **kw):
        raise NotImplementedError


def _make_asset_manager(tmp_path: Path) -> MobileAssetManager:
    cache = tmp_path / "mobile_cache"
    cache.mkdir(parents=True, exist_ok=True)
    gucia = tmp_path / "gucia_cache"
    gucia.mkdir(parents=True, exist_ok=True)
    (gucia / "index.html").write_text(
        '<!doctype html><html><head><title>Gucia</title></head><body>'
        '<div id="map"></div><script src="./data.js?v=1"></script>'
        '<script src="./assets/vendor/leaflet/leaflet.js?v=1"></script>'
        '<script src="./main.js?v=1"></script></body></html>',
        encoding="utf-8",
    )
    (cache / "data.js").write_text(
        'const markersData = [{"id":"BC0901","itemId":"chest_white","name":"宝箱-首冠区","pos":[100,100]}];',
        encoding="utf-8",
    )
    (gucia / "main.js").write_text("window.mapReady=true;", encoding="utf-8")
    (cache / "leaflet.js").write_text("window.L={};", encoding="utf-8")
    (cache / "leaflet.css").write_text(".leaflet-container{}", encoding="utf-8")
    return MobileAssetManager(
        tmp_path,
        fetcher=lambda url, etag: FetchResponse(status=304, body=b"", etag=etag),
    )


@pytest.mark.asyncio
async def test_lan_auth_blocks_unauthenticated_non_loopback_and_allows_after_pair(tmp_path: Path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    store = ProgressStore(tmp_path / "progress.json")
    assets = _make_asset_manager(tmp_path)
    auth = LanAuthManager("TestLanToken1234")
    fake_webp = tmp_path / "map.webp"
    fake_webp.write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")

    app = create_app(
        sm,
        map_webp_path=fake_webp,
        progress_store=store,
        asset_manager=assets,
        auth_manager=auth,
        loopback_checker=lambda req: req.headers.get("X-Test-Client") == "loopback",
    )

    async with TestClient(TestServer(app)) as client:
        # Unauthenticated LAN client blocked on private endpoints & /qr
        assert (await client.get("/api/progress")).status == 401
        assert (await client.get("/ws")).status == 401
        assert (await client.get("/assets/map.webp")).status == 401
        assert (await client.get("/mobile/vendor/data.js")).status == 401
        assert (await client.get("/qr")).status == 403
        # Manifest stays public for PWA add-to-home-screen
        assert (await client.get("/mobile/manifest.webmanifest")).status == 200

        # Pair with 6-digit code -> sets HttpOnly sp_nav_token cookie
        pair = await client.post("/api/pair", json={"code": auth.pair_code})
        assert pair.status == 200
        assert "sp_nav_token" in pair.cookies
        assert pair.cookies["sp_nav_token"]["httponly"]

        # Authenticated LAN can now access progress, assets, vendor, and WS
        prog = await client.get("/api/progress")
        assert prog.status == 200
        assert (await client.get("/assets/map.webp")).status == 200
        assert (await client.get("/mobile/vendor/data.js")).status == 200
        gucia_html = await client.get("/gucia/")
        assert gucia_html.status == 200
        body = await gucia_html.text()
        assert "/sp-nav/page_hook.js" in body
        assert "/sp-nav/local_sync_bridge.js" in body
        assert "/sp-nav/content_bridge.js" in body
        async with client.ws_connect("/ws") as ws:
            msg = await ws.receive_json()
            assert msg["type"] == "pose"


@pytest.mark.asyncio
async def test_pair_rate_limiting_lockout_and_global_rotation(tmp_path: Path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    auth = LanAuthManager("TestLanToken1234")
    initial_code = auth.pair_code

    app = create_app(
        sm,
        auth_manager=auth,
        loopback_checker=lambda _req: False,
        remote_ip_getter=lambda req: req.headers.get("X-Test-IP", "192.168.0.50"),
    )

    async with TestClient(TestServer(app)) as client:
        # 5 wrong attempts from IP A -> locked out on 6th even with right code
        for _ in range(5):
            r = await client.post("/api/pair", json={"code": "000000"}, headers={"X-Test-IP": "192.168.0.50"})
            assert r.status in (401, 429)
        locked = await client.post(
            "/api/pair", json={"code": initial_code}, headers={"X-Test-IP": "192.168.0.50"}
        )
        assert locked.status == 429

        # 5 more wrong attempts from IP B -> reaches 10 global failures -> pair_code rotates
        for _ in range(5):
            await client.post("/api/pair", json={"code": "111111"}, headers={"X-Test-IP": "192.168.0.51"})
        assert auth.pair_code != initial_code


@pytest.mark.asyncio
async def test_lan_permission_boundary_blocks_import_clear_recalibrate_rotate(tmp_path: Path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    store = ProgressStore(tmp_path / "progress.json")
    assets = _make_asset_manager(tmp_path)
    auth = LanAuthManager("TestLanToken1234")

    app = create_app(
        sm,
        progress_store=store,
        asset_manager=assets,
        auth_manager=auth,
        loopback_checker=lambda req: req.headers.get("X-Test-Client") == "loopback",
    )

    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/pair", json={"code": auth.pair_code})).status == 200

        meta = await (await client.get("/api/meta")).json()
        assert meta["capabilities"]["is_loopback"] is False
        assert meta["capabilities"]["can_import"] is False
        assert meta["capabilities"]["can_clear"] is False
        assert meta["capabilities"]["can_recalibrate"] is False

        # Allowed on LAN: toggle, batch, export, lock_bigmap, toggle_pause
        assert (await client.post("/api/progress", json={"action": "toggle", "id": "BC0901", "collected": True})).status == 200
        assert (await client.post("/api/progress", json={"action": "batch", "updates": {"BC0901": False}})).status == 200
        exp = await client.get("/api/progress/export")
        assert exp.status == 200
        assert (await exp.json())["__idScheme"] == POINT_ID_SCHEME
        assert (await client.post("/api/command", json={"action": "toggle_pause"})).status == 200

        # Forbidden on LAN: import, clear, recalibrate_scale, /qr, /api/lan/rotate, /api/assets/refresh
        assert (
            await client.post(
                "/api/progress",
                json={"action": "import", "mode": "merge", "data": {"__idScheme": POINT_ID_SCHEME}},
            )
        ).status == 403
        assert (await client.post("/api/progress", json={"action": "clear"})).status == 403
        assert (await client.post("/api/command", json={"action": "recalibrate_scale"})).status == 403
        assert (await client.get("/qr")).status == 403
        assert (await client.post("/api/lan/rotate")).status == 403
        assert (await client.post("/api/assets/refresh")).status == 403

        # Loopback CAN import, clear, and access /qr
        lb_hdr = {"X-Test-Client": "loopback"}
        assert (await client.get("/qr", headers=lb_hdr)).status == 200
        assert (
            await client.post(
                "/api/progress",
                json={"action": "import", "mode": "merge", "data": {"__idScheme": POINT_ID_SCHEME, "BC0901": True}},
                headers=lb_hdr,
            )
        ).status == 200
        assert (await client.post("/api/progress", json={"action": "clear"}, headers=lb_hdr)).status == 200


@pytest.mark.asyncio
async def test_rotate_kicks_lan_ws_but_keeps_loopback_ws_and_broadcasts_progress(tmp_path: Path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    store = ProgressStore(tmp_path / "progress.json")
    assets = _make_asset_manager(tmp_path)
    auth = LanAuthManager("TestLanToken1234")

    app = create_app(
        sm,
        progress_store=store,
        asset_manager=assets,
        auth_manager=auth,
        loopback_checker=lambda req: req.headers.get("X-Test-Client") == "loopback",
    )

    async with TestClient(TestServer(app)) as client:
        lb_ws = await client.ws_connect("/ws", headers={"X-Test-Client": "loopback"})
        lan_ws = await client.ws_connect(f"/ws?token={auth.lan_token}")
        try:
            assert (await lb_ws.receive_json())["type"] == "pose"
            assert (await lan_ws.receive_json())["type"] == "pose"

            # Progress toggle broadcasts progress_sync to both
            r = await client.post(
                "/api/progress",
                json={"action": "toggle", "id": "BC0901", "collected": True},
                headers={"X-Test-Client": "loopback"},
            )
            assert r.status == 200
            sync_lb = await asyncio.wait_for(lb_ws.receive_json(), timeout=2.0)
            sync_lan = await asyncio.wait_for(lan_ws.receive_json(), timeout=2.0)
            assert sync_lb["type"] == "progress_sync"
            assert "BC0901" in sync_lb["collected"]
            assert sync_lan["type"] == "progress_sync"

            # Rotate LAN credentials from loopback -> kicks LAN WS, keeps loopback WS alive!
            rot = await client.post("/api/lan/rotate", headers={"X-Test-Client": "loopback"})
            assert rot.status == 200
            close_msg = await asyncio.wait_for(lan_ws.receive(), timeout=2.0)
            assert close_msg.type in (8, 256, 257) or lan_ws.closed

            # Loopback WS still receives next progress sync
            await client.post(
                "/api/progress",
                json={"action": "toggle", "id": "BC0901", "collected": False},
                headers={"X-Test-Client": "loopback"},
            )
            sync_lb2 = await asyncio.wait_for(lb_ws.receive_json(), timeout=2.0)
            assert sync_lb2["type"] == "progress_sync"
            assert sync_lb2["collected"] == []

            # Logout clears cookie on LAN without mutating lan_token
            tok_before = auth.lan_token
            lo = await client.post("/api/logout")
            assert lo.status == 200
            assert auth.lan_token == tok_before
        finally:
            await lb_ws.close()
            await lan_ws.close()


@pytest.mark.asyncio
async def test_pair_and_logout_reject_foreign_origin_csrf(tmp_path: Path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    auth = LanAuthManager("TestLanToken1234")
    app = create_app(sm, auth_manager=auth, loopback_checker=lambda _r: False)

    async with TestClient(TestServer(app)) as client:
        bad_pair = await client.post(
            "/api/pair",
            data='{"code":"000000"}',
            headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
        )
        assert bad_pair.status == 403

        bad_ct = await client.post(
            "/api/pair",
            data='{"code":"000000"}',
            headers={"Content-Type": "text/plain"},
        )
        assert bad_ct.status == 415

        bad_logout = await client.post(
            "/api/logout",
            headers={"Origin": "https://evil.example"},
        )
        assert bad_logout.status == 403


@pytest.mark.asyncio
async def test_modern_app_ui_endpoints_are_strictly_loopback_only(tmp_path: Path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    auth = LanAuthManager("TestLanToken1234")
    lan_state = {"enabled": False, "lan_ip": None, "pair_url": "", "pair_code": auth.pair_code}

    def toggle_lan(enabled: bool, ip: str):
        lan_state["enabled"] = enabled
        lan_state["lan_ip"] = ip if enabled else None
        lan_state["pair_url"] = f"http://{ip}:18765/gucia/?token={auth.lan_token}" if enabled else ""
        return dict(lan_state)

    app = create_app(
        sm,
        auth_manager=auth,
        on_toggle_lan=toggle_lan,
        loopback_checker=lambda req: req.headers.get("X-Test-Client") == "loopback",
    )

    async with TestClient(TestServer(app)) as client:
        # LAN client blocked from /app, /ws/control, /api/ui/*
        assert (await client.get("/app")).status == 403
        assert (await client.get("/static/app.css")).status == 403
        assert (await client.get("/ws/control")).status == 403
        assert (await client.post("/api/ui/lan", json={"enabled": True, "ip": "192.168.0.5"})).status == 403
        assert (await client.post("/api/ui/select-roi")).status == 403
        assert (await client.post("/api/ui/performance",json={"mode":"smooth"})).status == 403

        # Loopback works cleanly
        lb = {"X-Test-Client": "loopback"}
        page = await client.get("/app", headers=lb)
        assert page.status == 200
        assert "白银之城 · 副屏导航" in await page.text()
        assert (await client.get("/static/app.css", headers=lb)).status == 200
        resp=await client.post("/api/ui/performance",json={"mode":"eco"},headers=lb)
        assert resp.status==200 and (await resp.json())["track_hz"]==2.5
        assert (await client.post("/api/ui/performance",json={"mode":"invalid"},headers=lb)).status==400

        toggled = await client.post("/api/ui/lan", json={"enabled": True, "ip": "192.168.0.5"}, headers=lb)
        assert toggled.status == 200
        tj = await toggled.json()
        assert tj["ok"] is True and "<svg" in tj["qr_svg"]

        async with client.ws_connect("/ws/control", headers=lb) as ws:
            st = await ws.receive_json()
            assert st["type"] == "control_state"


@pytest.mark.asyncio
async def test_gucia_invalid_first_load_explains_marker_error_instead_of_spinning(tmp_path):
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    def fetch(url, etag):
        if url.endswith("/"):
            return FetchResponse(200, b'<html><body><div id="map"></div><script src="assets/vendor/leaflet/leaflet.js"></script><script src="data.js"></script><script src="main.js"></script></body></html>' )
        return FetchResponse(200, b"<html>invalid data</html>")
    mgr=MobileAssetManager(tmp_path, fetcher=fetch)
    app=create_app(sm, asset_manager=mgr, loopback_checker=lambda _: True)
    async with TestClient(TestServer(app)) as client:
        r=await client.get('/gucia/')
        assert r.status == 503
        text=await r.text()
        assert "data.js" in text and "检查更新" in text
