# 《白银之城》一体化桌面控制台与手机无线副屏 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a single-entry native Windows desktop control center (`白银之城导航.bat` → `tracker/desktop_app.py`) with a unified responsive local map (`/map` for zero-extension PC secondary monitors & mobile PWA), hot-toggleable LAN phone pairing, live multi-device progress sync + native Gucia JSON import/export, and automatic ETag-based upstream map/marker sync from `gucia-library.pages.dev`.

**Architecture:** One background `NavEngineService` runs the existing 4Hz WinRT WGC CV tracker and aiohttp server with `127.0.0.1:18765` always bound and an optional hot-bound `<LAN_IP>:18765` `TCPSite` toggled from a dark-gold Tkinter+Pillow desktop window. Both PC browsers and LAN phones render the same Canvas-accelerated Leaflet `/map` app backed by ETag-synced local Gucia assets (`data/mobile_cache/`), shared `extension/nav_core.js` + `extension/batch_core.js`, and a thread-safe `ProgressStore` (`data/progress.json`) that broadcasts live WebSocket updates across all clients.

**Tech Stack:** Python 3.14 (`.venv`), `aiohttp`, `segno`, `Pillow` (`ImageTk`), `tkinter`, `opencv-python`, `dxcam[winrt]` / `mss`, Leaflet 1.9.4 (runtime-cached), Vanilla ES6 JS, `pytest` + `pytest-asyncio`, Node.js `node:test`.

**Spec:** `docs/superpowers/specs/2026-12-23-unified-desktop-mobile-nav-design.md`

## Global Constraints

- Pure visual screen capture ONLY (zero memory reading, DLL injection, global keyboard hooks, or game HWND probing).
- Never bundle `gucia-library.pages.dev` `map.webp`, `data.js`, or Leaflet into the repo or shareable zip; download at runtime with `User-Agent: SilverPalaceNav/1.0` and visibly keep attribution `Gucia Library · 五号 Hyperlayer (MulanPSL-1.0)`.
- `POINT_ID_SCHEME = "region-blocks-v1"` (verified against live `gucia-library.pages.dev/progress.js`).
- `map.webp` CV invariant remains strictly `6144×4096`; reject mismatched dimensions safely on upstream update.
- Default startup listens ONLY on `127.0.0.1:18765`; LAN binding is strictly opt-in via UI toggle or `--lan` with two-tier auth (`16-char lan_token` + ephemeral `6-digit pair_code`).
- LAN permission boundary is enforced strictly by loopback vs non-loopback IP (never viewport width): LAN allows toggle, batch/undo, export JSON, `lock_bigmap`, `toggle_pause`; LAN forbids `import`, `clear`, `recalibrate_scale`, `/qr`, `/api/lan/rotate`, `/api/assets/refresh`.
- All `.bat` files MUST use strict Windows CRLF (`\r\n`) and pure ASCII flow control (no Chinese inside `if (...)` blocks).
- Existing `extension/` Chrome/Edge MV3 integration with `127.0.0.1:18765/ws` and `/assets/map.webp` MUST keep working cleanly.

## Review Focus

- **iOS Home Screen pairing & brute-force lockout**: `POST /api/pair` locks out a LAN IP after 5 consecutive failures for 60s and rotates the 6-digit `pair_code` after 10 global failures; valid pairing sets `HttpOnly` Cookie and unlocks `/ws` + `/api/progress` (pinned in Task 4).
- **Lossless indoor/sewer IDs & `__notes` round-trip**: Importing a Gucia backup containing indoor/provisional IDs and `__notes`, toggling surface markers, then exporting back to Gucia preserves every indoor ID and `__notes` while keeping the surface UI counter strictly scoped to surface markers (pinned in Task 3).
- **Offline boot & upstream failure resilience**: Launching without network or receiving HTTP 403/500 during ETag sync keeps cached `data.js`/`map.webp` intact and never blocks startup or navigation (pinned in Task 2).
- **Upstream `map.webp` dimension mismatch**: If upstream returns an image whose shape is not `(4096, 6144, 3)`, ETag sync rejects replacement, preserves the previous valid `data/map.webp`, and returns a warning message (pinned in Task 2).
- **Hot LAN toggle / token rotation without disrupting loopback**: Rotating `lan_token` or disabling LAN immediately disconnects all non-loopback LAN WebSockets while loopback PC `/map` and extension WebSockets stay connected uninterrupted (pinned in Task 4).

