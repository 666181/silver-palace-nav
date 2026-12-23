import pytest
from aiohttp.test_utils import TestClient, TestServer
from tracker.config import AppConfig
from tracker.server import create_app
from tracker.state_machine import NavStateMachine


class DummyBig:
    def match_frame(self, *a, **kw):
        raise NotImplementedError


class DummyMini:
    def calibrate(self, *a, **kw):
        raise NotImplementedError

    def track(self, *a, **kw):
        raise NotImplementedError


@pytest.mark.asyncio
async def test_ws_broadcast_and_debug_endpoints():
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    sm.force_locked_for_test(3200.0, 1500.0)
    app = create_app(sm)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/state")
        assert r.status == 200
        data = await r.json()
        assert data["state"] == "tracking"
        assert data["lng"] == 3200.0
        assert data["lat"] == 2596.0

        dbg = await client.get("/debug")
        assert dbg.status == 200
        assert "白银之城" in await dbg.text()


@pytest.mark.asyncio
async def test_malformed_ws_command_does_not_crash():
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    app = create_app(sm)
    async with TestClient(TestServer(app)) as client:
        async with client.ws_connect("/ws") as ws:
            msg = await ws.receive_json()
            assert msg["type"] == "pose"
            await ws.send_str("{bad json")
            await ws.send_json({"type": "command", "action": "unknown_op"})
            await ws.send_json({"type": "command", "action": "toggle_pause"})
            paused = await ws.receive_json()
            assert paused["state"] == "paused"


@pytest.mark.asyncio
async def test_ws_and_command_reject_foreign_origin_and_allow_gucia():
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    app = create_app(sm)
    async with TestClient(TestServer(app)) as client:
        bad_http = await client.post(
            "/api/command",
            json={"action": "toggle_pause"},
            headers={"Origin": "https://evil.example"},
        )
        assert bad_http.status == 403

        ok_http = await client.post(
            "/api/command",
            json={"action": "toggle_pause"},
            headers={"Origin": "https://gucia-library.pages.dev"},
        )
        assert ok_http.status == 200

        bad_ws = await client.get("/ws", headers={"Origin": "https://evil.example"})
        assert bad_ws.status == 403


@pytest.mark.asyncio
async def test_tracker_loop_recovers_after_capture_exception():
    import asyncio
    import numpy as np

    calls = {"n": 0}

    def flaky_provider(_need_big: bool):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Simulated ScreenShotError")
        return (None, np.zeros((40, 40, 3), dtype=np.uint8))

    class OkMini:
        def calibrate(self, *a, **kw):
            return None

        def track(self, img, px, py, scale, **kw):
            from tracker.minimap_tracker import MinimapTrackResult
            return MinimapTrackResult(True, px + 10.0, py, 90.0, 0.8, scale)

    cfg = AppConfig(minimap_scale=1.2, track_hz=15.0)
    sm = NavStateMachine(cfg, DummyBig(), OkMini())
    sm.force_locked_for_test(3000.0, 1000.0)
    app = create_app(sm, config=cfg, frame_provider=flaky_provider)
    async with TestClient(TestServer(app)) as client:
        await asyncio.sleep(0.35)
        r = await client.get("/api/state")
        data = await r.json()
        assert calls["n"] >= 2
        assert data["lng"] > 3000.0


@pytest.mark.asyncio
async def test_local_map_webp_fallback_endpoint(tmp_path):
    fake_webp = tmp_path / "map.webp"
    fake_webp.write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    app = create_app(sm, map_webp_path=fake_webp)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/assets/map.webp")
        assert r.status == 200
        assert r.content_type == "image/webp"
        assert (await r.read()).startswith(b"RIFF")
