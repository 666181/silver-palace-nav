# Silver Palace Secondary-Monitor Navigation Plugin Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a pure-CV Windows companion tracker (`127.0.0.1:18765`) and Chrome/Edge MV3 extension for `https://gucia-library.pages.dev/` that locks initial player coordinates from an in-game big map open and continuously tracks movement & facing from the top-left circular minimap.

**Architecture:** A local Python (`aiohttp` + OpenCV + `mss`) service caches `gucia-library.pages.dev/assets/map.webp` (`6144×4096`), detects the in-game big map to lock `(x0, y0)` via SIFT+RANSAC and golden-chevron detection, auto-calibrates the top-left circular minimap scale, and tracks local displacement + facing at ~5 Hz. It broadcasts smoothed poses over `ws://127.0.0.1:18765/ws` to an MV3 extension that hooks global `window.L.Map.prototype.initialize` in `MAIN` world to render a live player arrow, segmented trail, smooth auto-pan, drag-to-pause, and draggable HUD.

**Tech Stack:** Python 3.14 (`.venv`), `opencv-python`, `numpy`, `mss`, `Pillow`, `aiohttp`, `pytest`, `pytest-asyncio`, Tkinter (stdlib); Chrome/Edge Extension Manifest V3 (vanilla JS/CSS), Node.js v24 (`node --test`).

**Spec:** `docs/superpowers/specs/2026-12-22-minimap-nav-design.md`

## Global Constraints

- Windows 10/11 PC dual-monitor environment; project root at `<project-root>` using isolated `.venv` on Python 3.14.3.
- Strictly pure visual screen capture (`mss`); zero memory reading, zero DLL injection, zero DirectX/Unreal hooking, zero global keyboard hooks (`WH_KEYBOARD_LL`), zero game `HWND` probing, zero input simulation.
- Local server binds strictly to `127.0.0.1:18765` (HTTP + WebSocket); extension matches strictly `https://gucia-library.pages.dev/*`.
- Exact coordinate transform between `map.webp` pixel space `(px, py)` (`6144×4096`, top-down) and Gucia Library Leaflet `CRS.Simple`: `lat = 4096.0 - py`, `lng = px`.
- Real in-game fixtures for verification (copied into `tests/fixtures/` in Task 1):
  - Big map: `tests/fixtures/real_bigmap.jpg`
  - Gameplay + top-left circular minimap: `tests/fixtures/real_gameplay.jpg`

## Review Focus

- **Panned big map during active `TRACKING`**: User opens big map (`M`) and drags to another district so the golden player chevron is absent; background big-map poll must ignore the frame and preserve the current tracked pose (pinned in Task 4 `test_panned_bigmap_without_player_icon_does_not_overwrite_tracking`).
- **Dynamic minimap scale drift & clamped monitor ROI**: Mounting/sprinting slightly shifts minimap zoom (±8%) or ROI sits near screen edges / negative multi-monitor coordinates; tracker must maintain lock across `[0.92, 1.0, 1.08]` fallback scales and clamp capture boxes safely (pinned in Task 3 `test_multiscale_fallback_handles_zoom_drift` & Task 1 `test_roi_clamping_and_defaults`).
- **Occlusion / indoor loss & teleport jump rejection**: Minimap covered or blacked out for 5 consecutive frames transitions to `lost` without moving coordinates; single-frame jumps > `180 px` are rejected; post-relock jumps split the Leaflet trail polyline instead of drawing a line across the city (pinned in Task 4 `test_occlusion_enters_lost_and_rejects_jump` & Task 6 `test_trail_splits_on_large_jump`).
- **Late extension attach & sewer drawer open**: If `page_hook.js` missed `L.Map.prototype.initialize` on an already-open tab, HUD displays a clean one-click reload banner without throwing; when `.bp-world.shown` opens, HUD avoids occluding the right-side sewer drawer (pinned in Task 6 `test_late_attach_banner_and_sewer_drawer_avoidance`).
- **Offline server reconnect & malformed WS commands**: Extension reconnects with capped backoff without spamming errors when local server is down/restarted; server ignores invalid JSON or unknown commands without dropping connected clients (pinned in Task 5 `test_malformed_ws_command_does_not_crash` & Task 6 `test_ws_reconnect_and_offline_status`).

---

## File Structure

