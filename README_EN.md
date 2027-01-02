# Silver Palace Navigator (PC Secondary Monitor + Wireless Phone Companion)

## v1.5.3 Hotfix (2027-01-02)
- **Fixed Clipped Mobile QR Code**: Added proper SVG `viewBox` and `preserveAspectRatio` to `render_qr_svg` so the QR code inside the Control Center scales cleanly with all 3 finder squares intact (verified via Chromium render + OpenCV QR decoding).
- **Fixed Direct `GET /pair` 404**: Added `GET /pair` so phones can open `http://<LAN-IP>:18765/pair` directly for 6-digit manual pairing.
- **Control Center Layout Polish**: Expanded default window to `1040×760` and enabled vertical scroll so the Diagnostics button and expanded Auto-Mark history list are never clipped.

## What's new in v1.5.2 (2027-01-02)
- **Fixed Big-Map Lock Stalls**: Unified the WinRT 7Hz capture buffer so minimap grabs never starve full-screen big-map frames; direct golden player-chevron detection locks on frame 1 without triggering redundant multiscale recalibration storms.
- **Much Higher Tracking Stability**: Dynamically masks bright white/cyan/red floating UI icons on the minimap ring, expands mount/Pegasus zoom-drift handling (`0.80x–1.35x`), adds a `1.8s` continuous-miss guard against brief animations, and widens outdoor auto-recovery up to `360px`.
- **Fixed Multi-Monitor Capture & ROI Selector**: Accurately maps DXGI adapters/outputs instead of guessing by index; uses native Win32 `SetWindowPos` / `GetCursorPos` for negative-coordinate and mixed-DPI secondary screens, plus press **`Tab`** inside the ROI selector to switch monitors on the fly.

## v1.5.1 fix (2026-12-26)
- Support Gucia’s new packed marker format as well as the legacy format, fixing a map-loading failure on fresh installations. Parse literal JSON without executing the decoder; no additional runtime dependencies.
- Back up progress, manually download the new release, restart, and check for map updates in the console. Do not delete existing progress or cache.
- Repair damaged marker caches using a valid local copy. If no valid markers are available, show an actionable error instead of an endless loading screen.

## What's new in v1.5.0
- Nearby uncollected surface markers by category, with straight-line map-pixel distance (not a route). No suggestion when tracking is stale or indoors.
- Last 25 auto-mark records in this session; undo protects subsequent manual changes.
- Up to ten local recovery backups, including before import or clear; prior corrupted bytes are retained.
- Adjustable HUD, 2.5/4/7 Hz performance modes, and first-run diagnostics. No automatic software updater or new runtime dependencies. Explicit first-run dependency install; upstream map still needs network on first use.

[简体中文](README.md) | **English** | [日本語](README_JA.md)

![Showcase Overview](docs/showcase.png)

