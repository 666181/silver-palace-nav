import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const { NavController, nextReconnectDelayMs, computeHudPlacement } = createRequire(
  import.meta.url
)("../extension/nav_core.js");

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

test("manifest injects HUD bridge at document_end so slow map.webp never blocks HUD", async () => {
  const fs = await import("node:fs");
  const manifest = JSON.parse(
    fs.readFileSync(new URL("../extension/manifest.json", import.meta.url), "utf8")
  );
  const bridge = manifest.content_scripts.find((cs) => cs.js.includes("content_bridge.js"));
  assert.ok(bridge);
  assert.equal(bridge.run_at, "document_end");
});

test("content_bridge does not observe documentElement class mutations in an infinite loop", async () => {
  const fs = await import("node:fs");
  const src = fs.readFileSync(new URL("../extension/content_bridge.js", import.meta.url), "utf8");
  assert.equal(src.includes("new MutationObserver"), false);
});

test("catalog counts by region and category and ignores markers without region", () => {
  const { buildRegionCatalog } = createRequire(import.meta.url)("../extension/batch_core.js");
  const categories = [
    {
      id: "chest",
      name: "宝箱",
      items: [
        { id: "chest_white", name: "基础宝箱" },
        { id: "chest_gold", name: "珍藏宝箱" },
      ],
    },
    {
      id: "explore",
      name: "探索",
      items: [{ id: "MailBox", name: "邮筒" }],
    },
  ];
  const markers = [
    { id: "A0001", region: "临河区", categoryId: "chest", itemId: "chest_white", collected: true },
    { id: "A0002", region: "临河区", categoryId: "chest", itemId: "chest_white", collected: false },
    { id: "A0003", region: "临河区", categoryId: "chest", itemId: "chest_gold", collected: false },
    { id: "A0004", region: "福荣区", categoryId: "explore", itemId: "MailBox", collected: true },
    { id: "A0005", region: "", categoryId: "chest", itemId: "chest_white", collected: false },
  ];
  const cat = buildRegionCatalog(markers, categories);
  assert.equal(cat.regions.length, 2);
  const linhe = cat.regions.find((r) => r.id === "临河区");
  assert.deepEqual(linhe, { id: "临河区", label: "临河区", collected: 1, total: 3 });
  const linheCats = cat.byRegion["临河区"];
  assert.equal(linheCats.length, 1);
  assert.equal(linheCats[0].id, "chest");
  assert.equal(linheCats[0].collected, 1);
  assert.equal(linheCats[0].total, 3);
  assert.deepEqual(
    linheCats[0].items.map((i) => [i.id, i.collected, i.total]),
    [
      ["chest_white", 1, 2],
      ["chest_gold", 0, 1],
    ]
  );
});

test("batch mark and exact undo preserves prior collected state", () => {
  const { applyBatchCollect, undoBatchCollect, countPendingChanges } = createRequire(
    import.meta.url
  )("../extension/batch_core.js");
  const markers = [
    { id: "M0001", region: "临河区", itemId: "chest_white", collected: true },
    { id: "M0002", region: "临河区", itemId: "chest_white", collected: false },
    { id: "M0003", region: "临河区", itemId: "chest_white", collected: false },
    { id: "M0004", region: "临河区", itemId: "chest_gold", collected: false },
    { id: "M0005", region: "福荣区", itemId: "chest_white", collected: false },
  ];

  assert.equal(countPendingChanges(markers, "临河区", ["chest_white"], true), 2);
  const res = applyBatchCollect(markers, "临河区", ["chest_white"], true);
  assert.equal(res.changed, 2);
  assert.ok(res.undoRecord);
  assert.equal(res.undoRecord.prevStates.length, 2);
  assert.deepEqual(
    markers.map((m) => m.collected),
    [true, true, true, false, false]
  );

  // Unrelated manual edit before undo should be preserved.
  markers[3].collected = true;
  const undoRes = undoBatchCollect(markers, res.undoRecord);
  assert.equal(undoRes.restored, 2);
  assert.deepEqual(
    markers.map((m) => m.collected),
    [true, false, false, true, false]
  );
});