- `tracker/config.py` — `RoiRect`, `AppConfig`, JSON load/save, 16:9 top-left default ROI calculation, `px_to_leaflet(x, y)`.
- `tracker/map_assets.py` — Download & validate `data/map.webp` (`6144×4096`), build & disk-cache `0.35x` grayscale SIFT feature index (`data/map_sift_035.npz`).
- `tracker/bigmap_matcher.py` — `BigMapMatcher`: SIFT+RANSAC `estimateAffinePartial2D` against `0.35x` index + HSV/shape golden player chevron detector.
- `tracker/minimap_tracker.py` — `MinimapTracker`: annular mask builder, auto-scale calibration around `(x0, y0)`, local `TM_CCOEFF_NORMED` (gray + edge blend, `[0.92, 1.0, 1.08]` fallback), rotating-mode fallback, center golden chevron heading extractor.
- `tracker/state_machine.py` — `NavStateMachine` (`idle`, `locking`, `calibrating`, `tracking`, `lost`, `paused`), EMA position & circular-angle smoothing, 2-frame lock confirmation, jump rejection, anti-false-lock background big-map polling.
- `tracker/capture.py` — `ScreenCapturer` wrapping `mss` (monitor list, full/center big-map crop, minimap ROI crop).
- `tracker/roi_selector.py` — Tkinter translucent fullscreen drag-box tool writing `minimap_roi` to `config.json`.
- `tracker/server.py` — `aiohttp` app serving `ws://127.0.0.1:18765/ws`, `/debug`, `/api/state`, `/api/frame.jpg`, `/api/command`, plus async capture/tracking loop.
- `tracker/static/debug.html` — Single-file zero-build debug dashboard showing live minimap capture, state, coordinates, confidence, and manual trigger buttons.
- `extension/manifest.json`, `extension/page_hook.js`, `extension/content_bridge.js`, `extension/hud.css`, `extension/icons/*.png` — MV3 extension for `gucia-library.pages.dev`.
- `安装依赖.bat`, `框选小地图.bat`, `启动导航.bat`, `requirements.txt`, `config.example.json`, `.gitignore` — Windows launchers and packaging.

---

### Task 1: Project Scaffold, Config & Map Asset Cache

**Files:**
- Create: `.gitignore`, `requirements.txt`, `config.example.json`
- Create: `tracker/__init__.py`, `tracker/config.py`, `tracker/map_assets.py`
- Create: `tests/fixtures/real_bigmap.jpg`, `tests/fixtures/real_gameplay.jpg` (copied from user's uploaded images)
- Test: `tests/test_config_and_assets.py`

**Interfaces:**
- Produces in `tracker/config.py`:
  - `RoiRect(x: int, y: int, width: int, height: int)` dataclass
  - `AppConfig` dataclass (`monitor_index: int = 1`, `minimap_roi: RoiRect | None = None`, `minimap_scale: float | None = None`, `minimap_mode: str = "north_up"`, `track_hz: float = 5.0`, `confidence_threshold: float = 0.42`, `max_jump_px: float = 180.0`, `ema_alpha: float = 0.45`, `host: str = "127.0.0.1"`, `port: int = 18765`)
  - `default_minimap_roi(mon_w: int, mon_h: int) -> RoiRect`
  - `clamp_roi(roi: RoiRect, mon_w: int, mon_h: int) -> RoiRect`
  - `px_to_leaflet(px: float, py: float, map_height: int = 4096) -> tuple[float, float]` returning `(lat, lng)`
  - `load_config(path: Path) -> AppConfig` and `save_config(cfg: AppConfig, path: Path) -> None`
- Produces in `tracker/map_assets.py`:
  - `MAP_WIDTH = 6144`, `MAP_HEIGHT = 4096`, `MAP_URL = "https://gucia-library.pages.dev/assets/map.webp"`
  - `MapAssets` dataclass (`bgr: np.ndarray`, `gray: np.ndarray`, `edges: np.ndarray`, `bigmap_scale: float`, `kp_pts: np.ndarray`, `descriptors: np.ndarray`)
  - `ensure_map_webp(dest_path: Path, url: str = MAP_URL) -> Path`
  - `load_map_assets(data_dir: Path, bigmap_scale: float = 0.35) -> MapAssets`

- [ ] **Step 1: Initialize git repo, `.venv`, `requirements.txt`, `.gitignore`, and copy real test fixtures**

Run in `<project-root>`:
```powershell
git init
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install opencv-python numpy mss Pillow aiohttp pytest pytest-asyncio
```
Verify `opencv-python` includes `cv2.SIFT_create()` and `mss` imports cleanly. Copy the two user screenshots into `tests/fixtures/real_bigmap.jpg` and `tests/fixtures/real_gameplay.jpg`.

- [ ] **Step 2: Write failing tests in `tests/test_config_and_assets.py`**

```python
from pathlib import Path
from tracker.config import AppConfig, RoiRect, clamp_roi, default_minimap_roi, load_config, px_to_leaflet, save_config
from tracker.map_assets import MAP_HEIGHT, MAP_WIDTH, load_map_assets

def test_px_to_leaflet_exact_corners():
    assert px_to_leaflet(0.0, 0.0) == (4096.0, 0.0)
    assert px_to_leaflet(3072.0, 2048.0) == (2048.0, 3072.0)
    assert px_to_leaflet(6144.0, 4096.0) == (0.0, 6144.0)

def test_roi_clamping_and_defaults():
    roi = default_minimap_roi(1920, 1080)
    assert 60 <= roi.x <= 120 and 20 <= roi.y <= 60 and 160 <= roi.width <= 240 and roi.width == roi.height
    clamped = clamp_roi(RoiRect(-20, 1050, 300, 300), 1920, 1080)
    assert clamped.x == 0 and clamped.y == 780 and clamped.width == 300 and clamped.height == 300

def test_config_roundtrip(tmp_path: Path):
    p = tmp_path / "config.json"
    cfg = AppConfig(monitor_index=1, minimap_roi=RoiRect(82, 36, 198, 198), minimap_scale=1.25)
    save_config(cfg, p)
    loaded = load_config(p)
    assert loaded == cfg

def test_load_map_assets_downloads_and_caches_sift(tmp_path: Path):
    assets = load_map_assets(tmp_path)
    assert assets.bgr.shape == (MAP_HEIGHT, MAP_WIDTH, 3)
    assert assets.kp_pts.shape[0] >= 1000 and assets.descriptors.shape[1] == 128
    assert (tmp_path / "map.webp").exists() and (tmp_path / "map_sift_035.npz").exists()
```

- [ ] **Step 3: Run test to verify it fails**

Run: `.\.venv\Scripts\pytest.exe tests/test_config_and_assets.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker'`).

