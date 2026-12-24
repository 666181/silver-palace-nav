(function () {
  "use strict";

  const WS_URL = window.__SP_NAV_WS_URL__ || "ws://127.0.0.1:18765/ws";
  const DEBUG_URL = window.__SP_NAV_DEBUG_URL__ || "http://127.0.0.1:18765/debug";
  const LOCAL_MAP_URL = window.__SP_NAV_LOCAL_MAP_URL__ || "http://127.0.0.1:18765/assets/map.webp";
  const MSG_SOURCE_BRIDGE = "sp-nav-bridge";
  const MSG_SOURCE_PAGE = "sp-nav-page";
  const core = globalThis.__SP_NAV_CORE__;
  if (!core) return;

  function tr(key, fallback, vars) {
    const i18n = globalThis.__SP_NAV_I18N__;
    if (i18n && typeof i18n.t === "function") return i18n.t(key, vars);
    let s = fallback;
    if (vars) {
      for (const [k, v] of Object.entries(vars)) s = s.split("{" + k + "}").join(String(v));
    }
    return s;
  }

  function getStateLabel(st) {
    const map = {
      disconnected: ["hud_disconnected", "未连接本地服务"],
      idle: ["hud_idle", "请按 M 开一次大地图锁点"],
      locking: ["hud_locking", "正在识别大地图..."],
      calibrating: ["hud_calibrating", "正在标定小地图比例..."],
      tracking: ["hud_tracking", "已锁定 · 跟随中"],
      lost: ["hud_lost", "已暂停（室内或遮挡）"],
      paused: ["hud_paused", "已手动暂停"],
    };
    const e = map[st];
    return e ? tr(e[0], e[1]) : st;
  }

  let ws = null;
  let reconnectAttempt = 0;
  let reconnectTimer = null;
  let wsConnected = false;
  let mapAttached = false;
  let autoFollow = true;
  let lastState = "disconnected";
  let userDraggedHud = false;

  // Batch region-mark popover state
  let batchOpen = false;
  let batchCatalog = null;
  let batchCatalogError = "";
  let batchRegion = "";
  let batchSelectedItems = new Set();
  let batchCanUndo = false;
  let batchUndoSummary = "";
  let batchCatCheckboxes = new Map();
  let batchItemCheckboxes = new Map();

  function postToPage(payload) {
    window.postMessage(Object.assign({ source: MSG_SOURCE_BRIDGE }, payload), "*");
  }

  function sendCommand(action) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "command", action }));
    }
  }

  // Build draggable HUD pill.
  const hud = document.createElement("div");
  hud.id = "sp-nav-hud";
  hud.innerHTML = [
    '<div class="sp-nav-header" id="sp-nav-drag">',
    '  <span class="sp-nav-dot" id="sp-nav-dot"></span>',
    '  <span class="sp-nav-title" id="sp-nav-status">未连接本地服务</span>',
    '  <a class="sp-nav-debug" href="' + DEBUG_URL + '" target="_blank" rel="noopener" title="打开本地调试面板">调试</a>',
    '  <button type="button" class="sp-nav-toggle" id="sp-nav-toggle" title="收起为悬浮球">—</button>',
    '  <span class="sp-nav-expand-hint" aria-hidden="true">▸</span>',
    "</div>",
    '<div class="sp-nav-reload hidden" id="sp-nav-reload">',
    '  <span>扩展刚加载，请刷新接管地图</span>',
    '  <button type="button" id="sp-nav-reload-btn">一键刷新</button>',
    "</div>",
    '<div class="sp-nav-actions">',
    '  <button type="button" id="sp-nav-follow" class="active" title="自动平滑跟随角色">跟随: 开</button>',
    '  <button type="button" id="sp-nav-recenter" title="快捷键 Alt+C">回正</button>',
    '  <button type="button" id="sp-nav-lock" title="打开大地图后手动触发锁点">重锁</button>',
    '  <button type="button" id="sp-nav-clear" title="清空近期轨迹">清迹</button>',
    '  <button type="button" id="sp-nav-batch" title="按区域与类型一键标为已清/未清">批量</button>',
    "</div>",
  ].join("");
  document.documentElement.appendChild(hud);

  // Build batch-mark popover (works offline without local Python server).
  const popover = document.createElement("div");
  popover.id = "sp-nav-batch-popover";
  popover.className = "hidden";
  popover.innerHTML = [
    '<div class="sp-batch-head">',
    '  <span class="sp-batch-title">区域一键批量标注</span>',
    '  <button type="button" id="sp-batch-close" class="sp-batch-close" title="关闭 (Esc)">×</button>',
    "</div>",
    '<div class="sp-batch-region-row">',
    '  <select id="sp-batch-region"></select>',
    '  <button type="button" id="sp-batch-all">全选</button>',
    '  <button type="button" id="sp-batch-none">清空</button>',
    "</div>",
    '<div class="sp-batch-list" id="sp-batch-list"></div>',
    '<div class="sp-batch-toast" id="sp-batch-toast"></div>',
    '<div class="sp-batch-footer">',
    '  <button type="button" id="sp-batch-mark" class="primary">标为已清 (0)</button>',
    '  <button type="button" id="sp-batch-unmark">标为未清 (0)</button>',
    '  <button type="button" id="sp-batch-undo" disabled>撤销上次</button>',
    "</div>",
  ].join("");
  document.documentElement.appendChild(popover);

  const dotEl = hud.querySelector("#sp-nav-dot");
  const statusEl = hud.querySelector("#sp-nav-status");
  const reloadEl = hud.querySelector("#sp-nav-reload");
  const followBtn = hud.querySelector("#sp-nav-follow");
  const recenterBtn = hud.querySelector("#sp-nav-recenter");
  const lockBtn = hud.querySelector("#sp-nav-lock");
  const clearBtn = hud.querySelector("#sp-nav-clear");
  const batchBtn = hud.querySelector("#sp-nav-batch");
  const dragHandle = hud.querySelector("#sp-nav-drag");

  const batchCloseBtn = popover.querySelector("#sp-batch-close");
  const batchRegionSelect = popover.querySelector("#sp-batch-region");
  const batchAllBtn = popover.querySelector("#sp-batch-all");
  const batchNoneBtn = popover.querySelector("#sp-batch-none");
  const batchListEl = popover.querySelector("#sp-batch-list");
  const batchToastEl = popover.querySelector("#sp-batch-toast");
  const batchMarkBtn = popover.querySelector("#sp-batch-mark");
  const batchUnmarkBtn = popover.querySelector("#sp-batch-unmark");
  const batchUndoBtn = popover.querySelector("#sp-batch-undo");

  hud.querySelector("#sp-nav-reload-btn").addEventListener("click", () => location.reload());
  followBtn.addEventListener("click", () => postToPage({ type: "set_follow", autoFollow: !autoFollow }));
  recenterBtn.addEventListener("click", () => postToPage({ type: "recenter" }));
  lockBtn.addEventListener("click", () => sendCommand("lock_bigmap"));
  clearBtn.addEventListener("click", () => postToPage({ type: "clear_trail" }));

  function setBatchToast(text, isError) {
    batchToastEl.textContent = text || "";
    batchToastEl.classList.toggle("error", Boolean(isError));
  }

  function positionPopover() {
    if (!batchOpen) return;
    const rect = hud.getBoundingClientRect();
    const popW = Math.min(340, Math.max(240, window.innerWidth - 20));
    const left = Math.max(10, Math.min(window.innerWidth - popW - 10, rect.right - popW));
    const spaceAbove = Math.max(0, rect.top - 18);
    const spaceBelow = Math.max(0, window.innerHeight - rect.bottom - 18);
    const desiredMax = Math.floor(window.innerHeight * 0.64);

    popover.style.width = popW + "px";
    popover.style.left = left + "px";
    if (spaceAbove >= 260 || spaceAbove >= spaceBelow) {
      const maxH = Math.max(180, Math.min(desiredMax, spaceAbove));
      popover.style.top = "auto";
      popover.style.bottom = Math.max(10, window.innerHeight - rect.top + 8) + "px";
      popover.style.maxHeight = maxH + "px";
    } else {
      const top = Math.max(10, Math.min(window.innerHeight - 190, rect.bottom + 8));
      const maxH = Math.max(180, Math.min(desiredMax, window.innerHeight - top - 10));
      popover.style.bottom = "auto";
      popover.style.top = top + "px";
      popover.style.maxHeight = maxH + "px";
    }
  }

  window.addEventListener("resize", positionPopover);

  function getActiveRegionCategories() {
    if (!batchCatalog || !batchCatalog.byRegion || !batchRegion) return [];
    return batchCatalog.byRegion[batchRegion] || [];
  }

  function updateBatchActionButtons() {
    const cats = getActiveRegionCategories();
    let toMark = 0;
    let toUnmark = 0;
    for (const c of cats) {
      for (const it of c.items) {
        if (!batchSelectedItems.has(it.id)) continue;
        toMark += Math.max(0, it.total - it.collected);
        toUnmark += it.collected;
      }
    }
    batchMarkBtn.textContent = tr("batch_mark", "标为已清 ({n})", { n: toMark });
    batchMarkBtn.disabled = toMark === 0;
    batchUnmarkBtn.textContent = tr("batch_unmark", "标为未清 ({n})", { n: toUnmark });
    batchUnmarkBtn.disabled = toUnmark === 0;
    batchUndoBtn.textContent = tr("batch_undo", "撤销上次");
    batchUndoBtn.disabled = !batchCanUndo;
    batchUndoBtn.title = batchUndoSummary ? `${tr("btn_undo", "撤销")}: ${batchUndoSummary}` : tr("batch_undo", "撤销上次");
  }

  function syncBatchCheckboxStates() {
    const cats = getActiveRegionCategories();
    for (const cat of cats) {
      const catCb = batchCatCheckboxes.get(cat.id);
      if (catCb) {
        const selectedInCat = cat.items.filter((it) => batchSelectedItems.has(it.id)).length;
        catCb.checked = cat.items.length > 0 && selectedInCat === cat.items.length;
        catCb.indeterminate = selectedInCat > 0 && selectedInCat < cat.items.length;
      }
      for (const it of cat.items) {
        const cb = batchItemCheckboxes.get(it.id);
        if (cb) cb.checked = batchSelectedItems.has(it.id);
      }
    }
    updateBatchActionButtons();
  }

  function renderBatchList() {
    const prevScroll = batchListEl.scrollTop;
    batchListEl.replaceChildren();
    batchCatCheckboxes = new Map();
    batchItemCheckboxes = new Map();
    if (!batchCatalog || !batchCatalog.regions || batchCatalog.regions.length === 0) {
      const empty = document.createElement("div");
      empty.className = "sp-batch-empty";
      empty.textContent = batchCatalogError || "正在加载区域分类...";
      batchListEl.appendChild(empty);
      updateBatchActionButtons();
      return;
    }

    // Populate region selector.
    batchRegionSelect.replaceChildren();
    for (const r of batchCatalog.regions) {
      const opt = document.createElement("option");
      opt.value = r.id;
      opt.textContent = `${r.label} (${r.collected}/${r.total})`;
      if (r.id === batchRegion) opt.selected = true;
      batchRegionSelect.appendChild(opt);
    }

    const cats = getActiveRegionCategories();
    const validItemIds = new Set();
    for (const c of cats) {
      for (const it of c.items) validItemIds.add(it.id);
    }
    for (const id of Array.from(batchSelectedItems)) {
      if (!validItemIds.has(id)) batchSelectedItems.delete(id);
    }

    for (const cat of cats) {
      const group = document.createElement("div");
      group.className = "sp-batch-group";

      const catHead = document.createElement("label");
      catHead.className = "sp-batch-cat";
      const catCb = document.createElement("input");
      catCb.type = "checkbox";
      batchCatCheckboxes.set(cat.id, catCb);
      catCb.addEventListener("change", () => {
        for (const it of cat.items) {
          if (catCb.checked) batchSelectedItems.add(it.id);
          else batchSelectedItems.delete(it.id);
        }
        syncBatchCheckboxStates();
      });

      const catName = document.createElement("span");
      catName.className = "sp-batch-cat-name";
      catName.textContent = cat.label;

      const catCount = document.createElement("span");
      catCount.className = "sp-batch-count";
      catCount.textContent = `${cat.collected}/${cat.total}`;
      catHead.append(catCb, catName, catCount);
      group.appendChild(catHead);

      const itemsWrap = document.createElement("div");
      itemsWrap.className = "sp-batch-items";
      for (const it of cat.items) {
        const row = document.createElement("label");
        const isDone = it.total > 0 && it.collected >= it.total;
        row.className = "sp-batch-item" + (isDone ? " done" : "");

        const cb = document.createElement("input");
        cb.type = "checkbox";
        batchItemCheckboxes.set(it.id, cb);
        cb.addEventListener("change", () => {
          if (cb.checked) batchSelectedItems.add(it.id);
          else batchSelectedItems.delete(it.id);
          syncBatchCheckboxStates();
        });

        const nameSpan = document.createElement("span");
        nameSpan.className = "sp-batch-item-name";
        nameSpan.textContent = it.label;

        const cntSpan = document.createElement("span");
        cntSpan.className = "sp-batch-count";
        cntSpan.textContent = `${it.collected}/${it.total}`;

        row.append(cb, nameSpan, cntSpan);
        itemsWrap.appendChild(row);
      }
      group.appendChild(itemsWrap);
      batchListEl.appendChild(group);
    }

    syncBatchCheckboxStates();
    batchListEl.scrollTop = prevScroll;
  }

  function openBatchPopover() {
    batchOpen = true;
    batchCatalogError = "";
    popover.classList.remove("hidden");
    batchBtn.classList.add("active");
    setBatchToast("");
    positionPopover();
    postToPage({ type: "batch_catalog_request" });
  }

  function closeBatchPopover() {
    batchOpen = false;
    popover.classList.add("hidden");
    batchBtn.classList.remove("active");
  }

  batchBtn.addEventListener("click", () => {
    if (batchOpen) closeBatchPopover();
    else openBatchPopover();
  });
  batchCloseBtn.addEventListener("click", closeBatchPopover);

  batchRegionSelect.addEventListener("change", () => {
    batchRegion = batchRegionSelect.value;
    batchSelectedItems.clear();
    setBatchToast("");
    renderBatchList();
  });

  batchAllBtn.addEventListener("click", () => {
    for (const c of getActiveRegionCategories()) {
      for (const it of c.items) batchSelectedItems.add(it.id);
    }
    syncBatchCheckboxStates();
  });

  batchNoneBtn.addEventListener("click", () => {
    batchSelectedItems.clear();
    syncBatchCheckboxStates();
  });

  batchMarkBtn.addEventListener("click", () => {
    if (!batchRegion || batchSelectedItems.size === 0) return;
    postToPage({
      type: "batch_apply",
      region: batchRegion,
      itemIds: Array.from(batchSelectedItems),
      targetCollected: true,
    });
  });

  batchUnmarkBtn.addEventListener("click", () => {
    if (!batchRegion || batchSelectedItems.size === 0) return;
    postToPage({
      type: "batch_apply",
      region: batchRegion,
      itemIds: Array.from(batchSelectedItems),
      targetCollected: false,
    });
  });

  batchUndoBtn.addEventListener("click", () => {
    postToPage({ type: "batch_undo" });
  });

  // Close batch popover on outside click or Esc.
  document.addEventListener("mousedown", (evt) => {
    if (!batchOpen) return;
    if (popover.contains(evt.target) || hud.contains(evt.target)) return;
    closeBatchPopover();
  });

  // Page-focused shortcuts: Alt+C to recenter, Esc to close batch popover.
  window.addEventListener("keydown", (evt) => {
    if (evt.key === "Escape" && batchOpen) {
      closeBatchPopover();
      return;
    }
    if (evt.altKey && !evt.ctrlKey && !evt.metaKey && evt.key.toLowerCase() === "c") {
      evt.preventDefault();
      postToPage({ type: "recenter" });
    }
  });

  // Collapsible mini-pill state (auto-collapsed on narrow/mobile screens by default).
  const COLLAPSE_STORAGE_KEY = "sp_nav_hud_collapsed";
  const toggleBtn = hud.querySelector("#sp-nav-toggle");
  let isCollapsed = false;
  try {
    const saved = window.localStorage.getItem(COLLAPSE_STORAGE_KEY);
    if (saved === "1") {
      isCollapsed = true;
    } else if (saved === "0") {
      isCollapsed = false;
    } else {
      isCollapsed = window.innerWidth <= 768;
    }
  } catch (_) {
    isCollapsed = window.innerWidth <= 768;
  }

  function clampHudIntoViewport() {
    if (!userDraggedHud) return;
    const curLeft = parseFloat(hud.style.left);
    const curTop = parseFloat(hud.style.top);
    if (Number.isNaN(curLeft) || Number.isNaN(curTop)) return;
    const maxLeft = Math.max(8, window.innerWidth - hud.offsetWidth - 8);
    const maxTop = Math.max(8, window.innerHeight - hud.offsetHeight - 8);
    hud.style.left = Math.max(8, Math.min(maxLeft, curLeft)) + "px";
    hud.style.top = Math.max(8, Math.min(maxTop, curTop)) + "px";
  }

  function setCollapsed(next, persist) {
    isCollapsed = Boolean(next);
    hud.classList.toggle("collapsed", isCollapsed);
    if (isCollapsed && batchOpen) {
      closeBatchPopover();
    }
    if (persist) {
      try {
        window.localStorage.setItem(COLLAPSE_STORAGE_KEY, isCollapsed ? "1" : "0");
      } catch (_) {}
    }
    requestAnimationFrame(() => {
      clampHudIntoViewport();
      if (batchOpen) positionPopover();
    });
  }

  setCollapsed(isCollapsed, false);

  if (toggleBtn) {
    toggleBtn.addEventListener("click", (evt) => {
      evt.stopPropagation();
      setCollapsed(true, true);
    });
  }

  // Draggable HUD positioning (Pointer Events: supports both mouse and mobile touch).
  let dragState = null;
  hud.addEventListener("pointerdown", (evt) => {
    if (evt.button !== undefined && evt.button !== 0) return;
    const target = evt.target;
    if (!isCollapsed) {
      if (!dragHandle.contains(target)) return;
      if (target && (target.tagName === "A" || target.tagName === "BUTTON")) return;
    }
    const rect = hud.getBoundingClientRect();
    dragState = {
      pointerId: evt.pointerId,
      dx: evt.clientX - rect.left,
      dy: evt.clientY - rect.top,
      startX: evt.clientX,
      startY: evt.clientY,
      moved: false,
    };
    if (hud.setPointerCapture) {
      try { hud.setPointerCapture(evt.pointerId); } catch (_) {}
    }
  });

  window.addEventListener("pointermove", (evt) => {
    if (!dragState || evt.pointerId !== dragState.pointerId) return;
    const dist = Math.hypot(evt.clientX - dragState.startX, evt.clientY - dragState.startY);
    if (!dragState.moved && dist < 5) return;
    dragState.moved = true;
    userDraggedHud = true;
    hud.style.right = "auto";
    hud.style.bottom = "auto";
    const maxLeft = Math.max(8, window.innerWidth - hud.offsetWidth - 8);
    const maxTop = Math.max(8, window.innerHeight - hud.offsetHeight - 8);
    hud.style.left = Math.max(8, Math.min(maxLeft, evt.clientX - dragState.dx)) + "px";
    hud.style.top = Math.max(8, Math.min(maxTop, evt.clientY - dragState.dy)) + "px";
    if (batchOpen) positionPopover();
  });

  function endDrag(evt) {
    if (!dragState || evt.pointerId !== dragState.pointerId) return;
    const wasMoved = dragState.moved;
    dragState = null;
    if (isCollapsed && !wasMoved) {
      setCollapsed(false, true);
    }
  }
  window.addEventListener("pointerup", endDrag);
  window.addEventListener("pointercancel", () => {
    dragState = null;
  });
  window.addEventListener("resize", clampHudIntoViewport);

  let lastSewerOpen = false;
  function syncDrawerDock() {
    const sewerOpen = Boolean(document.querySelector(".bp-world.shown"));
    if (sewerOpen === lastSewerOpen) return;
    lastSewerOpen = sewerOpen;
    updateHudUi();
    if (batchOpen) positionPopover();
  }

  function refreshHudStaticLabels() {
    const dbg = hud.querySelector(".sp-nav-debug");
    if (dbg) dbg.textContent = tr("hud_debug", "调试");
    const rTip = hud.querySelector("#sp-nav-reload span");
    if (rTip) rTip.textContent = tr("hud_reload_tip", "扩展刚加载，请刷新接管地图");
    const rBtn = hud.querySelector("#sp-nav-reload-btn");
    if (rBtn) rBtn.textContent = tr("hud_reload_btn", "一键刷新");
    recenterBtn.textContent = tr("hud_recenter", "回正");
    lockBtn.textContent = tr("hud_relock", "重锁");
    clearBtn.textContent = tr("hud_clear", "清迹");
    batchBtn.textContent = tr("hud_batch", "批量");
    const bTitle = popover.querySelector(".sp-batch-title");
    if (bTitle) bTitle.textContent = tr("batch_title", "区域一键批量标注");
    batchAllBtn.textContent = tr("batch_all", "全选");
    batchNoneBtn.textContent = tr("batch_none", "清空");
    updateBatchActionButtons();
  }

  function updateHudUi() {
    const effectiveState = wsConnected ? lastState : "disconnected";
    const nextLabel = getStateLabel(effectiveState);
    if (statusEl.textContent !== nextLabel) statusEl.textContent = nextLabel;
    if (dotEl.dataset.state !== effectiveState) dotEl.dataset.state = effectiveState;

    const nextFollowText = autoFollow ? tr("hud_follow_on", "跟随: 开") : tr("hud_follow_off", "跟随: 停");
    if (followBtn.textContent !== nextFollowText) followBtn.textContent = nextFollowText;
    if (followBtn.classList.contains("active") !== autoFollow) {
      followBtn.classList.toggle("active", autoFollow);
    }
    const shouldHighlight = !autoFollow && effectiveState === "tracking";
    if (recenterBtn.classList.contains("highlight") !== shouldHighlight) {
      recenterBtn.classList.toggle("highlight", shouldHighlight);
    }

    const sewerOpen = Boolean(document.querySelector(".bp-world.shown"));
    lastSewerOpen = sewerOpen;
    const placement = core.computeHudPlacement({
      sewerDrawerOpen: sewerOpen,
      mapAttached,
    });
    const shouldHideReload = !placement.showReloadBanner;
    if (reloadEl.classList.contains("hidden") !== shouldHideReload) {
      reloadEl.classList.toggle("hidden", shouldHideReload);
    }
    if (!userDraggedHud && hud.dataset.dock !== placement.dockSide) {
      hud.dataset.dock = placement.dockSide;
    }
  }

  // Poll sewer drawer state lightly instead of observing global class mutations.
  setInterval(syncDrawerDock, 600);

  window.addEventListener("message", (evt) => {
    if (evt.source !== window || !evt.data || evt.data.source !== MSG_SOURCE_PAGE) {
      return;
    }
    const msg = evt.data;
    if (msg.type === "map_attached") {
      mapAttached = Boolean(msg.attached);
      if (typeof msg.autoFollow === "boolean") autoFollow = msg.autoFollow;
      updateHudUi();
    } else if (msg.type === "follow_changed") {
      autoFollow = Boolean(msg.autoFollow);
      updateHudUi();
    } else if (msg.type === "batch_catalog") {
      batchCanUndo = Boolean(msg.canUndo);
      batchUndoSummary = msg.undoSummary || "";
      if (!msg.ok || !msg.catalog) {
        batchCatalogError = msg.error || "加载分类失败";
        setBatchToast(batchCatalogError, true);
        renderBatchList();
        return;
      }
      batchCatalogError = "";
      batchCatalog = msg.catalog;
      const exists = batchCatalog.regions.some((r) => r.id === batchRegion);
      if (!exists) {
        batchRegion = msg.defaultRegion || (batchCatalog.regions[0] ? batchCatalog.regions[0].id : "");
      }
      renderBatchList();
    } else if (msg.type === "batch_result") {
      batchCanUndo = Boolean(msg.canUndo);
      batchUndoSummary = msg.undoSummary || "";
      if (msg.catalog) batchCatalog = msg.catalog;
      if (!msg.ok) {
        setBatchToast(msg.error || "操作失败", true);
      } else if (msg.action === "undo") {
        setBatchToast(`已撤销上次批量标注（恢复 ${msg.changed} 个点位）`, false);
      } else if (msg.changed === 0) {
        setBatchToast("所选分类状态无需变更", false);
      } else {
        const label = msg.action === "mark" ? "标为已清" : "标为未清";
        setBatchToast(`已将 ${msg.changed} 个点位${label}`, false);
      }
      renderBatchList();
    }
  });

  function scheduleReconnect() {
    if (reconnectTimer) return;
    const delay = core.nextReconnectDelayMs(reconnectAttempt);
    reconnectAttempt += 1;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connectWs();
    }, delay);
  }

  function fallbackLocalMapIfStuck() {
    const img = document.querySelector("img.leaflet-image-layer");
    if (!img) return;
    if ((!img.complete || img.naturalWidth === 0) && img.src !== LOCAL_MAP_URL) {
      img.src = LOCAL_MAP_URL;
    }
  }

  function connectWs() {
    try {
      ws = new WebSocket(WS_URL);
    } catch (_) {
      wsConnected = false;
      updateHudUi();
      scheduleReconnect();
      return;
    }
    ws.addEventListener("open", () => {
      wsConnected = true;
      reconnectAttempt = 0;
      updateHudUi();
      setTimeout(fallbackLocalMapIfStuck, 1200);
    });
    ws.addEventListener("message", (evt) => {
      try {
        const data = JSON.parse(evt.data);
        if (data && data.type === "pose") {
          lastState = data.state || "idle";
          postToPage({ type: "pose", pose: data });
          updateHudUi();
        } else if (data && data.type === "progress_sync") {
          window.dispatchEvent(new CustomEvent("sp-nav:progress-sync", { detail: data }));
        } else if (data && data.type === "assets_updated") {
          window.dispatchEvent(new CustomEvent("sp-nav:assets-updated", { detail: data }));
        } else if (data && data.type === "auto_mark") {
          window.dispatchEvent(new CustomEvent("sp-nav:auto-mark", { detail: data }));
        } else if (data && data.type === "language_sync") {
          if (globalThis.__SP_NAV_I18N__ && data.language) {
            globalThis.__SP_NAV_I18N__.setLang(data.language);
          }
        }
      } catch (_) {}
    });
    ws.addEventListener("close", (ev) => {
      if (ev && ev.code === 4001) {
        window.location.reload();
        return;
      }
      wsConnected = false;
      updateHudUi();
      scheduleReconnect();
    });
    ws.addEventListener("error", () => {
      try {
        ws.close();
      } catch (_) {}
    });
  }

  window.addEventListener("sp-nav:lang-changed", () => {
    refreshHudStaticLabels();
    updateHudUi();
  });

  postToPage({ type: "ping" });
  setTimeout(() => postToPage({ type: "ping" }), 800);
  refreshHudStaticLabels();
  updateHudUi();
  connectWs();
})();