test("zero delta batch does not create undo record", () => {
  const { applyBatchCollect } = createRequire(import.meta.url)("../extension/batch_core.js");
  const markers = [
    { id: "M0001", region: "临河区", itemId: "chest_white", collected: true },
  ];
  const res = applyBatchCollect(markers, "临河区", ["chest_white"], true);
  assert.equal(res.changed, 0);
  assert.equal(res.undoRecord, null);
});

test("manifest loads batch_core.js before page_hook.js and content_bridge.js", async () => {
  const fs = await import("node:fs");
  const manifest = JSON.parse(
    fs.readFileSync(new URL("../extension/manifest.json", import.meta.url), "utf8")
  );
  const mainCs = manifest.content_scripts.find((cs) => cs.world === "MAIN");
  const isoCs = manifest.content_scripts.find((cs) => cs.world === "ISOLATED");
  assert.ok(mainCs && isoCs);
  assert.ok(mainCs.js.indexOf("batch_core.js") >= 0);
  assert.ok(mainCs.js.indexOf("batch_core.js") < mainCs.js.indexOf("page_hook.js"));
  assert.ok(isoCs.js.indexOf("batch_core.js") >= 0);
  assert.ok(isoCs.js.indexOf("batch_core.js") < isoCs.js.indexOf("content_bridge.js"));
});