- [ ] **Step 4: Implement `tracker/config.py` and `tracker/map_assets.py` (plus `config.example.json`)**

- `default_minimap_roi(mon_w, mon_h)` computes the top-left circular minimap square from 16:9 proportional ratios measured from the user's real screenshot (`x ≈ 0.043 * mon_w`, `y ≈ 0.034 * mon_h`, `size ≈ 0.181 * mon_h` scaled by height for aspect-ratio invariance).
- `ensure_map_webp` downloads `MAP_URL` with standard `urllib.request`, validates decoded shape `(4096, 6144, 3)`, and saves atomically.
- `load_map_assets` computes grayscale + Scharr/Sobel edge map, resizes to `bigmap_scale=0.35`, extracts up to 12,000 SIFT features, caches `(kp_pts, descriptors)` to `map_sift_035.npz`, and reloads from `.npz` on subsequent runs.

- [ ] **Step 5: Run tests to verify they pass & commit**

Run: `.\.venv\Scripts\pytest.exe tests/test_config_and_assets.py -v`
Expected: 4 PASSED.
Commit: `git add .gitignore requirements.txt config.example.json tracker/__init__.py tracker/config.py tracker/map_assets.py tests/test_config_and_assets.py && git commit -m "feat: add config, coordinate transform, and map.webp asset cache"`

---

### Task 2: Big-Map Matcher & Golden Player Icon Detector

**Files:**
- Create: `tracker/bigmap_matcher.py`
- Test: `tests/test_bigmap_matcher.py`

**Interfaces:**
- Consumes: `MapAssets` from `tracker/map_assets.py`
- Produces in `tracker/bigmap_matcher.py`:
  - `BigMapMatch` dataclass (`matched: bool`, `map_x: float`, `map_y: float`, `scale: float`, `inliers: int`, `player_icon_found: bool`, `player_screen_xy: tuple[float, float] | None`)
  - `detect_golden_player_icon(bigmap_bgr: np.ndarray) -> tuple[float, float] | None`
  - `BigMapMatcher(assets: MapAssets)` with `match_frame(frame_bgr: np.ndarray, allow_center_fallback: bool = True) -> BigMapMatch`

- [ ] **Step 1: Write failing tests in `tests/test_bigmap_matcher.py`**

```python
from pathlib import Path
import cv2
import numpy as np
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
    assert res.matched and not res.player_icon_found
    assert abs(res.map_x - cx) < 15.0 and abs(res.map_y - cy) < 15.0

def test_real_bigmap_fixture_locks_golden_player_icon():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    img = cv2.imread(str(FIXTURE_BIGMAP))
    icon = detect_golden_player_icon(img)
    assert icon is not None
    res = matcher.match_frame(img, allow_center_fallback=False)
    assert res.matched and res.player_icon_found and res.inliers >= 25
    assert 3000 < res.map_x < 5000 and 500 < res.map_y < 2200

def test_gameplay_frame_is_not_mistaken_for_bigmap():
    assets = load_map_assets(DATA_DIR)
    matcher = BigMapMatcher(assets)
    img = cv2.imread(str(FIXTURE_GAMEPLAY))
    res = matcher.match_frame(img, allow_center_fallback=True)
    assert not res.matched
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\pytest.exe tests/test_bigmap_matcher.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.bigmap_matcher'`).

- [ ] **Step 3: Implement `tracker/bigmap_matcher.py`**

