from pathlib import Path
from tracker.config import (
    AppConfig,
    RoiRect,
    clamp_roi,
    default_minimap_roi,
    load_config,
    px_to_leaflet,
    save_config,
)
from tracker.map_assets import MAP_HEIGHT, MAP_WIDTH, load_map_assets


def test_px_to_leaflet_exact_corners():
    assert px_to_leaflet(0.0, 0.0) == (4096.0, 0.0)
    assert px_to_leaflet(3072.0, 2048.0) == (2048.0, 3072.0)
    assert px_to_leaflet(6144.0, 4096.0) == (0.0, 6144.0)


def test_roi_clamping_and_defaults():
    roi = default_minimap_roi(1920, 1080)
    assert 60 <= roi.x <= 120
    assert 20 <= roi.y <= 60
    assert 160 <= roi.width <= 240
    assert roi.width == roi.height

    clamped = clamp_roi(RoiRect(-20, 1050, 300, 300), 1920, 1080)
    assert clamped.x == 0
    assert clamped.y == 780
    assert clamped.width == 300
    assert clamped.height == 300


def test_config_roundtrip(tmp_path: Path):
    p = tmp_path / "config.json"
    cfg = AppConfig(
        monitor_index=1,
        minimap_roi=RoiRect(82, 36, 198, 198),
        minimap_scale=1.25,
    )
    save_config(cfg, p)
    loaded = load_config(p)
    assert loaded == cfg


def test_config_legacy_load_and_ensure_lan_token(tmp_path: Path):
    import json
    from tracker.config import ensure_lan_token

    p = tmp_path / "config.json"
    p.write_text(json.dumps({"monitor_index": 1, "port": 18765}), encoding="utf-8")
    loaded = load_config(p)
    assert loaded.lan_token is None

    tok1 = ensure_lan_token(loaded, p)
    assert len(tok1) == 16
    reloaded = load_config(p)
    assert reloaded.lan_token == tok1
    assert ensure_lan_token(reloaded, p) == tok1


def test_load_map_assets_downloads_and_caches_sift(tmp_path: Path):
    assets = load_map_assets(tmp_path)
    assert assets.bgr.shape == (MAP_HEIGHT, MAP_WIDTH, 3)
    assert assets.gray.shape == (MAP_HEIGHT, MAP_WIDTH)
    assert assets.edges.shape == (MAP_HEIGHT, MAP_WIDTH)
    assert assets.kp_pts.shape[0] >= 1000
    assert assets.descriptors.shape[1] == 128
    assert (tmp_path / "map.webp").exists()
    assert (tmp_path / "map_sift_035.npz").exists()


def test_bat_launchers_use_windows_crlf_and_valid_syntax():
    repo_root = Path(__file__).resolve().parent.parent
    bats = sorted(repo_root.glob("*.bat"))
    assert len(bats) >= 4
    for bat in bats:
        raw = bat.read_bytes()
        assert b"\r\n" in raw, f"{bat.name} missing CRLF"
        assert b"\n" not in raw.replace(b"\r\n", b""), f"{bat.name} contains bare LF"


def test_screen_capturer_prefers_winrt_backend_and_supports_mss_fallback():
    from tracker.capture import ScreenCapturer

    cap_wgc = ScreenCapturer(monitor_index=1, backend="auto")
    try:
        assert cap_wgc.backend_name in ("winrt", "mss")
        w, h = cap_wgc.monitor_size()
        assert w >= 640 and h >= 480
        assert cap_wgc.grab_full().shape == (h, w, 3)
        roi_img = cap_wgc.grab_roi(RoiRect(0, 0, 128, 128))
        assert roi_img.shape == (128, 128, 3)
    finally:
        cap_wgc.close()

    cap_mss = ScreenCapturer(monitor_index=1, backend="mss")
    try:
        assert cap_mss.backend_name == "mss"
        assert cap_mss.monitor_size()[0] >= 640
    finally:
        cap_mss.close()