---

### Task 1: Config Extension, LAN IP Detection & QR Utilities

**Files:**
- Modify: `requirements.txt`
- Modify: `tracker/config.py`
- Create: `tracker/lan_utils.py`
- Test: `tests/test_lan_utils.py`, `tests/test_config_and_assets.py`

**Interfaces:**
- Consumes: `tracker/config.py` (`AppConfig`, `load_config`, `save_config`)
- Produces:
  - `AppConfig.lan_token: str | None = None` and `ensure_lan_token(cfg: AppConfig, config_path: Path | None = None) -> str` in `tracker/config.py`
  - `is_loopback_ip(remote: str | None) -> bool`
  - `filter_and_rank_lan_ips(candidates: list[str], primary_ip: str | None = None) -> list[str]`
  - `detect_lan_ipv4_candidates() -> list[str]`
  - `generate_lan_token() -> str` (16-char URL-safe)
  - `generate_pair_code() -> str` (6-digit numeric string `"000000"`–`"999999"`)
  - `render_qr_svg(content: str) -> str`
  - `render_qr_pil(content: str, scale: int = 6, border: int = 2) -> Image.Image`
  - `render_qr_terminal(content: str) -> str`

- [ ] **Step 1: Add `segno>=1.6.0` to `requirements.txt` and install in `.venv`**

Run: `& ".venv\Scripts\pip.exe" install "segno>=1.6.0"`
Expected: `Successfully installed segno-...`

- [ ] **Step 2: Write failing tests for `lan_token` config compatibility and `lan_utils`**

In `tests/test_config_and_assets.py`, add test verifying old `config.json` without `lan_token` loads cleanly as `None`, and `ensure_lan_token(cfg, path)` creates a 16-char URL-safe token and persists it across reload.
In `tests/test_lan_utils.py`, write tests for:
- `test_is_loopback_ip`: `"127.0.0.1"`, `"::1"`, `"::ffff:127.0.0.1"` → `True`; `"192.168.0.10"`, `""`, `None` → `False`.
- `test_filter_and_rank_lan_ips`: filters `"127.0.0.1"`, `"169.254.10.2"`, `"8.8.8.8"`, deduplicates, puts `primary_ip` first, ranks `192.168.*` and `10.*` ahead of virtual-common `172.16-31.*`.
- `test_tokens_and_qr_renderers`: `len(generate_lan_token()) == 16`, `re.fullmatch(r"\d{6}", generate_pair_code())`, `render_qr_svg("http://192.168.0.5:18765/map?token=abc")` contains `<svg`, `render_qr_pil(...)` returns PIL `Image` with width == height >= 100, `render_qr_terminal(...)` returns non-empty multi-line string.

- [ ] **Step 3: Run tests to verify failure**

Run: `& ".venv\Scripts\pytest.exe" tests/test_lan_utils.py tests/test_config_and_assets.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.lan_utils'` / missing `lan_token`).

- [ ] **Step 4: Implement `lan_token` in `tracker/config.py` and `tracker/lan_utils.py`**

Add `lan_token: str | None = None` to `AppConfig`, preserve in `load_config`/`save_config`, add `ensure_lan_token`. Implement `tracker/lan_utils.py` using stdlib `ipaddress`, `socket`, `secrets`, `io`, `PIL.Image`, and `segno`.

- [ ] **Step 5: Run tests and verify pass**

