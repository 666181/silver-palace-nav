(function (root) {
  "use strict";

  function buildRegionCatalog(markers, categories, labelers) {
    const safeMarkers = Array.isArray(markers) ? markers : [];
    const safeCats = Array.isArray(categories) ? categories : [];
    const fmt = labelers || {};
    const regionLabel = typeof fmt.region === "function" ? fmt.region : (r) => r;
    const catLabel =
      typeof fmt.category === "function" ? fmt.category : (c) => (c && c.name) || (c && c.id) || "";
    const itemLabel =
      typeof fmt.item === "function" ? fmt.item : (it) => (it && it.name) || (it && it.id) || "";

    // Build itemId -> { catId, catObj, itemObj, catOrder, itemOrder } lookup from categories.
    const itemMeta = new Map();
    const catMeta = new Map();
    safeCats.forEach((cat, ci) => {
      if (!cat || !cat.id) return;
      catMeta.set(cat.id, { id: cat.id, label: catLabel(cat), order: ci });
      const items = Array.isArray(cat.items) ? cat.items : [];
      items.forEach((it, ii) => {
        if (!it || !it.id) return;
        itemMeta.set(it.id, {
          catId: cat.id,
          id: it.id,
          label: itemLabel(it),
          order: ii,
        });
      });
    });

    const regionTotals = new Map();
    const regionTree = new Map(); // region -> Map<catId, Map<itemId, {collected, total}>>

    for (const m of safeMarkers) {
      if (!m || !m.region || !m.itemId) continue;
      const reg = String(m.region);
      const isCol = Boolean(m.collected);

      let rt = regionTotals.get(reg);
      if (!rt) {
        rt = { id: reg, label: regionLabel(reg), collected: 0, total: 0 };
        regionTotals.set(reg, rt);
      }
      rt.total += 1;
      if (isCol) rt.collected += 1;

      const meta = itemMeta.get(m.itemId);
      const catId = (meta && meta.catId) || m.categoryId || "other";
      if (!catMeta.has(catId)) {
        catMeta.set(catId, { id: catId, label: catId === "other" ? "其他" : catId, order: 999 });
      }
      if (!itemMeta.has(m.itemId)) {
        itemMeta.set(m.itemId, { catId, id: m.itemId, label: m.itemId, order: 999 });
      }

      let catMap = regionTree.get(reg);
      if (!catMap) {
        catMap = new Map();
        regionTree.set(reg, catMap);
      }
      let itemMap = catMap.get(catId);
      if (!itemMap) {
        itemMap = new Map();
        catMap.set(catId, itemMap);
      }
      let stats = itemMap.get(m.itemId);
      if (!stats) {
        stats = { collected: 0, total: 0 };
        itemMap.set(m.itemId, stats);
      }
      stats.total += 1;
      if (isCol) stats.collected += 1;
    }

    const regions = Array.from(regionTotals.values());
    const byRegion = Object.create(null);

    for (const regObj of regions) {
      const catMap = regionTree.get(regObj.id);
      const catEntries = [];
      for (const [catId, itemMap] of catMap.entries()) {
        const cm = catMeta.get(catId);
        const items = [];
        let catCol = 0;
        let catTot = 0;
        for (const [itemId, st] of itemMap.entries()) {
          const im = itemMeta.get(itemId);
          catCol += st.collected;
          catTot += st.total;
          items.push({
            id: itemId,
            label: im ? im.label : itemId,
            collected: st.collected,
            total: st.total,
            _order: im ? im.order : 999,
          });
        }
        items.sort((a, b) => a._order - b._order);
        catEntries.push({
          id: catId,
          label: cm ? cm.label : catId,
          collected: catCol,
          total: catTot,
          items: items.map(({ id, label, collected, total }) => ({ id, label, collected, total })),
          _order: cm ? cm.order : 999,
        });
      }
      catEntries.sort((a, b) => a._order - b._order);
      byRegion[regObj.id] = catEntries.map(({ id, label, collected, total, items }) => ({
        id,
        label,
        collected,
        total,
        items,
      }));
    }

    return { regions, byRegion };
  }

  function countPendingChanges(markers, region, itemIds, targetCollected) {
    if (!Array.isArray(markers) || !region || !Array.isArray(itemIds) || itemIds.length === 0) {
      return 0;
    }
    const wanted = new Set(itemIds);
    const target = Boolean(targetCollected);
    let count = 0;
    for (const m of markers) {
      if (m && m.region === region && wanted.has(m.itemId) && Boolean(m.collected) !== target) {
        count += 1;
      }
    }
    return count;
  }

  function applyBatchCollect(markers, region, itemIds, targetCollected) {
    if (!Array.isArray(markers) || !region || !Array.isArray(itemIds) || itemIds.length === 0) {
      return { changed: 0, undoRecord: null };
    }
    const wanted = new Set(itemIds);
    const target = Boolean(targetCollected);
    const prevStates = [];
    for (const m of markers) {
      if (!m || m.region !== region || !wanted.has(m.itemId)) continue;
      const prev = Boolean(m.collected);
      if (prev !== target) {
        prevStates.push({ id: m.id, collected: prev });
        m.collected = target;
      }
    }
    if (prevStates.length === 0) {
      return { changed: 0, undoRecord: null };
    }
    return {
      changed: prevStates.length,
      undoRecord: {
        region: String(region),
        targetCollected: target,
        prevStates,
      },
    };
  }

  function undoBatchCollect(markers, undoRecord) {
    if (!Array.isArray(markers) || !undoRecord || !Array.isArray(undoRecord.prevStates)) {
      return { restored: 0 };
    }
    const prevMap = new Map();
    for (const entry of undoRecord.prevStates) {
      if (entry && entry.id) prevMap.set(entry.id, Boolean(entry.collected));
    }
    let restored = 0;
    for (const m of markers) {
      if (m && prevMap.has(m.id)) {
        const want = prevMap.get(m.id);
        if (Boolean(m.collected) !== want) {
          m.collected = want;
          restored += 1;
        }
      }
    }
    return { restored };
  }

  const exported = {
    buildRegionCatalog,
    countPendingChanges,
    applyBatchCollect,
    undoBatchCollect,
  };

  root.__SP_BATCH_CORE__ = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
