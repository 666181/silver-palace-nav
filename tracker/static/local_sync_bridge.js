(function () {
  "use strict";

  // 1. Immediately strip ?token= from URL bar after server sets HttpOnly Cookie.
  try {
    const u = new URL(window.location.href);
    if (u.searchParams.has("token")) {
      u.searchParams.delete("token");
      window.history.replaceState({}, document.title, u.toString());
    }
  } catch (_e) {}

  // 2. Configure content_bridge.js to use this local/LAN origin dynamically (zero extension needed).
  const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  window.__SP_NAV_WS_URL__ = wsProto + "//" + window.location.host + "/ws";
  window.__SP_NAV_DEBUG_URL__ = window.location.origin + "/debug";
  window.__SP_NAV_LOCAL_MAP_URL__ = window.location.origin + "/assets/map.webp";

  // 3. Race-safe bidirectional progress + notes sync between Gucia Library and PC data/progress.json.
  const clientId = "c-" + Math.random().toString(36).slice(2, 10) + "-" + Date.now().toString(36);
  let syncedSet = new Set();
  let syncedNotes = Object.create(null);
  let baseMarkerNotes = new Map();
  let dirtyCollected = new Map(); // id -> boolean awaiting server ack
  let dirtyNotes = new Map(); // id -> string awaiting server ack
  let applyingRemoteSync = false;
  let initialSyncDone = false;
  let pushTimer = null;
  let pushInFlight = false;
  let pushQueued = false;

  function getGuciaMarkers() {
    try {
      if (typeof progressMarkers === "function") return progressMarkers() || [];
    } catch (_e) {}
    try {
      if (typeof markerArchive !== "undefined" && Array.isArray(markerArchive)) return markerArchive;
    } catch (_e) {}
    try {
      if (typeof markersData !== "undefined" && Array.isArray(markersData)) return markersData;
    } catch (_e) {}
    return [];
  }

  function snapshotBaseNotes(list) {
    if (baseMarkerNotes.size > 0) return;
    for (const m of list) {
      if (m && m.id) {
        baseMarkerNotes.set(m.id, typeof m.note === "string" ? m.note : "");
      }
    }
  }

  function refreshGuciaUi() {
    try {
      if (typeof renderMarkers === "function") renderMarkers();
    } catch (_e) {}
    try {
      if (typeof renderCategories === "function") renderCategories();
    } catch (_e) {}
    try {
      if (typeof updateRegionProgress === "function") updateRegionProgress();
    } catch (_e) {}
  }

  function applyRemoteProgressToGucia(collectedIds, notesObj, originClientId) {
    const list = getGuciaMarkers();
    if (!list.length) return false;
    snapshotBaseNotes(list);

    const nextSet = new Set(Array.isArray(collectedIds) ? collectedIds : []);
    const nextNotes = notesObj && typeof notesObj === "object" ? notesObj : Object.create(null);

    // Update server baseline first
    syncedSet = nextSet;
    syncedNotes = Object.assign(Object.create(null), nextNotes);

    // If this is our own echo and we have no pending conflict, skip DOM churn
    if (originClientId && originClientId === clientId && dirtyCollected.size === 0 && dirtyNotes.size === 0) {
      return true;
    }

    applyingRemoteSync = true;
    try {
      for (const m of list) {
        if (!m || !m.id) continue;
        // Never clobber an unpushed local click that hasn't been acknowledged yet
        if (!dirtyCollected.has(m.id)) {
          m.collected = nextSet.has(m.id);
        }
        if (!dirtyNotes.has(m.id)) {
          if (typeof nextNotes[m.id] === "string") {
            m.note = nextNotes[m.id];
          } else if (baseMarkerNotes.has(m.id)) {
            m.note = baseMarkerNotes.get(m.id);
          }
        }
      }
      try {
        if (typeof saveProgress === "function") saveProgress();
      } catch (_e) {}
      refreshGuciaUi();
    } finally {
      applyingRemoteSync = false;
    }
    return true;
  }

  function collectLocalDirtyDiffs() {
    const list = getGuciaMarkers();
    if (!list.length) return;
    snapshotBaseNotes(list);
    for (const m of list) {
      if (!m || !m.id) continue;
      const isCol = Boolean(m.collected);
      if (isCol !== syncedSet.has(m.id)) {
        dirtyCollected.set(m.id, isCol);
      } else {
        dirtyCollected.delete(m.id);
      }
      const curNote = typeof m.note === "string" ? m.note : "";
      const baseNote = baseMarkerNotes.get(m.id) || "";
      const serverNote = typeof syncedNotes[m.id] === "string" ? syncedNotes[m.id] : baseNote;
      if (curNote !== serverNote) {
        dirtyNotes.set(m.id, curNote === baseNote ? "" : curNote);
      } else {
        dirtyNotes.delete(m.id);
      }
    }
  }

  async function flushLocalDeltasToServer() {
    if (!initialSyncDone) return;
    collectLocalDirtyDiffs();
    if (dirtyCollected.size === 0 && dirtyNotes.size === 0) return;
    if (pushInFlight) {
      pushQueued = true;
      return;
    }

    const updates = Object.create(null);
    const notesUpdates = Object.create(null);
    const sentCol = Array.from(dirtyCollected.entries());
    const sentNotes = Array.from(dirtyNotes.entries());
    for (const [id, val] of sentCol) updates[id] = val;
    for (const [id, val] of sentNotes) notesUpdates[id] = val;

    pushInFlight = true;
    try {
      const payload = { action: "batch", updates, client_id: clientId };
      if (sentNotes.length > 0) payload.notes_updates = notesUpdates;
      const r = await fetch("/api/progress", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (r.ok) {
        // Merge only exact acknowledged keys into syncedSet/syncedNotes (preserving indoor IDs & concurrent clicks)
        for (const [id, val] of sentCol) {
          if (val) syncedSet.add(id);
          else syncedSet.delete(id);
          if (dirtyCollected.get(id) === val) dirtyCollected.delete(id);
        }
        for (const [id, val] of sentNotes) {
          if (val) syncedNotes[id] = val;
          else delete syncedNotes[id];
          if (dirtyNotes.get(id) === val) dirtyNotes.delete(id);
        }
      }
    } catch (_e) {
    } finally {
      pushInFlight = false;
      if (pushQueued || dirtyCollected.size > 0 || dirtyNotes.size > 0) {
        pushQueued = false;
        clearTimeout(pushTimer);
        pushTimer = setTimeout(flushLocalDeltasToServer, 180);
      }
    }
  }

  document.addEventListener("sp:progresschange", () => {
    if (applyingRemoteSync || !initialSyncDone) return;
    collectLocalDirtyDiffs();
    clearTimeout(pushTimer);
    pushTimer = setTimeout(flushLocalDeltasToServer, 150);
  });

  function addLanLogoutButton() {
    const tryAdd = () => {
      const hdr = document.getElementById("sp-nav-drag");
      if (!hdr || document.getElementById("sp-nav-lan-logout")) return;
      const debugLink = hdr.querySelector(".sp-nav-debug");
      if (debugLink) debugLink.style.display = "none";
      const btn = document.createElement("button");
      btn.id = "sp-nav-lan-logout";
      btn.type = "button";
      btn.className = "sp-nav-debug";
      btn.textContent = "断开";
      btn.title = "断开手机配对并重新输入配对码";
      btn.style.cursor = "pointer";
      btn.style.background = "transparent";
      btn.onclick = async () => {
        try {
          await fetch("/api/logout", { method: "POST" });
        } catch (_e) {}
        window.location.reload();
      };
      hdr.appendChild(btn);
    };
    setTimeout(tryAdd, 300);
    setTimeout(tryAdd, 1200);
  }

  async function initProgressSync(attempt) {
    const tries = attempt || 0;
    const list = getGuciaMarkers();
    if (!list.length) {
      if (tries < 20) {
        setTimeout(() => initProgressSync(tries + 1), 300);
      }
      return;
    }
    snapshotBaseNotes(list);
    try {
      const [metaResp, progResp] = await Promise.all([
        fetch("/api/meta", { cache: "no-store" }),
        fetch("/api/progress", { cache: "no-store" }),
      ]);
      if (metaResp.ok) {
        const meta = await metaResp.json();
        if (globalThis.__SP_NAV_I18N__ && meta && meta.language) {
          globalThis.__SP_NAV_I18N__.setLang(meta.language);
        }
        const isLoopback = Boolean(meta && meta.capabilities && meta.capabilities.is_loopback);
        if (!isLoopback) addLanLogoutButton();
      }
      if (!progResp.ok) return;
      const snap = await progResp.json();
      const serverIds = Array.isArray(snap.collected) ? snap.collected : [];
      const serverInitialized = Boolean(snap.initialized || serverIds.length > 0);
      const localIds = list.filter((m) => m && m.collected).map((m) => m.id);

      if (serverInitialized) {
        // Authoritative PC progress (including explicitly cleared empty store!)
        applyRemoteProgressToGucia(serverIds, snap.notes, null);
        initialSyncDone = true;
      } else {
        // Brand-new PC store never initialized before -> seed from existing browser localStorage if any
        syncedSet = new Set();
        syncedNotes = Object.create(null);
        initialSyncDone = true;
        if (localIds.length > 0) {
          await flushLocalDeltasToServer();
        }
      }
    } catch (_e) {}
  }

  window.addEventListener("sp-nav:progress-sync", (ev) => {
    const msg = ev && ev.detail;
    if (msg && Array.isArray(msg.collected)) {
      applyRemoteProgressToGucia(msg.collected, msg.notes, msg.origin_client_id || null);
    }
  });

  window.addEventListener("sp-nav:assets-updated", () => {
    if (dirtyCollected.size > 0 || dirtyNotes.size > 0) {
      flushLocalDeltasToServer().finally(() => window.location.reload());
    } else {
      window.location.reload();
    }
  });

  // 4. Non-intrusive Auto-Mark Chest toast (supports instant Undo & conservative Confirm on PC + Phone!)
  let autoToastEl = null;
  let autoToastTimer = null;

  function ensureAutoToast() {
    if (autoToastEl) return autoToastEl;
    const el = document.createElement("div");
    el.id = "sp-nav-automark-toast";
    el.style.cssText = [
      "position:fixed",
      "left:50%",
      "bottom:74px",
      "transform:translateX(-50%)",
      "z-index:2147483640",
      "display:none",
      "align-items:center",
      "gap:10px",
      "max-width:min(92vw,520px)",
      "padding:10px 14px",
      "border-radius:12px",
      "background:rgba(12,17,28,0.95)",
      "border:1px solid rgba(232,196,118,0.65)",
      "box-shadow:0 10px 30px rgba(0,0,0,0.55)",
      "color:#f4e6c2",
      "font-size:13px",
      "font-family:'Microsoft YaHei',system-ui,sans-serif",
      "backdrop-filter:blur(8px)",
    ].join(";");
    document.documentElement.appendChild(el);
    autoToastEl = el;
    return el;
  }

  function hideAutoToast() {
    clearTimeout(autoToastTimer);
    if (autoToastEl) autoToastEl.style.display = "none";
  }

  function makeToastBtn(label, primary, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.style.cssText = [
      "border-radius:8px",
      "padding:4px 10px",
      "font-size:12px",
      "font-weight:700",
      "cursor:pointer",
      "flex-shrink:0",
      primary
        ? "background:linear-gradient(135deg,#d8af5b,#f4dc98);color:#171208;border:none;"
        : "background:rgba(255,255,255,0.08);color:#e6eaf2;border:1px solid rgba(255,255,255,0.22);",
    ].join(";");
    b.onclick = onClick;
    return b;
  }

  function renderAutoMarkEvent(msg) {
    if (!msg || !msg.mode) return;
    if (msg.mode === "dismissed") {
      hideAutoToast();
      return;
    }
    const el = ensureAutoToast();
    el.innerHTML = "";
    clearTimeout(autoToastTimer);

    const textWrap = document.createElement("span");
    textWrap.style.cssText = "line-height:1.4;";
    const i18n = globalThis.__SP_NAV_I18N__;
    const tr = (k, v) => (i18n ? i18n.t(k, v) : k);
    const label = msg.region ? `${msg.name || ""} (${msg.region})` : (msg.name || "");

    if (msg.mode === "auto") {
      textWrap.textContent = tr("map_am_auto", { label });
      el.appendChild(textWrap);
      el.appendChild(
        makeToastBtn(tr("btn_undo"), false, async () => {
          try {
            await fetch("/api/auto-mark/undo", { method: "POST" });
          } catch (_e) {}
          hideAutoToast();
        })
      );
      el.style.display = "flex";
      autoToastTimer = setTimeout(hideAutoToast, 6000);
    } else if (msg.mode === "confirm") {
      const reason = msg.reason ? ` (${msg.reason})` : "";
      textWrap.textContent = tr("map_am_confirm", { label, reason });
      el.appendChild(textWrap);
      el.appendChild(
        makeToastBtn(tr("btn_confirm_yes"), true, async () => {
          try {
            await fetch("/api/auto-mark/confirm", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ marker_id: msg.marker_id || "" }),
            });
          } catch (_e) {}
          hideAutoToast();
        })
      );
      el.appendChild(
        makeToastBtn(tr("btn_confirm_no"), false, async () => {
          try {
            await fetch("/api/auto-mark/dismiss", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ marker_id: msg.marker_id || "" }),
            });
          } catch (_e) {}
          hideAutoToast();
        })
      );
      el.style.display = "flex";
      autoToastTimer = setTimeout(hideAutoToast, 12000);
    } else if (msg.mode === "undone") {
      textWrap.textContent = tr("map_am_undone", { name: msg.name || "" });
      el.appendChild(textWrap);
      el.style.display = "flex";
      autoToastTimer = setTimeout(hideAutoToast, 3000);
    }
  }

  window.addEventListener("sp-nav:auto-mark", (ev) => {
    renderAutoMarkEvent(ev && ev.detail);
  });

  if (document.readyState === "complete") {
    setTimeout(() => initProgressSync(0), 250);
  } else {
    window.addEventListener("load", () => setTimeout(() => initProgressSync(0), 250));
  }
})();