Run: `& ".venv\Scripts\pytest.exe" tests/test_lan_utils.py tests/test_config_and_assets.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```powershell
git add requirements.txt tracker/config.py tracker/lan_utils.py tests/test_lan_utils.py tests/test_config_and_assets.py
git commit -m "feat: add lan_token config and LAN IP / QR utilities"
```

---

### Task 2: Upstream Asset Sync & ETag Cache Manager + Hot CV Asset Swap

**Files:**
- Create: `tracker/mobile_assets.py`
- Modify: `tracker/map_assets.py`
- Modify: `tracker/bigmap_matcher.py`
- Modify: `tracker/minimap_tracker.py`
- Test: `tests/test_mobile_assets.py`

**Interfaces:**
- Consumes: `tracker/map_assets.py` (`MAP_WIDTH`, `MAP_HEIGHT`, `MapAssets`, `_imread_unicode`, `load_map_assets`)
- Produces:
  - `ASSET_SPECS` (`data.js`, `leaflet.js`, `leaflet.css`, `map.webp` with exact `gucia-library.pages.dev` URLs and `User-Agent: SilverPalaceNav/1.0`)
  - `parse_marker_ids_from_data_js(js_text: str) -> tuple[set[str], set[str]]` returning `(all_ids, surface_ids)`
  - `@dataclass class AssetSyncResult(updated_files: list[str], checked_at: float, offline: bool, warning: str | None, all_marker_ids: set[str], surface_marker_ids: set[str], etags: dict[str, str])`
  - `class MobileAssetManager(data_dir: Path, base_url: str = "https://gucia-library.pages.dev", fetcher: Callable | None = None)` with:
    - `cache_dir -> Path` (`data_dir / "mobile_cache"`)
    - `get_asset_path(name: str) -> Path`
    - `get_etag(name: str) -> str | None`
    - `get_marker_sets() -> tuple[set[str], set[str]]`
    - `ensure_local_cache() -> AssetSyncResult` (downloads missing files; offline-safe)
    - `sync_upstream(force: bool = False) -> AssetSyncResult` (conditional `If-None-Match` ETag check; `304` zero-transfer; `200` validates & atomically replaces; rejects non-`6144×4096` `map.webp` safely with warning; silent offline fallback preserving cache)
  - `BigMapMatcher.update_assets(assets: MapAssets) -> None` (thread-safe swap of `assets` + re-trained FLANN)
  - `MinimapTracker.update_assets(assets: MapAssets) -> None` (thread-safe swap of `assets`)

- [ ] **Step 1: Write failing tests in `tests/test_mobile_assets.py`**

Write tests with a deterministic fake HTTP fetcher (zero live internet dependency in unit tests):
- `test_parse_marker_ids_from_data_js_splits_surface_and_indoor`: parses sample `data.js` containing normal, `indoor: true`, and `provisional: true` entries → `all_ids` has all 3, `surface_ids` has only the normal marker.
- `test_sync_upstream_304_not_modified_keeps_files`: initial download stores ETag in `meta.json`; second `sync_upstream()` sends `If-None-Match`, gets `304`, returns `updated_files == []`, `offline is False`.
- `test_sync_upstream_200_updates_data_js_atomically`: second call returns `200` with new ETag and extra marker → replaces `data.js`, updates `meta.json`, returns `updated_files == ["data.js"]` and new `surface_marker_ids`.
- `test_sync_upstream_rejects_wrong_dimension_map_webp`: existing valid `6144×4096` (or mock validated) `map.webp` is preserved when upstream returns a `1024×1024` WebP, and `result.warning` is non-empty mentioning尺寸/size.
- `test_sync_upstream_offline_error_preserves_cache`: fetcher raising `URLError`/`TimeoutError` returns `offline is True` and leaves existing cached `data.js` untouched.

- [ ] **Step 2: Run test to verify failure**

Run: `& ".venv\Scripts\pytest.exe" tests/test_mobile_assets.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.mobile_assets'`).

- [ ] **Step 3: Implement `tracker/mobile_assets.py` and `update_assets` hooks**

Implement `MobileAssetManager` with `User-Agent: SilverPalaceNav/1.0`, atomic `.tmp` replace, `meta.json` persistence, JSON extraction of `markersData = [...]` via `json.JSONDecoder.raw_decode` at the `markersData` assignment (zero regex fragility on nested braces!), and strict `6144×4096` validation on `map.webp` (plus SIFT `.npz` invalidation when `map.webp` actually changes). Add lock-protected `update_assets(assets)` to `BigMapMatcher` and `MinimapTracker`.

- [ ] **Step 4: Run tests to verify pass**

Run: `& ".venv\Scripts\pytest.exe" tests/test_mobile_assets.py tests/test_bigmap_matcher.py tests/test_minimap_tracker.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add tracker/mobile_assets.py tracker/map_assets.py tracker/bigmap_matcher.py tracker/minimap_tracker.py tests/test_mobile_assets.py
git commit -m "feat: add ETag-based upstream asset sync manager and hot CV asset swap"
```

---

### Task 3: Unified Progress Store & Lossless Gucia Library Interop

**Files:**
- Create: `tracker/progress_store.py`
- Test: `tests/test_progress_store.py`

