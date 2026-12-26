from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
import cv2
import numpy as np
import pytest

from tracker.auto_mark import (
    AutoChestMarker,
    ChestMarker,
    DEFAULT_TEMPLATES_DIR,
    LootToastDetector,
    default_loot_roi,
)
from tracker.config import AppConfig, load_config, save_config
from tracker.mobile_assets import parse_surface_chests_from_data_js
from tracker.progress_store import ProgressStore
from tracker.server import LanAuthManager, create_app


def _make_synthetic_loot_roi(include_crystal: bool = True, include_rep: bool = True, aligned: bool = True) -> np.ndarray:
    """Place the real 1080p loot templates on a dark noisy canvas matching default_loot_roi(1920, 1080)."""
    roi = np.full((302, 108, 3), 24, dtype=np.uint8)
    c_img = cv2.imdecode(np.fromfile(str(DEFAULT_TEMPLATES_DIR / "crystal.png"), dtype=np.uint8), cv2.IMREAD_COLOR)
    r_img = cv2.imdecode(np.fromfile(str(DEFAULT_TEMPLATES_DIR / "reputation.png"), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert c_img is not None and r_img is not None
    if include_crystal:
        ch, cw = c_img.shape[:2]
        roi[40 : 40 + ch, 40 : 40 + cw] = c_img
    if include_rep:
        rh, rw = r_img.shape[:2]
        rx = 40 if aligned else 10
        roi[160 : 160 + rh, rx : rx + rw] = r_img
    return roi


def test_detector_requires_aligned_pair() -> None:
    det = LootToastDetector()
    assert det.ready

    good = _make_synthetic_loot_roi(True, True, aligned=True)
    res_good = det.detect_from_roi(good, source_height=1080)
    assert res_good.detected is True
    assert res_good.crystal_score > 0.95
    assert res_good.secondary_score > 0.95

    # Single-item pickup (no reputation/ounce) must NOT trigger
    only_crystal = _make_synthetic_loot_roi(True, False, aligned=True)
    assert det.detect_from_roi(only_crystal, source_height=1080).detected is False

    # Misaligned icons must NOT trigger
    misaligned = _make_synthetic_loot_roi(True, True, aligned=False)
    assert det.detect_from_roi(misaligned, source_height=1080).detected is False

    # 4K scaling (2x height) must still match cleanly
    good_4k = cv2.resize(good, (good.shape[1] * 2, good.shape[0] * 2), interpolation=cv2.INTER_LINEAR)
    assert det.detect_from_roi(good_4k, source_height=2160).detected is True


def test_auto_mark_lag_compensation_cooldown_and_undo() -> None:
    am = AutoChestMarker(enabled=True, confirm_frames=2, cooldown_sec=7.0, lag_sec=1.6)
    chests = [
        ChestMarker(id="c1", name="精工宝箱", x=1000.0, y=2000.0, region="教堂南区"),
        ChestMarker(id="c2", name="普通宝箱", x=1220.0, y=2000.0, region="教堂南区"),
    ]
    collected: set[str] = set()
    loot = _make_synthetic_loot_roi(True, True)
    empty = np.zeros_like(loot)

    # Player stands by c1 at t=10.0..10.5, then mounts Pegasus and flies 160px away by t=12.0!
    am.process_tick(10.0, "tracking", 1005.0, 2002.0, 0.85, empty, 1080, chests, collected)
    am.process_tick(10.4, "tracking", 1008.0, 2004.0, 0.85, empty, 1080, chests, collected)
    am.process_tick(11.0, "tracking", 1080.0, 2000.0, 0.85, empty, 1080, chests, collected)

    # 1st loot frame at t=11.75 -> waiting for 2nd confirm tick
    ev1 = am.process_tick(11.75, "tracking", 1150.0, 2000.0, 0.85, loot, 1080, chests, collected)
    assert ev1 is None

    # 2nd consecutive loot frame at t=12.0 -> lagged anchor (12.0 - 1.6 = 10.4s) is right on c1!
    ev2 = am.process_tick(12.0, "tracking", 1170.0, 2000.0, 0.85, loot, 1080, chests, collected)
    assert ev2 is not None
    assert ev2.mode == "auto"
    assert ev2.marker_id == "c1"
    assert ev2.distance_px < 15.0
    collected.add(ev2.marker_id)

    # Lingering toast frames within cooldown must NOT trigger c2!
    assert am.process_tick(12.5, "tracking", 1218.0, 2000.0, 0.85, loot, 1080, chests, collected) is None
    assert am.process_tick(13.0, "tracking", 1220.0, 2000.0, 0.85, loot, 1080, chests, collected) is None

    assert am.get_status()["history"][0]["marker_id"] == "c1"
    # Undo pops c1 cleanly
    undone = am.pop_undo()
    assert undone is not None and undone.marker_id == "c1"
    assert am.get_status()["can_undo"] is False
    assert am.get_status()["history"] == []


def test_conservative_confirm_when_lost_or_ambiguous() -> None:
    am = AutoChestMarker(enabled=True, confirm_frames=2, cooldown_sec=7.0, lag_sec=1.6)
    loot = _make_synthetic_loot_roi(True, True)
    empty = np.zeros_like(loot)
    chests = [ChestMarker(id="c_lost", name="珍藏宝箱", x=500.0, y=500.0, region="临河区")]

    # Last valid pose before entering shadowed room where minimap loses lock
    am.process_tick(20.0, "tracking", 506.0, 504.0, 0.82, empty, 1080, chests, set())
    am.process_tick(21.0, "lost", 506.0, 504.0, 0.0, empty, 1080, chests, set())

    # Loot appears while state is "lost" -> MUST ask user to confirm (mode == "confirm"), NOT auto-mark!
    assert am.process_tick(21.5, "lost", 506.0, 504.0, 0.0, loot, 1080, chests, set()) is None
    ev = am.process_tick(21.8, "lost", 506.0, 504.0, 0.0, loot, 1080, chests, set())
    assert ev is not None
    assert ev.mode == "confirm"
    assert ev.marker_id == "c_lost"
    assert "丢失" in ev.reason
    assert am.get_status()["count"] == 0
    assert am.get_status()["pending_confirm"]["marker_id"] == "c_lost"

    # Confirm promotes it and enables undo
    confirmed = am.confirm_pending("c_lost")
    assert confirmed is not None and confirmed.mode == "auto"
    assert am.get_status()["count"] == 1
    assert am.get_status()["pending_confirm"] is None

    # Ambiguous closely stacked chests -> also conservatively asks user to confirm!
    am2 = AutoChestMarker(enabled=True, confirm_frames=1, cooldown_sec=7.0, lag_sec=1.0)
    stacked = [
        ChestMarker(id="top", name="屋顶宝箱", x=800.0, y=800.0, region="布客区"),
        ChestMarker(id="bot", name="街面宝箱", x=806.0, y=804.0, region="布客区"),
    ]
    am2.process_tick(30.0, "tracking", 802.0, 801.0, 0.85, empty, 1080, stacked, set())
    ev_stack = am2.process_tick(31.0, "tracking", 802.0, 801.0, 0.85, loot, 1080, stacked, set())
    assert ev_stack is not None
    assert ev_stack.mode == "confirm"
    assert "多个点位" in ev_stack.reason


def test_parse_surface_chests_and_config_persistence(tmp_path: Path) -> None:
    js = (
        'const REWARD_TEMPLATES = {'
        '"explore_danger":[{"name":"反应釜晶体","count":5},{"name":"声望","count":30}],'
        '"explore_LostPackage":[{"name":"迷失包裹","count":1}]'
        '};\n'
        'const markersData = ['
        '{"id":"m1","categoryId":"chest","itemId":"chest_white","name":"普通宝箱","region":"教堂南区","pos":[1000,2000]},'
        '{"id":"m2","categoryId":"chest","itemId":"chest_white","name":"室内宝箱","indoor":true,"pos":[1000,2000]},'
        '{"id":"m3","categoryId":"explore","itemId":"explore_danger","name":"清理危险区域-福荣区","pos":[1500,2500]},'
        '{"id":"m4","categoryId":"explore","itemId":"explore_crisis","name":"危机平定","pos":[1600,2600]},'
        '{"id":"m5","categoryId":"explore","itemId":"explore_LostPackage","name":"迷失包裹","pos":[1700,2700]},'
        '{"id":"m6","categoryId":"explore","itemId":"explore_rumor","name":"坊间流言","pos":[1800,2800]},'
        '{"id":"m7","categoryId":"gather","itemId":"gather_snail","name":"小罐螺","pos":[1900,2900]},'
        '{"id":"m8","categoryId":"explore","itemId":"explore_cell","name":"捕捉失控电胞","pos":[2000,3000]},'
        '{"id":"m9","categoryId":"explore","itemId":"explore_cat","name":"猫咪出逃","pos":[2100,3100]}'
        '];'
    )
    chests = parse_surface_chests_from_data_js(js)
    ids = {c.id for c in chests}
    assert ids == {"m1", "m3", "m4"}
    m1 = next(c for c in chests if c.id == "m1")
    assert m1.x == 2000.0
    assert m1.y == 3096.0
    m3 = next(c for c in chests if c.id == "m3")
    assert m3.sub_category == "explore_danger"

    cfg_path = tmp_path / "config.json"
    cfg = AppConfig(auto_mark_chests=False)
    save_config(cfg, cfg_path)
    reloaded = load_config(cfg_path)
    assert reloaded.auto_mark_chests is False

    roi_1080 = default_loot_roi(1920, 1080)
    roi_uw = default_loot_roi(3440, 1440)
    assert roi_1080.width > 80 and roi_uw.x > 2500


class _DummySM:
    state = "idle"
    scale = None

    class _Pose:
        state = "idle"
        x = 0.0
        y = 0.0
        heading = 0.0
        confidence = 0.0

        def to_dict(self) -> dict:
            return {"type": "pose", "state": self.state, "x": self.x, "y": self.y, "heading": self.heading, "confidence": self.confidence}

    last_pose = _Pose()

    def handle_command(self, action: str) -> None:
        pass


def test_auto_mark_http_endpoints(tmp_path: Path) -> None:
    async def _run() -> None:
        store = ProgressStore(tmp_path / "progress.json")
        am = AutoChestMarker(enabled=True, confirm_frames=1, lag_sec=0.0)
        loot = _make_synthetic_loot_roi(True, True)
        chests = [ChestMarker(id="c_api", name="珍藏宝箱", x=100.0, y=100.0, region="临河区")]
        am.process_tick(1.0, "tracking", 102.0, 101.0, 0.85, np.zeros_like(loot), 1080, chests, set())
        # Trigger a conservative confirm candidate while lost
        ev = am.process_tick(2.0, "lost", 102.0, 101.0, 0.0, loot, 1080, chests, set())
        assert ev is not None and ev.mode == "confirm"

        auth = LanAuthManager("tok1234567890123")
        app = create_app(
            _DummySM(),  # type: ignore[arg-type]
            config=AppConfig(port=18765),
            progress_store=store,
            auth_manager=auth,
            auto_marker=am,
            loopback_checker=lambda req: req.headers.get("X-Test-LAN") != "1",
        )
        async with TestClient(TestServer(app)) as cli:
            # LAN cannot toggle desktop auto-mark setting
            r_forbid = await cli.post("/api/ui/auto-mark", json={"enabled": False}, headers={"X-Test-LAN": "1"})
            assert r_forbid.status == 403

            # Loopback toggles setting cleanly
            r_tog = await cli.post("/api/ui/auto-mark", json={"enabled": False})
            assert r_tog.status == 200
            assert (await r_tog.json())["auto_mark"]["enabled"] is False
            await cli.post("/api/ui/auto-mark", json={"enabled": True})

            # Re-create pending confirm candidate after re-enable
            am.process_tick(10.0, "tracking", 102.0, 101.0, 0.85, np.zeros_like(loot), 1080, chests, set())
            ev2 = am.process_tick(11.0, "lost", 102.0, 101.0, 0.0, loot, 1080, chests, set())
            assert ev2 is not None and ev2.mode == "confirm"

            # Unauthenticated LAN cannot confirm
            r_unauth = await cli.post("/api/auto-mark/confirm", json={"marker_id": "c_api"}, headers={"X-Test-LAN": "1"})
            assert r_unauth.status == 401

            # Authenticated LAN confirms -> marks in ProgressStore!
            r_conf = await cli.post(
                "/api/auto-mark/confirm",
                json={"marker_id": "c_api"},
                headers={"X-Test-LAN": "1", "Authorization": f"Bearer {auth.lan_token}"},
            )
            assert r_conf.status == 200
            assert "c_api" in store.get_snapshot()["collected"]

            # Undo unmarks cleanly!
            r_undo = await cli.post("/api/auto-mark/undo")
            assert r_undo.status == 200
            assert "c_api" not in store.get_snapshot()["collected"]

    asyncio.run(_run())