- Sample the central `65% × 65%` region of `frame_bgr` (resized to max width `960 px` for speed), extract SIFT features, run FLANN/BF ratio test (`0.72`), and fit `cv2.estimateAffinePartial2D(..., method=cv2.RANSAC, ransacReprojThreshold=5.0)`.
- Reject unless `inliers >= 20`, estimated rotation angle is within `±5°`, and scale is within `[0.15, 4.0]`.
- `detect_golden_player_icon`: search inside the central `80% × 80%` big-map area (avoiding top-left exploration counter and right zoom bar) for the compact bright-gold chevron surrounded by its dark square badge (HSV warm-gold mask + connected-component size/solidity/dark-surround scoring).
- If `player_icon_found`, map `player_screen_xy` through the affine transform to `map.webp` pixels; else if `allow_center_fallback`, map the full frame center `(W/2, H/2)`; else return `matched=False`.

- [ ] **Step 4: Run tests to verify they pass & commit**

Run: `.\.venv\Scripts\pytest.exe tests/test_bigmap_matcher.py -v`
Expected: 3 PASSED (including real user big-map fixture!).
Commit: `git add tracker/bigmap_matcher.py tests/test_bigmap_matcher.py && git commit -m "feat: add SIFT big-map matcher and golden player icon detector"`

---

### Task 3: Minimap Auto-Scale Calibration, Local Tracker & Heading Extractor

**Files:**
- Create: `tracker/minimap_tracker.py`
- Test: `tests/test_minimap_tracker.py`

**Interfaces:**
- Consumes: `MapAssets` from `tracker/map_assets.py`; `BigMapMatcher` (in real-fixture cross-check test)
- Produces in `tracker/minimap_tracker.py`:
  - `MinimapCalibration` dataclass (`success: bool`, `scale: float`, `mode: str`, `confidence: float`, `map_x: float`, `map_y: float`)
  - `MinimapTrackResult` dataclass (`valid: bool`, `map_x: float`, `map_y: float`, `heading_deg: float | None`, `confidence: float`, `used_scale: float`)
  - `build_annular_mask(size: int, inner_ratio: float = 0.20, outer_ratio: float = 0.80) -> np.ndarray`
  - `extract_center_heading(minimap_bgr: np.ndarray) -> float | None` (0° = North/Up, 90° = East/Right, 180° = South/Down, 270° = West/Left)
  - `MinimapTracker(assets: MapAssets)` with:
    - `calibrate(minimap_bgr: np.ndarray, anchor_x: float, anchor_y: float) -> MinimapCalibration`
    - `track(minimap_bgr: np.ndarray, prev_x: float, prev_y: float, scale: float, mode: str = "north_up", prev_heading: float | None = None, search_radius: int = 260) -> MinimapTrackResult`

- [ ] **Step 1: Write failing tests in `tests/test_minimap_tracker.py`**

```python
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
    assert cal.success and abs(cal.scale - (220.0 / 180.0)) < 0.08
    # Move +45x, -30y AND drift zoom by +7% (simulating mount/sprint zoom)
    nx, ny = cx + 45, cy - 30
    half = int(round(110 * 1.07))
    moved_patch = assets.bgr[ny - half : ny + half, nx - half : nx + half]
    moved_mini = cv2.resize(moved_patch, (180, 180))
    res = tracker.track(moved_mini, cx, cy, scale=cal.scale)
    assert res.valid and abs(res.map_x - nx) < 6.0 and abs(res.map_y - ny) < 6.0

def test_occluded_minimap_returns_low_confidence():
    assets = load_map_assets(DATA_DIR)
    tracker = MinimapTracker(assets)
    black = np.zeros((180, 180, 3), dtype=np.uint8)
    res = tracker.track(black, 3800.0, 1200.0, scale=1.2)
    assert not res.valid and res.confidence < 0.25

def test_real_minimap_agrees_with_real_bigmap_and_heading_is_south():
    assets = load_map_assets(DATA_DIR)
    big = BigMapMatcher(assets).match_frame(cv2.imread(str(FIXTURE_BIGMAP)), allow_center_fallback=False)
    assert big.matched
    game = cv2.imread(str(FIXTURE_GAMEPLAY))
    h, w = game.shape[:2]
    roi = default_minimap_roi(w, h)
    minimap = game[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width]
    tracker = MinimapTracker(assets)
    cal = tracker.calibrate(minimap, big.map_x, big.map_y)
    assert cal.success and cal.confidence >= 0.45
    assert abs(cal.map_x - big.map_x) < 18.0 and abs(cal.map_y - big.map_y) < 18.0
    heading = extract_center_heading(minimap)
    assert heading is not None and 150.0 <= heading <= 210.0  # facing South (~180 deg)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\pytest.exe tests/test_minimap_tracker.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.minimap_tracker'`).

- [ ] **Step 3: Implement `tracker/minimap_tracker.py`**