**Interfaces:**
- Consumes: none (standalone stdlib `json`, `threading`, `time`, `pathlib`)
- Produces:
  - `POINT_ID_SCHEME = "region-blocks-v1"`
  - `class ProgressValidationError(ValueError)`
  - `@dataclass(frozen=True) class ImportSummary(mode: str, imported_true: int, total_collected: int, notes_count: int)`
  - `class ProgressStore(path: Path)` with thread-safe atomic persistence (`data/progress.json`):
    - `get_snapshot(surface_ids: set[str] | None = None) -> dict[str, Any]` (`collected: list[str]`, `notes: dict[str, str]`, `surface_collected_count: int`, `surface_total: int`, `updated_at: float`)
    - `set_single(marker_id: str, collected: bool) -> dict[str, Any]`
    - `apply_batch(updates: dict[str, bool]) -> dict[str, Any]`
    - `clear_all() -> dict[str, Any]`
    - `export_gucia_json(all_known_ids: set[str] | None = None) -> dict[str, Any]`
    - `import_gucia_json(raw: Any, mode: str = "merge") -> ImportSummary`

- [ ] **Step 1: Write failing tests in `tests/test_progress_store.py`**

Tests covering:
- `test_single_batch_clear_and_atomic_reload`: toggle, batch update, reload from disk, clear.
- `test_lossless_indoor_ids_and_notes_roundtrip_with_surface_counter`: import Gucia JSON containing 1 surface ID (`BC0901: True`), 1 indoor ID (`IN0101: True`), 1 uncollected (`SF0208: False`), and `__notes: {"BC0901": "屋顶", "IN0101": "下水道"}`. Verify `get_snapshot(surface_ids={"BC0901", "SF0208"})` reports `surface_collected_count == 1`, `surface_total == 2` (indoor ID does NOT inflate surface count). Toggle `SF0208` to `True`, then `export_gucia_json(all_known_ids={"BC0901", "SF0208", "IN0101"})` → verify `__idScheme == "region-blocks-v1"`, `IN0101 is True`, `BC0901 is True`, `SF0208 is True`, `__notes == {"BC0901": "屋顶", "IN0101": "下水道"}`.
- `test_import_merge_vs_replace`: `merge` keeps existing `True` even if import has `False` and merges notes; `replace` overwrites existing collected set & notes.
- `test_export_offline_fallback_without_known_ids`: `export_gucia_json(None)` still outputs valid `region-blocks-v1` dict containing stored IDs.
- `test_import_rejects_invalid_scheme_or_types`: wrong `__idScheme`, non-boolean value `"yes"`, non-string `__notes` entry raise `ProgressValidationError` without mutating stored data.

- [ ] **Step 2: Run test to verify failure**

Run: `& ".venv\Scripts\pytest.exe" tests/test_progress_store.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.progress_store'`).

- [ ] **Step 3: Implement `tracker/progress_store.py`**

Use `threading.RLock`, atomic `.tmp` write with `replace()`, strict schema validation matching `gucia-library.pages.dev/progress.js`.

- [ ] **Step 4: Run test to verify pass**

Run: `& ".venv\Scripts\pytest.exe" tests/test_progress_store.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add tracker/progress_store.py tests/test_progress_store.py
git commit -m "feat: add thread-safe ProgressStore with lossless Gucia JSON interop"
```

---

### Task 4: Unified Server Auth, Pairing, Live Sync & Hot LAN Service (`NavEngineService`)

**Files:**
- Modify: `tracker/capture.py` (add `list_monitors()`)
- Modify: `tracker/server.py`
- Test: `tests/test_server_lan_and_sync.py` (and verify `tests/test_server_ws.py` stays green)

