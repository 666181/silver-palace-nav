from pathlib import Path
import cv2
from tracker.bigmap_matcher import BigMapMatcher, detect_golden_player_icon
from tracker.map_assets import load_map_assets

DATA_DIR = Path("data")
FIXTURE_BIGMAP = Path("tests/fixtures/real_bigmap.jpg")
FIXTURE_GAMEPLAY = Path("tests/fixtures/real_gameplay.jpg")


def test_synthetic_bigmap_crop_recovers_exact_center():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    cx, cy = 3600, 1400
    crop = assets.bgr[cy - 360 : cy + 360, cx - 640 : cx + 640]
    scaled = cv2.resize(crop, (960, 540))
    res = matcher.match_frame(scaled, allow_center_fallback=True)
    assert res.matched
    assert not res.player_icon_found
    assert abs(res.map_x - cx) < 15.0
    assert abs(res.map_y - cy) < 15.0


def test_real_bigmap_fixture_locks_golden_player_icon():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    img = cv2.imread(str(FIXTURE_BIGMAP))
    assert img is not None
    res = matcher.match_frame(img, allow_center_fallback=False)
    assert res.matched
    assert res.player_icon_found
    assert res.player_screen_xy is not None
    assert abs(res.player_screen_xy[0] - 508.5) < 12.0
    assert abs(res.player_screen_xy[1] - 278.0) < 12.0
    assert res.inliers >= 25
    assert 3000 < res.map_x < 5000
    assert 500 < res.map_y < 2200


def test_gameplay_frame_is_not_mistaken_for_bigmap():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    img = cv2.imread(str(FIXTURE_GAMEPLAY))
    assert img is not None
    res = matcher.match_frame(img, allow_center_fallback=True)
    assert not res.matched
    assert not res.bigmap_visible


def test_real_bigmap_locks_golden_icon_across_720p_1080p_1440p_4k():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    base_img = cv2.imread(str(FIXTURE_BIGMAP))
    assert base_img is not None
    base_res = matcher.match_frame(base_img, allow_center_fallback=False)
    assert base_res.matched and base_res.player_icon_found

    for w, h in [(1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)]:
        resized = cv2.resize(base_img, (w, h), interpolation=cv2.INTER_LINEAR)
        res = matcher.match_frame(resized, allow_center_fallback=False)
        assert res.matched, f"Failed match at {w}x{h}"
        assert res.player_icon_found, f"Missing icon at {w}x{h}"
        assert abs(res.map_x - base_res.map_x) < 25.0, f"X drift at {w}x{h}: {res.map_x} vs {base_res.map_x}"
        assert abs(res.map_y - base_res.map_y) < 25.0, f"Y drift at {w}x{h}: {res.map_y} vs {base_res.map_y}"


def test_real_bigmap_with_player_icon_removed_returns_visible_but_no_icon():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    base_img = cv2.imread(str(FIXTURE_BIGMAP))
    assert base_img is not None
    img_1080 = cv2.resize(base_img, (1920, 1080), interpolation=cv2.INTER_LINEAR)
    # Paint over the golden player chevron area at center (~954, 528) with neutral gray road color
    img_1080[495:565, 920:990] = (115, 118, 120)
    res = matcher.match_frame(img_1080, allow_center_fallback=False)
    assert res.bigmap_visible
    assert not res.player_icon_found
    assert not res.matched