A **pure computer-vision (CV)** companion GPS navigator for *Silver Palace* (`《白银之城》`) designed to pair with the open-source interactive map **[Gucia Library](https://gucia-library.pages.dev/)**. Zero memory reading, zero DLL injection, zero in-game overlay, zero input automation.

Just double-click a single launcher (**`白银之城导航.bat`**) to open the unified dark-gold desktop control center and choose how you want to view your live map:

- **Collapsible map HUD (v1.4.1)**: Minimize the navigation panel into a draggable pill using the “—” button, and tap it to expand. Narrow screens start collapsed by default; touch dragging and saved expand/collapse state reduce map obstruction. The HUD lives on the companion map page, not inside the game.
- **🖥️ PC Browser Secondary Monitor (Zero Extension Required)**: Transparently caches and hosts the **100% complete, unaltered Gucia Library web app** (preserving every original marker icon, AI route planner, underground sewer view, settings, and original author support links) while non-intrusively injecting a live golden player arrow, segmented movement trail, smooth auto-follow, and one-click Region Batch Mark + Undo.
- **📱 Wireless Phone / Tablet Secondary Monitor (iOS & Android PWA)**: No second physical monitor? Flip one toggle switch to hot-bind your LAN IP and display a high-res QR code + 6-digit pairing code. Scan on any phone or iPad on the same Wi-Fi to get the exact same full map with live tracking (supports *Add to Home Screen* fullscreen PWA mode).
- **📦 Pure-CV Auto-Mark Chests & Stationary Explore Events (Conservative Two-Tier · New in v1.3)**: Detects the right-side reward toast (`Reactor Crystal` + `Reputation` / `Ounce`) via lightweight template matching (~2 ms/tick) across **588 surface chests and stationary crystal-dropping explore events** (Danger Zones, Bosses, Rescues, Wall Games, Street Scenes, Lamp Calibration, Relic Repair — intentionally excluding chase/moving events like Runaway Electro-Cell and Runaway Cat), backtracking your position by ~1.6 s to auto-mark with a 6 s one-click **Undo** toast. When tracking is lost, confidence is low, combat kiting distance is borderline, or nearby markers overlap, it conservatively prompts **Confirm / Ignore** across PC & phone instead of guessing (toggleable anytime in the desktop control center).
- **🔄 Automatic Upstream Sync (`ETag`)**: Silently checks `gucia-library.pages.dev` via conditional `If-None-Match` (`ETag`) requests on launch and on demand — whenever the map author adds new chests, fixes markers, or updates artwork, your local cache updates automatically without losing your progress (with seamless offline cache fallback).
- **💾 Unified Progress & Lossless Gucia JSON Interop**: PC and phone views sync live over WebSocket against `data/progress.json`. Import (Merge or Replace) and export `region-blocks-v1` JSON files directly inside the desktop app with 100% lossless preservation of indoor/sewer IDs and custom notes.
- **Chrome/Edge Extension Compatible**: Still prefer opening `https://gucia-library.pages.dev/` directly? The original `extension/` MV3 bridge remains fully compatible.

---

## Quick Start (3 Steps)

> Download the latest ready-to-run release archive from the **[Releases page](https://github.com/666181/silver-palace-nav/releases/latest)** and extract it.

### Step 1: Launch the App
Double-click **`白银之城导航.bat`**.
- Requires Windows 10/11 and **Python 3.10+** (check *Add Python to PATH* during installation).
- On first run, it creates `.venv` and asks before downloading missing dependencies, and opens the standalone dark-gold desktop control center (closing the window cleanly stops the background engine).

### Step 2: Pick Your Display Mode (or Use Both Together)
- **Second PC Monitor**: Click **"在浏览器打开副屏地图"** to open the full map in your browser and drag it to your second display — no browser extension needed.
- **Phone / Tablet over Wi-Fi**: Connect your phone to the same Wi-Fi, flip the **"手机 / 平板无线副屏"** toggle ON (allow *Private networks* if Windows Defender Firewall prompts on first use), and scan the QR code. On iOS Safari, tap *Share → Add to Home Screen*; if prompted for pairing inside the standalone Home Screen app, enter the 6-digit pairing code shown in the desktop window.

### Step 3: Lock & Explore In-Game (Important for Multi-Monitor & Different Resolutions!)
1. **Verify Game Monitor & Minimap Box First**:
   - On multi-monitor setups, select the **display running the game** from the top-right **Monitor dropdown**.
   - **Different Resolutions / Aspect Ratios / Windowed Mode (1080p, 1440p, 4K, 16:10 laptops, 21:9 ultrawide, or DPI scaling differences)**: Check the circular preview in the bottom-right **"实时小地图雷达" (Live Minimap Radar)** card. If the circle is not centered squarely on your in-game top-left circular minimap, click **"框选小地图" (Select Minimap ROI)** in the top bar, drag a tight box around the in-game circular minimap, and press `Enter` — it hot-reloads and saves automatically without restarting.
2. **Press `M` Once to Lock**: Open the in-game big map once (~1 second auto-lock onto the golden player chevron).
3. **Close & Explore**: Close the big map and play normally — the golden arrow tracks your live position/facing, and surface chests / stationary explore rewards auto-mark with 6 s Undo (falling back to conservative Confirm/Ignore whenever tracking is lost or ambiguous).

---

## Safety & LAN Security Boundaries
- **Pure Visual Screen Capture Only**: Uses Windows' standard **WinRT Windows Graphics Capture (WGC)** API (the same OS interface used by OBS Studio) with `mss` fallback. **Zero memory reading/writing, zero DLL injection, zero DirectX/UE5 hooks, zero global keyboard hooks, zero in-game overlay, zero automated input.**
- **Loopback-Only by Default**: Starts listening strictly on `127.0.0.1:18765`. LAN binding is strictly opt-in via the phone toggle and protected by a two-tier credential model (persisted 16-char URL-safe `lan_token` set as an `HttpOnly` cookie + per-enable ephemeral 6-digit `pair_code` with per-IP brute-force lockout and global rotation).
- **Least-Privilege LAN Boundary**: Authenticated LAN devices can view, toggle markers, batch-mark/undo, export backups, and trigger relock/pause. Destructive or config-mutating actions (`import`, `clear`, `recalibrate_scale`, token rotation, upstream refresh, and desktop UI routes) are strictly restricted to loopback (`127.0.0.1`).

---

## Attribution & Disclaimer
- Map artwork (`map.webp`), marker database (`data.js`), icons, route planner, and base web interface belong to the open-source community project **[Gucia Library · 五号 Hyperlayer](https://github.com/Mercynuonuo/gucia-library-map)** (live site: https://gucia-library.pages.dev/ , licensed under **MulanPSL-1.0**).
- **Zero Gucia Library assets are bundled** in this repository or its Release archives. Assets are fetched directly from upstream on the user's machine at runtime, cached locally with `ETag` revalidation, and displayed with 100% of the original interface, credits, and author support links intact.
- **Disclaimer**: This is an unofficial, free, open-source community companion tool (MIT License) with **no affiliation with or endorsement from Gucia Library or the game's developers**, and must never be sold commercially. If the Gucia Library author has any concerns regarding local caching/proxying, please open an issue and we will promptly adjust or remove it.