**Interfaces:**
- Consumes: `tracker/lan_utils.py`, `tracker/mobile_assets.py`, `tracker/progress_store.py`, `tracker/config.py`, `tracker/capture.py`
- Produces:
  - `list_monitors() -> list[dict[str, int]]` in `tracker/capture.py`
  - `class LanAuthManager(lan_token: str)` with `pair_code`, `verify_token(candidate)`, `attempt_pair(code, remote_ip) -> tuple[bool, str]`, `rotate() -> tuple[str, str]` (5 fails/IP → 60s lockout; 10 global fails → regenerate `pair_code`)
  - Updated `create_app(..., progress_store: ProgressStore | None = None, asset_manager: MobileAssetManager | None = None, auth_manager: LanAuthManager | None = None, on_progress_change: Callable | None = None, on_refresh_assets: Callable | None = None, on_rotate_lan: Callable | None = None)` with:
    - `GET /map` and `GET /mobile` (serve unified responsive map HTML; if non-loopback and valid `?token=`, set `HttpOnly` Cookie `sp_nav_token`; if non-loopback and unauthenticated, still serve page with pairing gate so JS renders pairing form without leaking private APIs)
    - `POST /api/pair`, `POST /api/logout`, loopback-only `POST /api/lan/rotate`, loopback-only `GET /qr`, loopback-only `POST /api/assets/refresh`
    - `GET /mobile/manifest.webmanifest`, `GET /mobile/icon-192.png`, `GET /mobile/vendor/{filename}` (`leaflet.js`, `leaflet.css`, `data.js`, `nav_core.js`, `batch_core.js` with `Cache-Control: no-cache` + `ETag`)
    - `GET /api/meta` (returns `capabilities: { is_loopback, can_import, can_clear, can_refresh_assets, can_recalibrate }`, `etags`, `surface_total`, `lan_enabled`, `clients`)
    - `GET /api/progress`, `GET /api/progress/export`, `POST /api/progress` (`action: "toggle" | "batch" | "import" | "clear"`, with `import`/`clear` strictly loopback-only)
    - Broadcast helpers on `app`: `broadcast_progress()`, `broadcast_assets_updated(files, version)`, `disconnect_lan_websockets()`
  - `class NavEngineService(config_path: Path, data_dir: Path)` running aiohttp `AppRunner` + tracker loop on a dedicated background asyncio thread with thread-safe methods for desktop GUI:
    - `start_async(on_ready=..., on_status=...)`, `stop()`
    - `enable_lan(ip: str) -> dict[str, Any]`, `disable_lan() -> None`, `switch_lan_ip(ip: str) -> dict[str, Any]`, `rotate_lan() -> dict[str, Any]`
    - `update_roi(roi: RoiRect) -> None`, `switch_monitor(monitor_index: int) -> None`, `send_command(action: str) -> None`
    - `refresh_assets() -> AssetSyncResult`
    - `get_ui_snapshot() -> dict[str, Any]` (state, pose, scale, backend, loopback/lan client counts, annotated minimap PIL/BGR frame, progress counts, lan status)

- [ ] **Step 1: Write failing tests in `tests/test_server_lan_and_sync.py`**

Tests covering:
- `test_lan_auth_blocks_unauthenticated_non_loopback_and_allows_after_pair`: simulate non-loopback request (via monkeypatched `_is_loopback_request` or `X-Test` hook—better: pass injectable `loopback_checker` to `create_app` so tests never need ugly monkeypatching!) → `GET /api/progress`, `GET /ws`, `GET /assets/map.webp`, `GET /mobile/vendor/data.js`, `GET /qr` return `401`/`403`; `POST /api/pair` with valid 6-digit `pair_code` sets `HttpOnly` `sp_nav_token` Cookie → subsequent `GET /api/progress` (`200`) and `/ws` connect cleanly.
- `test_pair_rate_limiting_lockout_and_global_rotation`: 5 wrong codes from same IP → 6th returns `429` even with correct code; 10 wrong codes across IPs rotates `auth_manager.pair_code`.
- `test_lan_permission_boundary_blocks_import_clear_recalibrate_rotate`: authenticated LAN client CAN toggle/batch `/api/progress`, `GET /api/progress/export`, and send `lock_bigmap`/`toggle_pause`; MUST get `403` on `import`, `clear`, `recalibrate_scale` (both HTTP and WS), `/qr`, `/api/lan/rotate`, `/api/assets/refresh`; `/api/meta` reports `can_import: False, can_clear: False`.
- `test_rotate_and_logout_kicks_lan_ws_but_keeps_loopback_ws`: connect 1 loopback WS and 1 LAN WS; call loopback `POST /api/lan/rotate` → LAN WS closes immediately, loopback WS stays open and receives next pose/progress update; `POST /api/logout` clears `sp_nav_token` cookie without mutating `lan_token`.
- `test_progress_update_broadcasts_progress_sync_over_ws`: `POST /api/progress` (`toggle`) broadcasts `{"type": "progress_sync", ...}` to all connected WS clients.
- `test_cli_lan_flag_backwards_compat`: verify existing `tests/test_server_ws.py` continues passing unchanged.