- `build_annular_mask`: circular ring mask (`uint8` 0/255) zeroing out outer compass border (`r > outer_ratio * R`) and central player chevron (`r < inner_ratio * R`).
- `calibrate`: crops a `900×900` window around `(anchor_x, anchor_y)` on `assets.gray` & `assets.edges`, sweeps coarse-to-fine scales `[0.5..2.2]` with masked `TM_CCOEFF_NORMED` (0.7 gray + 0.3 edge score), refines peak scale within `±0.08`, and returns best `(scale, map_x, map_y, confidence)`.
- `track`: crops `±search_radius` around `(prev_x, prev_y)`, runs masked `TM_CCOEFF_NORMED` at `scale`; if score < `0.58`, evaluates fallback micro-scales `[0.92 * scale, 1.08 * scale]` and takes best peak. If `mode == "rotating"`, tests small angle offsets around `prev_heading`. Returns `valid = score >= 0.42`.
- `extract_center_heading`: inspects central `28%` square of `minimap_bgr`, thresholds bright-gold pixels (`HSV`), finds the vector from the centroid/tail to the furthest sharp tip vertex (or PCA orientation disambiguated by the triangular base vs tip mass), converting image `(dx, dy)` to compass degrees `(math.degrees(math.atan2(dx, -dy)) % 360)`.

- [ ] **Step 4: Run tests to verify they pass & commit**

Run: `.\.venv\Scripts\pytest.exe tests/test_minimap_tracker.py -v`
Expected: 3 PASSED (including exact cross-check between the user's real big-map and real minimap screenshots!).
Commit: `git add tracker/minimap_tracker.py tests/test_minimap_tracker.py && git commit -m "feat: add annular minimap tracker, auto-scale calibration, and heading extractor"`

---

### Task 4: Navigation State Machine & Screen Capture Wrapper

**Files:**
- Create: `tracker/state_machine.py`, `tracker/capture.py`
- Test: `tests/test_state_machine.py`

**Interfaces:**
- Consumes: `AppConfig`, `px_to_leaflet`, `clamp_roi` (`tracker/config.py`); `BigMapMatch` (`tracker/bigmap_matcher.py`); `MinimapCalibration`, `MinimapTrackResult` (`tracker/minimap_tracker.py`)
- Produces in `tracker/state_machine.py`:
  - `PoseMessage` dataclass (`state: str`, `x: float`, `y: float`, `lat: float`, `lng: float`, `heading: float`, `confidence: float`, `mode: str`, `timestamp: int`, `to_dict() -> dict`)
  - `NavStateMachine(config: AppConfig, bigmap_matcher, minimap_tracker)` with:
    - `step(full_frame_bgr: np.ndarray | None, minimap_bgr: np.ndarray, now_ms: int) -> PoseMessage`
    - `handle_command(action: str) -> None` (`"lock_bigmap"`, `"toggle_pause"`, `"recalibrate_scale"`)
    - `state` property (`"idle" | "locking" | "calibrating" | "tracking" | "lost" | "paused"`)
- Produces in `tracker/capture.py`:
  - `ScreenCapturer(monitor_index: int = 1)` with `monitor_size() -> tuple[int, int]`, `grab_full() -> np.ndarray`, `grab_roi(roi: RoiRect) -> np.ndarray`, `close() -> None`

- [ ] **Step 1: Write failing tests in `tests/test_state_machine.py`**

```python
import numpy as np
from tracker.bigmap_matcher import BigMapMatch
from tracker.config import AppConfig
from tracker.minimap_tracker import MinimapCalibration, MinimapTrackResult
from tracker.state_machine import NavStateMachine

class FakeBigMap:
    def __init__(self, responses): self.responses = list(responses); self.calls = []
    def match_frame(self, frame, allow_center_fallback=True):
        self.calls.append(allow_center_fallback)
        return self.responses.pop(0) if self.responses else BigMapMatch(False, 0, 0, 1.0, 0, False, None)

class FakeMinimap:
    def __init__(self, cal, tracks): self.cal = cal; self.tracks = list(tracks)
    def calibrate(self, img, ax, ay): return self.cal
    def track(self, img, px, py, scale, mode="north_up", prev_heading=None, search_radius=260):
        return self.tracks.pop(0) if self.tracks else MinimapTrackResult(False, px, py, None, 0.1, scale)

def test_bigmap_two_frame_lock_then_calibrate_then_track():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    big = FakeBigMap([
        BigMapMatch(True, 3000.0, 1000.0, 1.0, 50, True, (500, 300)),
        BigMapMatch(True, 3004.0, 1002.0, 1.0, 52, True, (500, 300)),
        BigMapMatch(False, 0, 0, 1.0, 0, False, None),  # big map closed
    ])
    mini = FakeMinimap(
        MinimapCalibration(True, 1.2, "north_up", 0.85, 3003.0, 1001.0),
        [MinimapTrackResult(True, 3023.0, 1011.0, 180.0, 0.88, 1.2)],
    )
    sm = NavStateMachine(AppConfig(), big, mini)
    assert sm.step(dummy, dummy, 1000).state == "locking"
    assert sm.step(dummy, dummy, 1200).state == "locking"  # confirmed, waiting for close
    assert sm.step(dummy, dummy, 1400).state == "tracking"  # closed -> calibrated -> tracking
    pose = sm.step(None, dummy, 1600)
    assert pose.state == "tracking" and pose.x > 3003.0 and pose.lat == 4096.0 - pose.y

def test_panned_bigmap_without_player_icon_does_not_overwrite_tracking():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    # Already tracking; periodic bigmap poll calls match_frame(allow_center_fallback=False)
    big = FakeBigMap([BigMapMatch(False, 0, 0, 1.0, 0, False, None)])
    mini = FakeMinimap(None, [MinimapTrackResult(True, 3010.0, 1005.0, 90.0, 0.8, 1.2)])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), big, mini)
    sm.force_locked_for_test(3000.0, 1000.0)
    pose = sm.step(dummy, dummy, 5000)
    assert big.calls == [False]
    assert pose.state == "tracking" and abs(pose.x - 3004.5) < 1.0

def test_occlusion_enters_lost_and_rejects_jump():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    tracks = [
        MinimapTrackResult(True, 3500.0, 1000.0, 90.0, 0.85, 1.2),  # impossible +500px jump -> rejected
        *[MinimapTrackResult(False, 3000.0, 1000.0, None, 0.12, 1.2) for _ in range(5)],
    ]
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(None, tracks))
    sm.force_locked_for_test(3000.0, 1000.0)
    p1 = sm.step(None, dummy, 1000)
    assert p1.x == 3000.0 and p1.state == "tracking"
    for i in range(5):
        p = sm.step(None, dummy, 1200 + i * 200)
    assert p.state == "lost" and p.x == 3000.0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\pytest.exe tests/test_state_machine.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.state_machine'`).

