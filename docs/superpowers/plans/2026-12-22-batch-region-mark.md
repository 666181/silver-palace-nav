# Gucia Library Batch Region-Type Marker Clearing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a one-click region + category/subtype batch mark ("已清" / "未清") popover with exact single-step undo inside the existing Chrome/Edge MV3 extension for `https://gucia-library.pages.dev/`.

**Architecture:** Extract pure catalog summarization, batch-mutation, and undo logic into `extension/batch_core.js` (classic JS compatible with MV3 `content_scripts` and `node --test` via `createRequire`). Wire `extension/page_hook.js` (`MAIN` world) to read live `progressMarkers()` / `categories` / `window.L10n`, execute batch mutations + undo, and call Gucia Library's native `saveProgress()`, `renderMarkers()`, `renderCategories()`, and `renderRegions()`. Add a `批量` toggle button and compact theme-aware popover inside `extension/content_bridge.js` and `extension/hud.css`.

**Tech Stack:** Chrome/Edge Extension Manifest V3 (vanilla zero-build JS/CSS), Node.js v24 (`node --test`).

**Spec:** `docs/superpowers/specs/2026-12-22-batch-region-mark-design.md`

## Global Constraints

- Zero build step: all extension scripts remain classic JS loaded directly by `extension/manifest.json` MV3 `content_scripts` strictly scoped to `https://gucia-library.pages.dev/*`.
- No dependency on local Python server (`127.0.0.1:18765`); works even when `启动导航.bat` is stopped.
- Must use Gucia Library's native `progressMarkers()`, `saveProgress()`, `renderMarkers()`, `renderCategories()`, `renderRegions()` so map markers, district percentages, "隐藏已获取", and export/backup stay 100% in sync without page reload.
- Undo restores only the exact markers modified by the last batch operation, leaving unrelated manual edits untouched.

## Review Focus

- **Partial progress preservation & exact undo**: Region has 5 already-collected and 7 uncollected items; marking all 12 as collected then clicking Undo must restore ONLY the 7 newly changed items back to `false` while keeping the original 5 `true` (pinned in Task 1 `test_batch_mark_and_exact_undo_preserves_prior_state`).
- **Empty / zero-delta selection**: Clicking "标为已清" when all selected items are already collected must be a no-op (`changed === 0`) and must NOT overwrite an existing valid undo record (pinned in Task 1 `test_zero_delta_batch_does_not_clobber_undo`).
- **Missing / future-renamed site globals**: If Gucia Library updates and `progressMarkers` or `saveProgress` is unavailable, `page_hook.js` must fail gracefully and report `{ ok: false, error }` to the HUD instead of throwing uncaught page errors (pinned in Task 2 `test_batch_catalog_and_apply_graceful_fallback`).
- **Multi-subtype & category-level toggle**: Checking a parent category selects/deselects all of its subtypes in the active region, and live counts update immediately after switching regions or applying a batch (pinned in Task 1 `test_catalog_counts_by_region_and_category`).
- **Zero interference with existing navigation**: Existing HUD buttons (`跟随`/`回正`/`重锁`/`清迹`), `Alt+C`, WS reconnect, and `MutationObserver`-free rendering remain intact (pinned in Task 2 full `node --test` + `pytest` run).

---

## File Structure

- `extension/batch_core.js` — Pure logic for building region/category/subtype catalog summaries (`buildRegionCatalog`), computing delta counts (`countPendingChanges`), applying batch state (`applyBatchCollect`), and restoring exact prior state (`undoBatchCollect`).
- `extension/manifest.json` — Add `batch_core.js` ahead of `page_hook.js` (`MAIN`) and `content_bridge.js` (`ISOLATED`).
- `extension/page_hook.js` — Handle `batch_catalog_request`, `batch_apply`, and `batch_undo` messages from `content_bridge.js`, calling Gucia Library's native `progressMarkers()`, `saveProgress()`, `renderMarkers()`, `renderCategories()`, `renderRegions()`.
- `extension/content_bridge.js` — Add `批量` button in HUD and compact popover panel (region select, grouped category/item checkboxes with `已清/总数`, live delta counts on `一键标为已清`/`一键标为未清`, `撤销上次批量`, Esc/outside-click close).
- `extension/hud.css` — Styling for the 5-button HUD row and compact batch popover (dark + parchment themes).
- `tests/test_extension_logic.mjs` — Unit tests for `batch_core.js`, manifest inclusion, and safe handling.

---

### Task 1: Pure Batch Catalog, Apply & Exact Undo Core (`extension/batch_core.js`)

**Files:**
- Create: `extension/batch_core.js`
- Test: `tests/test_extension_logic.mjs`