- [ ] **Step 2: Run tests to verify failure**

Run: `& ".venv\Scripts\pytest.exe" tests/test_server_lan_and_sync.py tests/test_server_ws.py -v`
Expected: FAIL (`ImportError` / missing endpoints).

- [ ] **Step 3: Implement `list_monitors` in `tracker/capture.py` and server/service upgrades in `tracker/server.py`**

Keep `create_app` backwards-compatible with existing tests (optional new kwargs with sensible defaults; `loopback_checker` defaults to `is_loopback_ip(request.remote)`). Implement `NavEngineService` with dual-bind `TCPSite` (`127.0.0.1` + optional `<LAN_IP>`) and safe hot-reloading of ROI, monitor, and `MapAssets`. Also support `python -m tracker.server --lan` CLI mode printing terminal QR & `/qr` hint.

- [ ] **Step 4: Run tests to verify pass**

Run: `& ".venv\Scripts\pytest.exe" tests/test_server_lan_and_sync.py tests/test_server_ws.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add tracker/capture.py tracker/server.py tests/test_server_lan_and_sync.py
git commit -m "feat: add dual-tier LAN auth, live progress sync, and hot-toggle NavEngineService"
```

---

### Task 5: Unified Responsive Local Map, Mobile PWA & `/qr` Page

**Files:**
- Create: `tracker/static/map_core.js`
- Create: `tracker/static/map_app.js`
- Create: `tracker/static/map.css`
- Create: `tracker/static/map.html`
- Create: `tracker/static/manifest.webmanifest`
- Create: `tracker/static/qr.html`
- Test: `tests/test_map_frontend.mjs`

**Interfaces:**
- Consumes: `/mobile/vendor/{leaflet.js,leaflet.css,data.js,nav_core.js,batch_core.js}`, `/assets/map.webp`, `/ws`, `/api/meta`, `/api/progress`, `/api/progress/export`, `/api/command`, `/api/pair`, `/api/logout`
- Produces:
  - `window.__SP_MAP_CORE__` / CJS exports in `tracker/static/map_core.js`:
    - `normalizeSurfaceMarkers(rawMarkers, rewardTemplates)`
    - `extractSafeCode(text)`
    - `buildItemStyles(categories)`
    - `filterSurfaceMarkers(markers, filters)`
    - `stripTokenQuery(href)`
  - Responsive `/map` & `/mobile` web app:
    - Desktop `>= 768px`: collapsible left sidebar (search, region/category filters, hide-collected, batch clear + undo, loopback-only import/clear, export) + top-right HUD pill + `Alt+C` recenter.
    - Mobile `< 768px`: slim top bar + ≥ 80% viewport map + 5-button bottom thumb bar (`跟随`, `回正`, `筛选`, `批量`, `更多`) + bottom slide-up sheets + PWA installable manifest.
    - Canvas rendering (`L.canvas({ padding: 0.5 })` + `L.circleMarker`), live golden arrow & segmented trail (`nav_core.js`), live `progress_sync` & `assets_updated` hot reload (re-injecting `/mobile/vendor/data.js?v=<etag>` cleanly without losing view or progress), capability-gated buttons (hiding import/clear/refresh when `!capabilities.is_loopback` even on wide iPad screens), Gucia Library MulanPSL-1.0 attribution footer, and clean 6-digit pairing screen when unauthenticated on LAN.

- [ ] **Step 1: Write failing Node tests in `tests/test_map_frontend.mjs`**

Test:
- `normalizeSurfaceMarkers` excludes `indoor: true` and `provisional: true`, derives `region` from last `-` when missing, attaches `REWARD_TEMPLATES[itemId]` when `rewards` missing.
- `extractSafeCode` extracts 4-digit codes like `"密码 4821"` or `"密码：0935"` and returns `null` on unrelated text.
- `filterSurfaceMarkers` handles region filter, `enabledItemIds`, `hideCollected`, and case-insensitive search.
- `stripTokenQuery("http://192.168.0.5:18765/map?token=secret123&foo=1")` returns `"http://192.168.0.5:18765/map?foo=1"` and strips `?token=secret123` completely when it's the only param.
- Integration test combining `normalizeSurfaceMarkers` + `extension/batch_core.js` (`buildRegionCatalog`, `applyBatchCollect`, `undoBatchCollect`).