- [ ] **Step 3: Implement `tracker/state_machine.py` and `tracker/capture.py`**

- Enforce:
  - `IDLE`/`LOST`/manual-relock calls `bigmap_matcher.match_frame(full, allow_center_fallback=True)`.
  - Background `TRACKING` big-map checks strictly call `allow_center_fallback=False` (only relock when golden player icon is positively detected).
  - 2 consistent big-map frames (`dist < 25 px`) confirm anchor; as soon as big map closes (`not matched`), run `minimap_tracker.calibrate` (or reuse persisted `config.minimap_scale` after verifying confidence) and enter `tracking`.
  - Reject single-frame jump `> config.max_jump_px`; increment miss counter; 5 consecutive misses → `lost` while holding last valid `(x, y)`.
  - Smooth `(x, y)` with `ema_alpha` and circular smooth `heading` via `atan2(sin, cos)`.
- `ScreenCapturer` uses `mss.mss()`, handles multi-monitor negative coordinates by adding `mon["left"]`, `mon["top"]` to clamped ROI coordinates, and returns BGR `np.ndarray`.

- [ ] **Step 4: Run tests to verify they pass & commit**

Run: `.\.venv\Scripts\pytest.exe tests/test_state_machine.py -v`
Expected: 3 PASSED.
Commit: `git add tracker/state_machine.py tracker/capture.py tests/test_state_machine.py && git commit -m "feat: add nav state machine and mss screen capturer"`

---

### Task 5: Local WebSocket/HTTP Server, Debug Dashboard, ROI Selector & Launchers

**Files:**
- Create: `tracker/server.py`, `tracker/static/debug.html`, `tracker/roi_selector.py`
- Create: `安装依赖.bat`, `框选小地图.bat`, `启动导航.bat`
- Test: `tests/test_server_ws.py`

**Interfaces:**
- Consumes: `AppConfig`, `load_config`, `save_config` (`tracker/config.py`); `load_map_assets` (`tracker/map_assets.py`); `BigMapMatcher`, `MinimapTracker`, `NavStateMachine`, `ScreenCapturer`
- Produces in `tracker/server.py`:
  - `create_app(state_machine: NavStateMachine, frame_provider=None) -> web.Application`
  - Endpoints on `127.0.0.1:18765`:
    - `GET /ws` — WebSocket broadcasting `PoseMessage.to_dict()` and accepting `{"type":"command","action":...}`
    - `GET /debug` — serves `tracker/static/debug.html`
    - `GET /api/state` — latest JSON pose + config summary
    - `GET /api/frame.jpg` — latest captured minimap ROI JPEG (with annular overlay) for user visual verification
    - `POST /api/command` — HTTP fallback for `lock_bigmap` / `toggle_pause` / `recalibrate_scale`
  - `python -m tracker.server` CLI entrypoint (supports `--replay-bigmap` / `--replay-gameplay` for deterministic smoke testing)
- Produces in `tracker/roi_selector.py`:
  - `python -m tracker.roi_selector` — fullscreen translucent Tkinter canvas over the target monitor where dragging a box saves a square `minimap_roi` to `config.json`.

- [ ] **Step 1: Write failing tests in `tests/test_server_ws.py`**