**Interfaces:**
- Produces in `extension/batch_core.js` (`globalThis.__SP_BATCH_CORE__` + `module.exports`):
  - `buildRegionCatalog(markers, categories, labelers?) -> { regions: Array<{id, label, collected, total}>, byRegion: Record<string, Array<{id, label, collected, total, items: Array<{id, label, collected, total}>}>> }`
  - `countPendingChanges(markers, region, itemIds, targetCollected) -> number`
  - `applyBatchCollect(markers, region, itemIds, targetCollected) -> { changed: number, undoRecord: { region: string, targetCollected: boolean, prevStates: Array<{id: string, collected: boolean}> } | null }`
  - `undoBatchCollect(markers, undoRecord) -> { restored: number }`

- [ ] **Step 1: Write failing tests in `tests/test_extension_logic.mjs`**

Add tests:
- `test_catalog_counts_by_region_and_category`: verifies regions list, per-region category & item `collected`/`total` counts, and ignores markers without a region.
- `test_batch_mark_and_exact_undo_preserves_prior_state`: verifies marking a region+itemId sets only matching markers, leaves other regions/items untouched, and `undoBatchCollect` restores ONLY the markers whose state actually changed (preserving markers that were already collected before the batch).
- `test_zero_delta_batch_does_not_clobber_undo`: verifies applying `targetCollected=true` when already all `true` returns `{ changed: 0, undoRecord: null }`.

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test tests/test_extension_logic.mjs`
Expected: FAIL (`Cannot find module '../extension/batch_core.js'`).

- [ ] **Step 3: Implement `extension/batch_core.js`**

Implement pure deterministic helpers with optional `labelers = { region, category, item }` (falling back to category/item `name` or raw `id`) and preserve category/item ordering from `categories` while including any uncategorized items found in `markers`.

- [ ] **Step 4: Run test to verify it passes & commit**

Run: `node --test tests/test_extension_logic.mjs`
Expected: All Node tests PASS.
Commit: `git add extension/batch_core.js tests/test_extension_logic.mjs && git commit -m "feat: add pure batch region-type collect and exact undo core"`

---

### Task 2: Wire `page_hook.js`, HUD Popover UI (`content_bridge.js` / `hud.css`), Manifest & Full Verification

**Files:**
- Modify: `extension/manifest.json`, `extension/page_hook.js`, `extension/content_bridge.js`, `extension/hud.css`, `README.md`
- Test: `tests/test_extension_logic.mjs`

**Interfaces:**
- Consumes: `globalThis.__SP_BATCH_CORE__` from Task 1.
- Bridge ↔ Page `postMessage` protocol:
  - Bridge → Page: `{ source: "sp-nav-bridge", type: "batch_catalog_request" }`
  - Page → Bridge: `{ source: "sp-nav-page", type: "batch_catalog", ok: boolean, catalog?, defaultRegion?, canUndo: boolean, undoSummary?, error? }`
  - Bridge → Page: `{ source: "sp-nav-bridge", type: "batch_apply", region: string, itemIds: string[], targetCollected: boolean }`
  - Bridge → Page: `{ source: "sp-nav-bridge", type: "batch_undo" }`
  - Page → Bridge: `{ source: "sp-nav-page", type: "batch_result", ok: boolean, changed: number, action: "mark" | "unmark" | "undo", canUndo: boolean, catalog?, error? }`

- [ ] **Step 1: Add failing manifest + fallback tests in `tests/test_extension_logic.mjs`**

Verify `manifest.json` includes `batch_core.js` before `page_hook.js` and `content_bridge.js`, and verify `page_hook.js` safely returns `{ ok: false }` if `progressMarkers` is absent (tested in Node `vm`).

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test tests/test_extension_logic.mjs`
Expected: FAIL on manifest/hook assertions.

- [ ] **Step 3: Implement wiring in `extension/manifest.json`, `extension/page_hook.js`, `extension/content_bridge.js`, `extension/hud.css`, and update `README.md`**

- `page_hook.js`: resolve `progressMarkers`, `categories`, `window.L10n`, `saveProgress`, `renderMarkers`, `renderCategories`, `renderRegions` safely via `typeof` checks; detect single active region filter if present; keep single-slot `lastUndoRecord` in memory (never overwritten by zero-delta actions).
- `content_bridge.js` + `hud.css`: add `批量` button to `#sp-nav-hud`, build compact scrollable popover anchored above the HUD (auto-clamped inside viewport, closes on `Esc` or outside click), show region dropdown, category checkboxes with indeterminate/checked state + child subtype checkboxes with `collected/total` badges, live action buttons `一键标为已清 (N)` / `一键标为未清 (N)` + `撤销上次批量`, and brief toast feedback (`已标为已清 18 个点位`).

- [ ] **Step 4: Run full Node + Python test suites & commit**

Run:
```powershell
node --test tests/test_extension_logic.mjs
.\.venv\Scripts\pytest.exe -q
```
Expected: All Node tests and all Python tests PASS (0 warnings, 0 failures).
Commit: `git add extension/manifest.json extension/page_hook.js extension/content_bridge.js extension/hud.css README.md tests/test_extension_logic.mjs && git commit -m "feat: add region-by-type one-click batch mark popover with undo to extension"`