- [ ] **Step 2: Run Node test to verify failure**

Run: `node --test tests/test_map_frontend.mjs`
Expected: FAIL (`Cannot find module '../tracker/static/map_core.js'`).

- [ ] **Step 3: Implement `map_core.js`, `map.html`, `map.css`, `map_app.js`, `manifest.webmanifest`, `qr.html`**

Also ensure `/mobile/icon-192.png` serves an embedded/reused icon cleanly (reuse `extension/icons/icon128.png` or generate crisp `tracker/static/icon-192.png` with Pillow once).

- [ ] **Step 4: Run Node tests + full pytest**

Run: `node --test tests/test_map_frontend.mjs tests/test_extension_logic.mjs`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add tracker/static/ tests/test_map_frontend.mjs
git commit -m "feat: add unified responsive local map and mobile PWA frontend"
```

---

### Task 6: Unified Native Desktop Control Center (`tracker/desktop_app.py`) & Modal ROI Selector

**Files:**
- Modify: `tracker/roi_selector.py`
- Create: `tracker/desktop_app.py`
- Test: `tests/test_desktop_app.py`

**Interfaces:**
- Consumes: `NavEngineService` (`tracker/server.py`), `detect_lan_ipv4_candidates` & `render_qr_pil` (`tracker/lan_utils.py`), `list_monitors` (`tracker/capture.py`), `ProgressStore` (`tracker/progress_store.py`)
- Produces:
  - `select_minimap_roi(config_path: Path, master: tk.Misc | None = None) -> RoiRect | None` (uses `tk.Toplevel(master)` + `wait_window` when `master` is provided, standalone `tk.Tk()` when run from CLI)
  - `class DesktopController`: testable pure-Python controller backing the Tk UI (formats status text, handles export/import file operations, LAN toggle/IP switch/rotate, asset refresh summary)
  - `class SilverPalaceDesktopApp` + `main()` in `tracker/desktop_app.py`:
    - Dark-gold compact window (`800×610`, DPI-aware, `Microsoft YaHei UI`).
    - Top bar: status dot + state/coords + backend badge + `[重锁大地图]` `[暂停/继续]` `[框选小地图]` `[游戏显示器▼]`.
    - Left column:
      - 🖥️ **电脑浏览器副屏** card: `[在浏览器打开副屏地图]` (`webbrowser.open("http://127.0.0.1:18765/map")`), `[调试页]`, `[旧 Chrome 扩展说明]` modal.
      - 📱 **手机 / 平板无线副屏** card: big toggle button `[开启手机无线副屏]` / `[关闭手机无线副屏]`, NIC IP dropdown, embedded live QR image (`ImageTk.PhotoImage`), large 6-digit `pair_code`, `[复制链接]`, `[刷新配对码]`, subtle hint about Windows Firewall “专用网络”.
    - Right column:
      - 💾 **扫图进度与数据** card: live `已清 X / Y` surface counter + upstream sync status label, `[导出 Gucia JSON]` (native `asksaveasfilename`), `[导入 Gucia JSON]` (native `askopenfilename` + clean merge/replace choice dialog), `[🔄 更新地图数据]`, `[打开数据目录]`, `[清空进度]` (confirm dialog).
      - 🎯 **实时小地图预览** card: 160×160 annotated minimap image refreshed at 2Hz + scale + connected device counts (`本机 / 手机`).
    - Clean `WM_DELETE_WINDOW` handler calling `service.stop()` before `root.destroy()`.

- [ ] **Step 1: Write failing tests in `tests/test_desktop_app.py`**

Tests covering:
- `test_desktop_controller_import_export_roundtrip`: uses fake/real `ProgressStore` + `tmp_path` to verify `export_progress_file(dest_path)` writes valid `region-blocks-v1` JSON and `import_progress_file(src_path, mode="merge")` updates store and returns Chinese summary string.
- `test_desktop_controller_status_formatting`: verifies Chinese labels for `idle`, `locking`, `tracking`, `paused`, `lost`, and client count badges.
- `test_desktop_app_window_smoke_construct_and_close`: constructs `SilverPalaceDesktopApp` with a mocked `NavEngineService` (no real screen capture or network), runs `root.update()`, triggers `_on_close()`, and asserts `service.stop()` was called once cleanly.

- [ ] **Step 2: Run test to verify failure**

Run: `& ".venv\Scripts\pytest.exe" tests/test_desktop_app.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tracker.desktop_app'`).

