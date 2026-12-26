(function () {
  "use strict";

  const MSG_SOURCE_BRIDGE = "sp-nav-bridge";
  const MSG_SOURCE_PAGE = "sp-nav-page";
  const core = globalThis.__SP_NAV_CORE__;
  const batchCore = globalThis.__SP_BATCH_CORE__;
  if (!core) return;

  let leafletRef = null;
  let mapInstance = null;
  let playerMarker = null;
  let trailGroup = null;
  let hookedLeaflet = false;
  let lastTrailSignature = "";
  let lastUndoRecord = null;
  let nearbyRing = null;

  const controller = new core.NavController({
    panTo(lat, lng) {
      if (!mapInstance) return;
      try {
        mapInstance.panTo([lat, lng], { animate: true, duration: 0.25, noMoveStart: true });
      } catch (_) {}
    },
    isOutsideDeadzone(lat, lng) {
      if (!mapInstance) return false;
      try {
        const pt = mapInstance.latLngToContainerPoint([lat, lng]);
        const size = mapInstance.getSize();
        const dx = Math.abs(pt.x - size.x * 0.5);
        const dy = Math.abs(pt.y - size.y * 0.5);
        return dx > size.x * 0.22 || dy > size.y * 0.22;
      } catch (_) {
        return true;
      }
    },
  });

  function postToBridge(payload) {
    window.postMessage(Object.assign({ source: MSG_SOURCE_PAGE }, payload), "*");
  }

  function makeArrowHtml(heading, isInactive) {
    const deg = Number.isFinite(heading) ? heading : 0;
    const fill = isInactive ? "#8c96a8" : "#f5d36c";
    const stroke = isInactive ? "#2b3240" : "#1b1407";
    const glow = isInactive ? "none" : "drop-shadow(0 0 6px rgba(245, 211, 108, 0.85))";
    return (
      '<div class="sp-nav-arrow-wrap" style="width:36px;height:36px;display:flex;align-items:center;justify-content:center;pointer-events:none;">' +
      `<svg width="32" height="32" viewBox="0 0 32 32" style="transform:rotate(${deg}deg);transition:transform 0.16s linear;filter:${glow};">` +
      `<path d="M16 3 L26 27 L16 21 L6 27 Z" fill="${fill}" stroke="${stroke}" stroke-width="2" stroke-linejoin="round"/>` +
      '<circle cx="16" cy="18" r="2.2" fill="#ffffff" opacity="0.9"/>' +
      "</svg>" +
      "</div>"
    );
  }

  function ensureLayers() {
    if (!mapInstance || !leafletRef) return false;
    if (!trailGroup) {
      trailGroup = leafletRef.layerGroup().addTo(mapInstance);
    }
    if (!playerMarker) {
      const icon = leafletRef.divIcon({
        className: "sp-nav-player-icon",
        html: makeArrowHtml(0, true),
        iconSize: [36, 36],
        iconAnchor: [18, 18],
      });
      playerMarker = leafletRef.marker([2048, 3072], {
        icon,
        interactive: false,
        zIndexOffset: 1000,
      });
    }
    return true;
  }

  function updateArrowInPlace(el, heading, isInactive) {
    const deg = Number.isFinite(heading) ? heading : 0;
    const fill = isInactive ? "#8c96a8" : "#f5d36c";
    const stroke = isInactive ? "#2b3240" : "#1b1407";
    const glow = isInactive ? "none" : "drop-shadow(0 0 6px rgba(245, 211, 108, 0.85))";
    const svg = el.querySelector("svg");
    const path = el.querySelector("path");
    if (!svg || !path) {
      el.innerHTML = makeArrowHtml(deg, isInactive);
      return;
    }
    svg.style.transform = `rotate(${deg}deg)`;
    svg.style.filter = glow;
    path.setAttribute("fill", fill);
    path.setAttribute("stroke", stroke);
  }

  function renderPose(pose) {
    if (!ensureLayers() || !pose) return;
    if (pose.state === "idle") return;

    const inactive = pose.state === "lost" || pose.state === "paused";
    if (!mapInstance.hasLayer(playerMarker)) {
      playerMarker.addTo(mapInstance);
    }
    playerMarker.setLatLng([pose.lat, pose.lng]);
    const el = playerMarker.getElement();
    if (el) {
      updateArrowInPlace(el, pose.heading, inactive);
    }

    // Only rebuild Leaflet trail polylines when trail points actually changed.
    const segments = controller.getTrailSegments();
    const lastSeg = segments.length > 0 ? segments[segments.length - 1] : null;
    const lastPt = lastSeg && lastSeg.length > 0 ? lastSeg[lastSeg.length - 1] : null;
    const sig = `${segments.length}:${segments.reduce((n, s) => n + s.length, 0)}:${lastPt ? lastPt[0] + "," + lastPt[1] : ""}`;
    if (sig !== lastTrailSignature) {
      lastTrailSignature = sig;
      trailGroup.clearLayers();
      for (const seg of segments) {
        if (seg.length < 2) continue;
        leafletRef
          .polyline(seg, {
            color: "#f5d36c",
            weight: 3,
            opacity: 0.55,
            dashArray: "6 6",
            interactive: false,
          })
          .addTo(trailGroup);
      }
    }
  }

  function attachMap(mapObj) {
    if (mapInstance === mapObj) return;
    mapInstance = mapObj;
    mapInstance.on("dragstart", function () {
      if (controller.autoFollow) {
        controller.onUserDragStart();
        postToBridge({ type: "follow_changed", autoFollow: false });
      }
    });
    postToBridge({ type: "map_attached", attached: true });
    if (controller.lastPose) {
      renderPose(controller.lastPose);
    }
  }

  function wrapLeaflet(L) {
    if (!L || hookedLeaflet || !L.Map || !L.Map.prototype) return;
    hookedLeaflet = true;
    leafletRef = L;
    const origInit = L.Map.prototype.initialize;
    L.Map.prototype.initialize = function () {
      const res = origInit.apply(this, arguments);
      attachMap(this);
      return res;
    };
  }

  // Intercept window.L assignment before Gucia Library's main.js initializes the Leaflet map.
  if (window.L) {
    wrapLeaflet(window.L);
  } else {
    let internalL;
    try {
      Object.defineProperty(window, "L", {
        configurable: true,
        enumerable: true,
        get() {
          return internalL;
        },
        set(val) {
          internalL = val;
          wrapLeaflet(val);
        },
      });
    } catch (_) {}
  }

  function getSiteMarkers() {
    try {
      if (typeof window.progressMarkers === "function") {
        const list = window.progressMarkers();
        if (Array.isArray(list)) return list;
      }
    } catch (_) {}
    return null;
  }

  function getSiteCategories() {
    try {
      if (typeof categories !== "undefined" && Array.isArray(categories)) {
        return categories;
      }
    } catch (_) {}
    return [];
  }

  function safeLabel(fn, arg, fallback) {
    try {
      const val = typeof fn === "function" ? fn(arg) : "";
      if (typeof val === "string" && val.trim()) return val;
    } catch (_) {}
    return fallback;
  }

  function getSiteLabelers() {
    const l10n = window.L10n;
    return {
      region: (r) => safeLabel(l10n && l10n.regionName, r, r),
      category: (c) => safeLabel(l10n && l10n.catLabel, c, (c && c.name) || (c && c.id) || ""),
      item: (it) => safeLabel(l10n && l10n.itemLabel, it, (it && it.name) || (it && it.id) || ""),
    };
  }

  function detectDefaultRegion(catalog) {
    if (!catalog || !catalog.regions || catalog.regions.length === 0) return "";
    try {
      const dd = document.querySelector("#regionDdText, .region-dd-label, [data-region-label]");
      if (dd && dd.textContent) {
        const text = dd.textContent.trim();
        const hit = catalog.regions.find((r) => r.label === text || r.id === text);
        if (hit) return hit.id;
      }
    } catch (_) {}
    return catalog.regions[0].id;
  }

  function saveAndSyncSite() {
    if (typeof window.saveProgress !== "function") {
      return false;
    }
    let saved = false;
    try {
      saved = window.saveProgress() !== false;
    } catch (_) {
      return false;
    }
    if (!saved) return false;
    try {
      if (typeof window.renderMarkers === "function") window.renderMarkers();
    } catch (_) {}
    try {
      if (typeof window.renderCategories === "function") window.renderCategories();
    } catch (_) {}
    try {
      if (typeof window.renderRegions === "function") window.renderRegions();
    } catch (_) {}
    return true;
  }

  function buildLiveCatalog() {
    if (!batchCore) return null;
    const markers = getSiteMarkers();
    if (!markers) return null;
    return batchCore.buildRegionCatalog(markers, getSiteCategories(), getSiteLabelers());
  }

  function formatUndoSummary(rec) {
    if (!rec || !rec.prevStates) return "";
    const verb = rec.targetCollected ? "标为已清" : "标为未清";
    return `${rec.region} · ${verb} ${rec.prevStates.length} 项`;
  }

  window.addEventListener("message", function (evt) {
    if (evt.source !== window || !evt.data || evt.data.source !== MSG_SOURCE_BRIDGE) {
      return;
    }
    const msg = evt.data;
    if (msg.type === "ping") {
      postToBridge({
        type: "map_attached",
        attached: Boolean(mapInstance),
        autoFollow: controller.autoFollow,
      });
    } else if (msg.type === "pose") {
      controller.applyPose(msg.pose);
      renderPose(msg.pose);
    } else if (msg.type === "pose_stale") {
      if (controller.lastPose) {
        controller.applyPose({...controller.lastPose, state:"lost"});
        renderPose(controller.lastPose);
      }
    } else if (msg.type === "nearby_request") {
      const filter = ["chest","explore"].includes(msg.filter) ? msg.filter : "all";
      const sewerOpen = typeof document !== "undefined" && Boolean(document.querySelector(".bp-world.shown"));
      const pose = controller.lastPose;
      const results = sewerOpen ? [] : core.nearestUncollected(getSiteMarkers(), pose, filter);
      postToBridge({type:"nearby_result",results,ready:!sewerOpen && Boolean(pose && pose.state==="tracking" && pose.confidence>=.42)});
    } else if (msg.type === "nearby_focus") {
      const sewerOpen = typeof document !== "undefined" && Boolean(document.querySelector(".bp-world.shown"));
      const markers = getSiteMarkers();
      const m = Array.isArray(markers) && markers.find(p=>p && p.id===msg.id && !p.indoor && !p.provisional && !p.collected && ["chest","explore"].includes(p.categoryId));
      if (sewerOpen || !mapInstance || !m || !Array.isArray(m.pos) || !m.pos.every(Number.isFinite)) return;
      controller.setAutoFollow(false);
      postToBridge({type:"follow_changed",autoFollow:false});
      try {
        mapInstance.panTo(m.pos,{animate:true,duration:.25});
        if (nearbyRing) mapInstance.removeLayer(nearbyRing);
        if (leafletRef && typeof leafletRef.circleMarker==="function") {
          nearbyRing=leafletRef.circleMarker(m.pos,{radius:14,color:"#f5d36c",weight:3,fill:false,interactive:false}).addTo(mapInstance);
        }
      } catch (_) {}
    } else if (msg.type === "nearby_clear") {
      if (nearbyRing && mapInstance) { try { mapInstance.removeLayer(nearbyRing); } catch (_) {} }
      nearbyRing=null;
    } else if (msg.type === "set_follow") {
      controller.setAutoFollow(msg.autoFollow);
      postToBridge({ type: "follow_changed", autoFollow: controller.autoFollow });
    } else if (msg.type === "recenter") {
      controller.recenter();
      postToBridge({ type: "follow_changed", autoFollow: controller.autoFollow });
    } else if (msg.type === "clear_trail") {
      controller.clearTrail();
      lastTrailSignature = "";
      if (trailGroup) trailGroup.clearLayers();
    } else if (msg.type === "batch_catalog_request") {
      const catalog = buildLiveCatalog();
      if (!catalog) {
        postToBridge({
          type: "batch_catalog",
          ok: false,
          canUndo: Boolean(lastUndoRecord),
          error: "网页标点数据尚未就绪，请稍候或刷新重试",
        });
        return;
      }
      postToBridge({
        type: "batch_catalog",
        ok: true,
        catalog,
        defaultRegion: detectDefaultRegion(catalog),
        canUndo: Boolean(lastUndoRecord),
        undoSummary: formatUndoSummary(lastUndoRecord),
      });
    } else if (msg.type === "batch_apply") {
      const action = msg.targetCollected ? "mark" : "unmark";
      const markers = getSiteMarkers();
      if (!batchCore || !markers) {
        postToBridge({
          type: "batch_result",
          ok: false,
          changed: 0,
          action,
          canUndo: Boolean(lastUndoRecord),
          error: "无法读取网页标点数据",
        });
        return;
      }
      if (typeof window.saveProgress !== "function") {
        postToBridge({
          type: "batch_result",
          ok: false,
          changed: 0,
          action,
          canUndo: Boolean(lastUndoRecord),
          error: "网页进度保存接口不可用，已取消修改以防丢进度",
        });
        return;
      }
      const res = batchCore.applyBatchCollect(
        markers,
        msg.region,
        msg.itemIds,
        Boolean(msg.targetCollected)
      );
      if (res.changed > 0 && res.undoRecord) {
        if (!saveAndSyncSite()) {
          // Roll back in-memory marker mutations if persistence failed.
          batchCore.undoBatchCollect(markers, res.undoRecord);
          postToBridge({
            type: "batch_result",
            ok: false,
            changed: 0,
            action,
            canUndo: Boolean(lastUndoRecord),
            undoSummary: formatUndoSummary(lastUndoRecord),
            catalog: buildLiveCatalog(),
            error: "写入本地存档失败，已自动回滚内存状态",
          });
          return;
        }
        lastUndoRecord = res.undoRecord;
      }
      postToBridge({
        type: "batch_result",
        ok: true,
        changed: res.changed,
        action,
        canUndo: Boolean(lastUndoRecord),
        undoSummary: formatUndoSummary(lastUndoRecord),
        catalog: buildLiveCatalog(),
      });
    } else if (msg.type === "batch_undo") {
      const markers = getSiteMarkers();
      if (!batchCore || !markers || !lastUndoRecord) {
        postToBridge({
          type: "batch_result",
          ok: false,
          changed: 0,
          action: "undo",
          canUndo: Boolean(lastUndoRecord),
          undoSummary: formatUndoSummary(lastUndoRecord),
          error: lastUndoRecord ? "网页标点数据暂不可用，请重试撤销" : "暂无可撤销的批量操作",
        });
        return;
      }
      if (typeof window.saveProgress !== "function") {
        postToBridge({
          type: "batch_result",
          ok: false,
          changed: 0,
          action: "undo",
          canUndo: true,
          undoSummary: formatUndoSummary(lastUndoRecord),
          error: "网页进度保存接口不可用，无法撤销",
        });
        return;
      }
      const prevUndo = lastUndoRecord;
      const forwardSnapshot = {
        region: prevUndo.region,
        targetCollected: !prevUndo.targetCollected,
        prevStates: prevUndo.prevStates.map((e) => {
          const cur = markers.find((m) => m && m.id === e.id);
          return { id: e.id, collected: cur ? Boolean(cur.collected) : !e.collected };
        }),
      };
      const res = batchCore.undoBatchCollect(markers, prevUndo);
      if (res.restored > 0 && !saveAndSyncSite()) {
        batchCore.undoBatchCollect(markers, forwardSnapshot);
        postToBridge({
          type: "batch_result",
          ok: false,
          changed: 0,
          action: "undo",
          canUndo: true,
          undoSummary: formatUndoSummary(prevUndo),
          catalog: buildLiveCatalog(),
          error: "撤销保存失败，已恢复原状态",
        });
        return;
      }
      lastUndoRecord = null;
      postToBridge({
        type: "batch_result",
        ok: true,
        changed: res.restored,
        action: "undo",
        canUndo: false,
        undoSummary: "",
        catalog: buildLiveCatalog(),
      });
    }
  });
})();