```python
import pytest
from aiohttp.test_utils import TestClient, TestServer
from tracker.config import AppConfig
from tracker.state_machine import NavStateMachine
from tracker.server import create_app

class DummyBig:
    def match_frame(self, *a, **kw): ...
class DummyMini:
    def calibrate(self, *a, **kw): ...
    def track(self, *a, **kw): ...

@pytest.mark.asyncio
async def test_ws_broadcast_and_debug_endpoints():
    sm = NavStateMachine(AppConfig(), DummyBig(), DummyMini())
    sm.force_locked_for_test(3200.0, 1500.0)
    app = create_app(sm)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/state")
        assert r.status == 200
        data = await r.json()
        assert data["state"] == "tracking" and data["lng"] == 3200.0 and data["lat"] == 2596.0
        dbg = await client.get("/debug")
        assert dbg.status == 200 and "白银之城" in await dbg.text()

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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\pytest.exe tests/test_server_ws.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.server'`).

- [ ] **Step 3: Implement `tracker/server.py`, `tracker/static/debug.html`, `tracker/roi_selector.py`, and the three `.bat` scripts**

- `server.py`: binds strictly to `127.0.0.1:18765`, runs async capture/tracking task at `track_hz` (with periodic full-frame grab every `0.8s` when `idle`/`lost` and `1.5s` when `tracking`), pushes pose JSON to all WS clients, handles invalid JSON gracefully without disconnecting, and caches latest annotated minimap JPEG bytes in memory for `/api/frame.jpg`.
- `debug.html`: displays live `/api/frame.jpg`, state badge, `(x, y)` / `(lat, lng)`, heading, confidence bar, and buttons for `大地图重锁`, `暂停/继续`, `重新标定比例`.
- `roi_selector.py`: fullscreen borderless Tkinter overlay (DPI-aware via `ctypes.windll.shcore.SetProcessDpiAwareness(2)`) showing current default box + mouse drag to draw square ROI, Enter/Click-Save writes `config.json`.
- `.bat` scripts: UTF-8 (`chcp 65001`), clear Chinese instructions, zero admin requirement.

- [ ] **Step 4: Run tests to verify they pass & commit**

Run: `.\.venv\Scripts\pytest.exe tests/test_server_ws.py -v`
Expected: 2 PASSED.
Commit: `git add tracker/server.py tracker/static/debug.html tracker/roi_selector.py 安装依赖.bat 框选小地图.bat 启动导航.bat tests/test_server_ws.py && git commit -m "feat: add aiohttp WS server, debug dashboard, ROI selector, and bat launchers"`

---

### Task 6: Chrome/Edge MV3 Browser Extension for `gucia-library.pages.dev`

**Files:**
- Create: `extension/manifest.json`, `extension/nav_core.js`, `extension/page_hook.js`, `extension/content_bridge.js`, `extension/hud.css`, `extension/icons/icon16.png`, `extension/icons/icon48.png`, `extension/icons/icon128.png`
- Test: `tests/test_extension_logic.mjs`

**Interfaces:**
- Consumes: WS JSON protocol `{type: "pose", state, x, y, lat, lng, heading, confidence, mode, timestamp}` and command `{type: "command", action}` from Task 5.
- Produces in `extension/nav_core.js` (zero-build classic JS compatible with MV3 `content_scripts`, exposing `globalThis.__SP_NAV_CORE__` and `if (typeof module !== "undefined") module.exports = ...` so `node --test` can load it via `createRequire`):
  - `NavController(deps)`: manages `autoFollow`, `trailSegments` (splits new segment when jump > `200 px`, caps total points at `300`, ignores movement `< 8 px`), viewport deadzone check (`15%`), `onUserDragStart()` pausing auto-follow, `recenter()`, `clearTrail()`, `getTrailSegments()`.
  - `nextReconnectDelayMs(attempt: number) -> number` (capped exponential backoff `1000..8000 ms`).
  - `computeHudPlacement({ sewerDrawerOpen: boolean, mapAttached: boolean }) -> { dockSide: "left" | "right", showReloadBanner: boolean }`.
- Produces in `extension/page_hook.js` (`MAIN` world, `run_at: document_start`):
  - Intercepts `window.L` via property getter/setter and wraps `L.Map.prototype.initialize` to capture the live `L.Map` instance; renders golden SVG directional `L.marker` (gray when `lost`/`paused`) and `L.polyline` trail segments; listens for `dragstart` and `window.postMessage` events from `content_bridge.js`.
- Produces in `extension/content_bridge.js` (`ISOLATED` world):
  - Connects to `ws://127.0.0.1:18765/ws` with exponential backoff (`1s → 8s`), renders draggable Chinese HUD pill (auto-avoiding `.bp-world.shown` sewer drawer), binds `Alt+C` to recenter + resume auto-follow, and shows one-click reload prompt if `page_hook.js` reports late attach.

- [ ] **Step 1: Write failing tests in `tests/test_extension_logic.mjs`**

