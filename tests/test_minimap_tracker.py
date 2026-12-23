from pathlib import Path
import cv2
import numpy as np
from tracker.bigmap_matcher import BigMapMatcher
from tracker.config import default_minimap_roi
from tracker.map_assets import load_map_assets
from tracker.minimap_tracker import MinimapTracker, extract_center_heading

DATA_DIR = Path("data")
FIXTURE_BIGMAP = Path("tests/fixtures/real_bigmap.jpg")
FIXTURE_GAMEPLAY = Path("tests/fixtures/real_gameplay.jpg")


def test_synthetic_shift_and_multiscale_fallback_handles_zoom_drift():
    assets = load_map_assets(DATA_DIR)
    tracker = MinimapTracker(assets)
    cx, cy = 3800, 1200
    patch = assets.bgr[cy - 110 : cy + 110, cx - 110 : cx + 110]
    minimap = cv2.resize(patch, (180, 180))  # true scale = 220/180 = 1.222
    cal = tracker.calibrate(minimap, cx + 15, cy - 10)
    assert cal.success
    assert abs(cal.scale - (220.0 / 180.0)) < 0.08

    # Move +45x, -30y AND drift zoom by +7% (simulating mount/sprint zoom)
    nx, ny = cx + 45, cy - 30
    half = int(round(110 * 1.07))
    moved_patch = assets.bgr[ny - half : ny + half, nx - half : nx + half]
    moved_mini = cv2.resize(moved_patch, (180, 180))
    res = tracker.track(moved_mini, cx, cy, scale=cal.scale)
    assert res.valid
    assert abs(res.map_x - nx) < 6.0
    assert abs(res.map_y - ny) < 6.0


def test_occluded_minimap_returns_low_confidence():
    assets = load_map_assets(DATA_DIR)
    tracker = MinimapTracker(assets)
    black = np.zeros((180, 180, 3), dtype=np.uint8)
    res = tracker.track(black, 3800.0, 1200.0, scale=1.2)
    assert not res.valid
    assert res.confidence < 0.25


def test_real_minimap_agrees_with_real_bigmap_and_heading_is_south():
    assets = load_map_assets(DATA_DIR)
    big = BigMapMatcher(assets).match_frame(
        cv2.imread(str(FIXTURE_BIGMAP)), allow_center_fallback=False
    )
    assert big.matched
    game = cv2.imread(str(FIXTURE_GAMEPLAY))
    assert game is not None
    h, w = game.shape[:2]
    roi = default_minimap_roi(w, h)
    minimap = game[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width]
    tracker = MinimapTracker(assets)
    cal = tracker.calibrate(minimap, big.map_x, big.map_y)
    assert cal.success
    assert cal.confidence >= 0.45
    assert abs(cal.map_x - big.map_x) < 18.0
    assert abs(cal.map_y - big.map_y) < 18.0

    heading = extract_center_heading(minimap)
    assert heading is not None
    assert 150.0 <= heading <= 210.0  # facing South (~180 deg)


def test_rotating_minimap_tracks_east_facing_and_preserves_mode():
    assets = load_map_assets(DATA_DIR)
    tracker = MinimapTracker(assets)
    cx, cy = 3700, 1300
    patch = assets.bgr[cy - 140 : cy + 140, cx - 140 : cx + 140]
    # Facing East (90 deg): rotating minimap has North pointing left (+90 deg CCW in OpenCV)
    M = cv2.getRotationMatrix2D((140.0, 140.0), 90.0, 1.0)
    rotated = cv2.warpAffine(patch, M, (280, 280))
    mini = cv2.resize(rotated[30:250, 30:250], (180, 180))  # scale = 220/180 = 1.222
    cal = tracker.calibrate(mini, cx, cy, mode="rotating", hint_heading=90.0)
    assert cal.success
    assert cal.mode == "rotating"
    res = tracker.track(mini, cx + 25, cy - 20, scale=cal.scale, mode="rotating", prev_heading=90.0)
    assert res.valid
    assert abs(res.map_x - cx) < 8.0
    assert abs(res.map_y - cy) < 8.0