- [ ] **Step 3: Update `tracker/roi_selector.py` and implement `tracker/desktop_app.py`**

Ensure all background calls (startup, LAN toggle, asset refresh, monitor switch) run off the Tk main thread and marshal UI updates safely via `root.after(0, ...)` so the window never freezes.

- [ ] **Step 4: Run tests to verify pass**

Run: `& ".venv\Scripts\pytest.exe" tests/test_desktop_app.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add tracker/roi_selector.py tracker/desktop_app.py tests/test_desktop_app.py
git commit -m "feat: add unified native desktop control center GUI"
```

---

### Task 7: Single-Entry Launcher (`白银之城导航.bat`), Docs, Live Verification & Friend Zip v1.2.0

**Files:**
- Create: `白银之城导航.bat`
- Modify: `README.md`
- Create/Update: `tests/test_bat_launchers.py`
- Build: `dist/白银之城副屏导航_v1.2.0.zip` (git-ignored)

**Interfaces:**
- Consumes: `tracker/desktop_app.py`, `requirements.txt`
- Produces:
  - Single-entry `白银之城导航.bat` (strict CRLF + pure ASCII `goto`, auto-bootstraps `.venv` and installs missing deps including `segno`, launches `.venv\Scripts\pythonw.exe -m tracker.desktop_app` detached with zero lingering console).
  - Clean shareable zip `dist/白银之城副屏导航_v1.2.0.zip` with `白银之城导航.bat` as the sole root launcher + `使用说明.txt` + clean source + optional `extension/` (zero `data/`, `.venv/`, `config.json`, `tests/fixtures/`, or Gucia assets).

- [ ] **Step 1: Write failing `.bat` regression test in `tests/test_bat_launchers.py`**

Verify `白银之城导航.bat` exists, uses strict `\r\n` CRLF everywhere (zero bare `\n`), invokes `tracker.desktop_app`, checks `segno`, and has no non-ASCII characters inside `if (...)` parenthesized blocks.

- [ ] **Step 2: Run test to verify failure**

Run: `& ".venv\Scripts\pytest.exe" tests/test_bat_launchers.py -v`
Expected: FAIL (`白银之城导航.bat` missing).

- [ ] **Step 3: Write `白银之城导航.bat` (strict CRLF) and update `README.md`**

Write `白银之城导航.bat` with Python explicit `\r\n` bytes so CRLF is guaranteed. Update `README.md` with clear v1.2.0 instructions (one-click unified desktop software, zero-extension PC browser map, phone wireless PWA, live Gucia ETag sync, and optional Chrome extension compatibility).

- [ ] **Step 4: Run full automated test suite**

Run:
- `& ".venv\Scripts\pytest.exe" -q`
- `node --test tests/test_extension_logic.mjs tests/test_map_frontend.mjs`
Expected: 100% PASS, 0 warnings/failures.

- [ ] **Step 5: Live E2E verification (Desktop browser `/map`, Mobile viewport `/map`, `/qr`, and Desktop GUI)**

Start local server with `--replay-bigmap tests/fixtures/real_bigmap.jpg --replay-gameplay tests/fixtures/real_gameplay.jpg --lan`, verify via browser subagent:
- Desktop viewport (`1280×800`) on `http://127.0.0.1:18765/map`: map renders, 1,500+ markers display, live arrow locks & moves, clicking marker toggles collected & persists, batch clear + undo works, zero console errors.
- Mobile viewport (`390×844`) on `/map`: thumb bar layout fits cleanly, ≥80% map area, filter/batch drawers open cleanly, zero horizontal overflow.
- `/qr` page renders crisp SVG QR and 6-digit pairing code.

- [ ] **Step 6: Build and verify `dist/白银之城副屏导航_v1.2.0.zip`**

Package cleanly, list every zip entry to verify zero personal data / zero cached Gucia assets / single prominent `白银之城导航.bat` + `使用说明.txt`.

- [ ] **Step 7: Commit**

```powershell
git add 白银之城导航.bat README.md tests/test_bat_launchers.py docs/superpowers/specs/2026-12-23-unified-desktop-mobile-nav-design.md docs/superpowers/plans/2026-12-23-unified-desktop-mobile-nav.md
git commit -m "feat: add unified launcher, v1.2.0 docs, and release packaging"
```