```javascript
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
const { NavController, nextReconnectDelayMs, computeHudPlacement } = createRequire(import.meta.url)("../extension/nav_core.js");

test("trail splits on large jump and ignores tiny jitter", () => {
  const pans = [];
  const nav = new NavController({ panTo: (lat, lng) => pans.push([lat, lng]) });
  nav.applyPose({ state: "tracking", lat: 2000, lng: 3000, heading: 90, confidence: 0.8 });
  nav.applyPose({ state: "tracking", lat: 2002, lng: 3002, heading: 90, confidence: 0.8 }); // < 8px ignored
  nav.applyPose({ state: "tracking", lat: 2020, lng: 3000, heading: 0, confidence: 0.8 });
  nav.applyPose({ state: "tracking", lat: 2500, lng: 3500, heading: 45, confidence: 0.9 }); // > 200px jump -> new segment
  assert.equal(nav.getTrailSegments().length, 2);
  assert.equal(nav.getTrailSegments()[0].length, 2);
  assert.equal(nav.getTrailSegments()[1].length, 1);
});

test("dragstart pauses autoFollow and recenter resumes it", () => {
  const pans = [];
  const nav = new NavController({ panTo: (lat, lng) => pans.push([lat, lng]) });
  nav.onUserDragStart();
  assert.equal(nav.autoFollow, false);
  nav.applyPose({ state: "tracking", lat: 2100, lng: 3100, heading: 180, confidence: 0.85 });
  assert.equal(pans.length, 0);
  nav.recenter();
  assert.equal(nav.autoFollow, true);
  assert.equal(pans.length, 1);
});

test("ws reconnect backoff and late attach / sewer drawer avoidance", () => {
  assert.equal(nextReconnectDelayMs(0), 1000);
  assert.equal(nextReconnectDelayMs(10), 8000);
  const posClosed = computeHudPlacement({ sewerDrawerOpen: false, mapAttached: false });
  assert.equal(posClosed.showReloadBanner, true);
  assert.equal(posClosed.dockSide, "right");
  const posOpen = computeHudPlacement({ sewerDrawerOpen: true, mapAttached: true });
  assert.equal(posOpen.dockSide, "left");
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test tests/test_extension_logic.mjs`
Expected: FAIL (`ERR_MODULE_NOT_FOUND`).

- [ ] **Step 3: Implement `extension/manifest.json`, `extension/nav_core.js`, `extension/page_hook.js`, `extension/content_bridge.js`, `extension/hud.css`, and generate `extension/icons/*.png`**

- Ensure `manifest.json` uses `"manifest_version": 3`, two `content_scripts` entries (`page_hook.js` with `"world": "MAIN", "run_at": "document_start"`; `content_bridge.js` + `hud.css` with `"run_at": "document_idle"`), matching strictly `https://gucia-library.pages.dev/*`, and minimal permissions (no `<all_urls>`, no `tabs`, no `cookies`).
- Generate clean golden-compass PNG icons (`16`, `48`, `128`) using Pillow in Python.

- [ ] **Step 4: Run tests to verify they pass & commit**

Run: `node --test tests/test_extension_logic.mjs`
Expected: 3 PASSED.
Commit: `git add extension tests/test_extension_logic.mjs && git commit -m "feat: add MV3 Chrome/Edge extension for gucia-library.pages.dev"`

---

### Task 7: End-to-End Real-Screenshot Replay & Verification

**Files:**
- Create: `README.md` (concise Chinese usage guide: install deps, select minimap ROI, load unpacked extension in Chrome/Edge, start navigation, FAQ)
- Test: Full pytest + Node test suite + live replay smoke test (`python -m tracker.server --replay-bigmap tests/fixtures/real_bigmap.jpg --replay-gameplay tests/fixtures/real_gameplay.jpg`)

**Interfaces:**
- Consumes: All modules from Tasks 1–6.

- [ ] **Step 1: Run complete Python & Node automated test suites**

Run:
```powershell
.\.venv\Scripts\pytest.exe -v
node --test tests/test_extension_logic.mjs
```
Expected: All Python tests and all Node extension tests PASS (0 failures, 0 skipped).

- [ ] **Step 2: Run real-screenshot end-to-end replay verification**

Run local server in replay mode feeding `real_bigmap.jpg` (2 frames) followed by `real_gameplay.jpg` (3 frames), connect an async test WS client to `ws://127.0.0.1:18765/ws`, and verify:
- Server transitions `idle → locking → tracking`
- Final emitted `(lat, lng)` lands in the exact 临河区/教堂北区 border where the user's golden player chevron sits, with `heading` ≈ `180° ± 30°` and `confidence >= 0.45`
- `/debug` returns HTTP 200 and `/api/frame.jpg` returns a valid JPEG (`> 1000` bytes).

- [ ] **Step 3: Write `README.md` and commit final polish**

Commit: `git add README.md && git commit -m "docs: add Chinese setup and usage guide"`