test("page_hook batch protocol handles live globals and graceful missing-global fallback", async () => {
  const fs = await import("node:fs");
  const vm = await import("node:vm");
  const navSrc = fs.readFileSync(new URL("../extension/nav_core.js", import.meta.url), "utf8");
  const batchSrc = fs.readFileSync(new URL("../extension/batch_core.js", import.meta.url), "utf8");
  const hookSrc = fs.readFileSync(new URL("../extension/page_hook.js", import.meta.url), "utf8");

  function bootHook(extra) {
    const listeners = [];
    const posted = [];
    const ctx = Object.assign(
      {
        console,
        setTimeout,
        clearTimeout,
        addEventListener: (ev, fn) => {
          if (ev === "message") listeners.push(fn);
        },
        postMessage: (data) => posted.push(data),
      },
      extra || {}
    );
    vm.createContext(ctx);
    const vmWin = vm.runInContext("this", ctx);
    vmWin.window = vmWin;
    vm.runInContext(navSrc, ctx);
    vm.runInContext(batchSrc, ctx);
    vm.runInContext(hookSrc, ctx);
    const send = (payload) => {
      for (const fn of listeners) fn({ source: vmWin, data: Object.assign({ source: "sp-nav-bridge" }, payload) });
    };
    return { ctx, posted, send };
  }

  const nearby = bootHook({progressMarkers:()=>[
    {id:"near",categoryId:"chest",pos:[101,104],name:"near"},
    {id:"done",categoryId:"chest",pos:[100,101],collected:true},
    {id:"room",categoryId:"chest",pos:[100,101],indoor:true}
  ]});
  nearby.send({type:"pose",pose:{state:"tracking",lat:100,lng:100,confidence:.9}});
  nearby.send({type:"nearby_request",filter:"all"});
  assert.equal(nearby.posted.at(-1).type,"nearby_result");
  assert.equal(nearby.posted.at(-1).results.length,1);
  assert.equal(nearby.posted.at(-1).results[0].id,"near");
  nearby.send({type:"pose_stale"});
  nearby.send({type:"nearby_request",filter:"all"});
  assert.equal(nearby.posted.at(-1).ready,false);
  assert.equal(nearby.posted.at(-1).results.length,0);

  // Case 1: missing Gucia Library globals -> graceful ok:false without throwing.
  const missing = bootHook();
  missing.send({ type: "batch_catalog_request" });
  assert.equal(missing.posted.at(-1).type, "batch_catalog");
  assert.equal(missing.posted.at(-1).ok, false);

  // Case 2: live globals -> catalog, apply, and undo all invoke saveProgress & renderers.
  let saved = 0;
  let rendered = 0;
  const markers = [
    { id: "A0001", region: "临河区", categoryId: "chest", itemId: "chest_white", collected: false },
    { id: "A0002", region: "临河区", categoryId: "chest", itemId: "chest_white", collected: true },
  ];
  const live = bootHook({
    progressMarkers: () => markers,
    saveProgress: () => {
      saved += 1;
      return true;
    },
    renderMarkers: () => {
      rendered += 1;
    },
    renderCategories: () => {
      rendered += 1;
    },
    renderRegions: () => {
      rendered += 1;
    },
  });
  live.send({ type: "batch_apply", region: "临河区", itemIds: ["chest_white"], targetCollected: true });
  const applied = live.posted.at(-1);
  assert.equal(applied.type, "batch_result");
  assert.equal(applied.ok, true);
  assert.equal(applied.changed, 1);
  assert.equal(applied.canUndo, true);
  assert.equal(saved, 1);
  assert.equal(rendered, 3);
  assert.equal(markers[0].collected, true);

  live.send({ type: "batch_undo" });
  const undone = live.posted.at(-1);
  assert.equal(undone.type, "batch_result");
  assert.equal(undone.ok, true);
  assert.equal(undone.changed, 1);
  assert.equal(undone.canUndo, false);
  assert.equal(markers[0].collected, false);
  assert.equal(markers[1].collected, true);

  // Case 3: zero-delta apply after a real batch must preserve existing undo record.
  live.send({ type: "batch_apply", region: "临河区", itemIds: ["chest_white"], targetCollected: true });
  assert.equal(live.posted.at(-1).canUndo, true);
  live.send({ type: "batch_apply", region: "临河区", itemIds: ["chest_white"], targetCollected: true });
  assert.equal(live.posted.at(-1).changed, 0);
  assert.equal(live.posted.at(-1).canUndo, true);

  // Case 4: missing or failing saveProgress must roll back mutations and return ok:false.
  const markersFail = [
    { id: "B0001", region: "临河区", categoryId: "chest", itemId: "chest_white", collected: false },
  ];
  const noSave = bootHook({
    progressMarkers: () => markersFail,
  });
  noSave.send({ type: "batch_apply", region: "临河区", itemIds: ["chest_white"], targetCollected: true });
  assert.equal(noSave.posted.at(-1).ok, false);
  assert.equal(markersFail[0].collected, false);

  const falseSave = bootHook({
    progressMarkers: () => markersFail,
    saveProgress: () => false,
  });
  falseSave.send({ type: "batch_apply", region: "临河区", itemIds: ["chest_white"], targetCollected: true });
  assert.equal(falseSave.posted.at(-1).ok, false);
  assert.equal(markersFail[0].collected, false);

  // Case 5: throwing window.L10n labelers fall back cleanly without uncaught exception.
  const badL10n = bootHook({
    progressMarkers: () => markersFail,
    saveProgress: () => true,
    L10n: {
      regionName: () => { throw new Error("boom"); },
      catLabel: () => "",
      itemLabel: () => { throw new Error("boom"); },
    },
  });
  badL10n.send({ type: "batch_catalog_request" });
  const catMsg = badL10n.posted.at(-1);
  assert.equal(catMsg.ok, true);
  assert.equal(catMsg.catalog.regions[0].label, "临河区");

  // Case 6: transient marker failure on batch_undo keeps canUndo true.
  let markersAvailable = true;
  const transient = bootHook({
    progressMarkers: () => (markersAvailable ? markersFail : null),
    saveProgress: () => true,
  });
  transient.send({ type: "batch_apply", region: "临河区", itemIds: ["chest_white"], targetCollected: true });
  assert.equal(transient.posted.at(-1).canUndo, true);
  markersAvailable = false;
  transient.send({ type: "batch_undo" });
  assert.equal(transient.posted.at(-1).ok, false);
  assert.equal(transient.posted.at(-1).canUndo, true);
});
