(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const i18n = globalThis.__SP_NAV_I18N__;
  const t = (k, v) => (i18n ? i18n.t(k, v) : k);

  let lastStateObj = null;
  let lastLanState = { enabled: false, lan_ip: null, pair_url: "", pair_code: "" };
  let lastAutoMark = { enabled: true, ready: true, count: 0, can_undo: false, last_event: null, pending_confirm: null };
  let lastQrUrl = "";
  let monitorsPopulated = false;
  let ipsPopulated = false;
  let langSyncedFromServer = false;
  let toastTimer = null;

  function populateLangSelector() {
    const sel = $("sel-lang");
    if (!sel || !i18n) return;
    sel.innerHTML = "";
    for (const opt of i18n.OPTIONS) {
      const o = document.createElement("option");
      o.value = opt.code;
      o.textContent = opt.label;
      if (opt.code === i18n.getPref()) o.selected = true;
      sel.appendChild(o);
    }
    sel.onchange = async () => {
      const next = sel.value || "auto";
      i18n.setLang(next);
      applyTranslations();
      try {
        await postJson("/api/ui/language", { language: next });
        showToast(t("toast_lang_changed"));
      } catch (_e) {}
    };
  }

  function applyTranslations() {
    if (!i18n) return;
    i18n.applyDom(document);
    document.title = t("app_page_title");
    monitorsPopulated = false;
    if (lastStateObj) applyState(lastStateObj);
  }

  populateLangSelector();
  if (i18n) {
    i18n.applyDom(document);
    document.title = t("app_page_title");
  }

  function showToast(msg, ms) {
    const el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), ms || 2800);
  }

  function openModal(title, bodyHtml, buttons) {
    $("modal-title").textContent = title;
    $("modal-body").innerHTML = bodyHtml;
    const act = $("modal-actions");
    act.innerHTML = "";
    for (const b of buttons) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn " + (b.cls || "");
      btn.textContent = b.label;
      btn.onclick = () => {
        closeModal();
        if (b.onClick) b.onClick();
      };
      act.appendChild(btn);
    }
    $("modal-backdrop").classList.add("open");
  }

  function closeModal() {
    $("modal-backdrop").classList.remove("open");
  }

  $("modal-backdrop").addEventListener("click", (e) => {
    if (e.target === $("modal-backdrop")) closeModal();
  });

  function formatPose(pose, lockConfirmed) {
    if (!pose) return t("st_loading");
    const st = pose.state || "idle";
    if (st === "tracking") return t("st_tracking", { x: Math.round(pose.x), y: Math.round(pose.y) });
    if (st === "locking") return lockConfirmed ? t("st_lock_confirmed") : t("st_locking");
    if (st === "calibrating") return t("st_calibrating");
    if (st === "paused") return t("st_paused");
    if (st === "lost") return t("st_lost");
    if (st === "loading") return t("st_loading");
    return t("st_idle");
  }

  function formatPairCode(code) {
    const s = String(code || "------");
    return s.length === 6 ? s.slice(0, 3) + " " + s.slice(3) : s;
  }

  function applyState(st) {
    lastStateObj = st;
    if (i18n && !langSyncedFromServer && typeof st.language === "string" && st.language) {
      langSyncedFromServer = true;
      if (st.language !== i18n.getPref()) {
        i18n.setLang(st.language, true);
        i18n.applyDom(document);
        document.title = t("app_page_title");
        if ($("sel-lang")) $("sel-lang").value = i18n.getPref();
      }
    }
    const pose = st.pose || {};
    const pState = pose.state || "idle";
    const game = st.game || null;
    const isGameWinMode = Boolean(game && game.capture_mode === "game_window");
    if (isGameWinMode && !game.running) {
      $("st-dot").className = "dot idle";
      $("st-text").textContent = t("st_waiting_game", { proc: game.process_name || "SilverPalaceClient-Win64-Shipping.exe" });
      $("st-backend").textContent = t("backend_waiting_game");
    } else if (isGameWinMode && game.minimized) {
      $("st-dot").className = "dot paused";
      $("st-text").textContent = t("st_game_minimized");
      $("st-backend").textContent = t("backend_game_minimized");
    } else {
      $("st-dot").className = "dot " + pState;
      $("st-text").textContent = formatPose(pose, Boolean(st.lock_confirmed));
      if (isGameWinMode && st.backend === "winrt_window") {
        const resTag = game.width > 0 && game.height > 0 ? ` · ${game.width}×${game.height}` : "";
        $("st-backend").textContent = t("backend_winrt_window") + resTag;
      } else {
        $("st-backend").textContent = st.backend === "winrt" ? "WinRT WGC" : (st.backend || "Ready");
      }
    }
    $("btn-pause").textContent = pState === "paused" ? t("btn_resume") : t("btn_pause");

    // Progress
    const sc = Number(st.surface_collected_count || 0);
    const stot = Number(st.surface_total || 0);
    const totAll = Number(st.total_collected || 0);
    const pct = stot > 0 ? Math.round((sc / stot) * 1000) / 10 : 0;
    $("prog-col").textContent = String(sc);
    $("prog-tot").textContent = t("prog_surface_unit", { total: stot });
    $("prog-pct").textContent = `${pct}%`;
    $("prog-fill").style.width = `${Math.min(100, pct)}%`;
    $("prog-extra").textContent = totAll > sc ? t("prog_extra_indoor", { total: totAll }) : "";
    if (st.sync_status && (i18n ? i18n.getLang().startsWith("zh") : true)) {
      $("sync-text").textContent = st.sync_status;
    }

    // Radar stats
    $("stat-lb").textContent = t("stat_unit", { n: st.clients_loopback || 0 });
    $("stat-lan").textContent = t("stat_unit", { n: st.clients_lan || 0 });
    const activeModeTag = pose.mode === "rotating" ? t("minimap_mode_rotating") : t("minimap_mode_north_up");
    const scaleBase = st.scale ? t("radar_scale_fmt", { scale: st.scale }) : t("radar_scale_pending");
    $("radar-scale").textContent = `${scaleBase} · ${activeModeTag}`;
    if ($("sel-minimap-mode") && st.minimap_mode && $("sel-minimap-mode").value !== st.minimap_mode) {
      $("sel-minimap-mode").value = st.minimap_mode;
    }

    // Auto-mark status
    const am = st.auto_mark || { enabled: true, ready: true, count: 0, can_undo: false, last_event: null, pending_confirm: null };
    lastAutoMark = am;
    if ($("automark-switch")) {
      $("automark-switch").classList.toggle("on", Boolean(am.enabled));
    }
    if ($("automark-sub")) {
      if (!am.enabled) {
        $("automark-sub").textContent = t("automark_sub_off");
      } else if (am.last_event && am.last_event.name) {
        $("automark-sub").textContent = t("automark_sub_count", { count: am.count, name: am.last_event.name });
      } else {
        $("automark-sub").textContent = t("automark_sub_on");
      }
    }
    if ($("btn-automark-undo")) {
      $("btn-automark-undo").style.display = am.can_undo ? "inline-flex" : "none";
    }
    if ($("automark-confirm")) {
      const pc = am.pending_confirm;
      if (pc && pc.marker_id) {
        const lbl = pc.region ? `${pc.name || ""} (${pc.region})` : (pc.name || "");
        $("automark-confirm-text").textContent = t("automark_confirm_msg", { label: lbl, reason: pc.reason || "" });
        $("automark-confirm").style.display = "flex";
      } else {
        $("automark-confirm").style.display = "none";
      }
    }

    // Monitors dropdown
    if (!monitorsPopulated && Array.isArray(st.monitors) && st.monitors.length > 0) {
      const sel = $("sel-monitor");
      sel.innerHTML = "";
      for (const m of st.monitors) {
        const opt = document.createElement("option");
        opt.value = String(m.index);
        opt.textContent = t("monitor_label", { index: m.index, w: m.width, h: m.height });
        if (m.index === st.monitor_index) opt.selected = true;
        sel.appendChild(opt);
      }
      monitorsPopulated = true;
    }

    // LAN IP dropdown
    if (!ipsPopulated && Array.isArray(st.lan_ips) && st.lan_ips.length > 0) {
      const sel = $("sel-ip");
      sel.innerHTML = "";
      for (const ip of st.lan_ips) {
        const opt = document.createElement("option");
        opt.value = ip;
        opt.textContent = ip;
        if (st.lan && st.lan.lan_ip === ip) opt.selected = true;
        sel.appendChild(opt);
      }
      ipsPopulated = true;
    }

    // LAN state & QR
    const lan = st.lan || { enabled: false };
    lastLanState = lan;
    $("lan-switch").classList.toggle("on", Boolean(lan.enabled));
    $("lan-empty").style.display = lan.enabled ? "none" : "flex";
    $("lan-active").style.display = lan.enabled ? "flex" : "none";
    if (lan.enabled) {
      $("pair-code").textContent = formatPairCode(lan.pair_code);
      if (lan.lan_ip) $("sel-ip").value = lan.lan_ip;
      if (lan.pair_url && lan.pair_url !== lastQrUrl && st.qr_svg) {
        lastQrUrl = lan.pair_url;
        $("qr-frame").innerHTML = st.qr_svg;
      }
    } else {
      lastQrUrl = "";
    }
  }

  async function postJson(url, body) {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) throw new Error(j.error || `HTTP ${r.status}`);
    return j;
  }

  // Controls wiring
  $("btn-open-map").onclick = async () => {
    try {
      await postJson("/api/ui/open-map");
      showToast(t("toast_opened_map"));
    } catch (e) {
      window.open("/gucia/", "_blank");
    }
  };

  $("btn-open-debug").onclick = () => postJson("/api/ui/open-debug").catch(() => window.open("/debug", "_blank"));

  $("btn-ext-help").onclick = () => {
    openModal(t("modal_ext_title"), t("modal_ext_body"), [{ label: t("modal_ok"), cls: "btn-gold" }]);
  };

  async function toggleLan(enable) {
    const ip = $("sel-ip").value || "";
    try {
      const res = await postJson("/api/ui/lan", { enabled: enable, ip });
      if (res.qr_svg) {
        lastQrUrl = res.lan.pair_url || "";
        $("qr-frame").innerHTML = res.qr_svg;
      }
      showToast(enable ? t("toast_lan_on", { ip }) : t("toast_lan_off"));
    } catch (e) {
      showToast(e.message, 3500);
    }
  }

  $("lan-toggle-wrap").onclick = () => toggleLan(!lastLanState.enabled);
  $("btn-lan-enable-cta").onclick = () => toggleLan(true);
  $("sel-ip").onchange = () => {
    if (lastLanState.enabled) toggleLan(true);
  };

  $("btn-copy-url").onclick = async () => {
    if (!lastLanState.pair_url) return;
    try {
      await navigator.clipboard.writeText(lastLanState.pair_url);
      showToast(t("toast_copied_url"));
    } catch (_e) {
      showToast(t("toast_copy_fail"));
    }
  };

  $("btn-rotate-lan").onclick = async () => {
    try {
      await postJson("/api/lan/rotate");
      lastQrUrl = "";
      showToast(t("toast_rotated"));
    } catch (e) {
      showToast(e.message);
    }
  };

  $("btn-relock").onclick = () =>
    postJson("/api/command", { action: "lock_bigmap" })
      .then(() => showToast(t("toast_relock")))
      .catch((e) => showToast(e.message));

  $("btn-pause").onclick = () =>
    postJson("/api/command", { action: "toggle_pause" }).catch((e) => showToast(e.message));

  $("btn-roi").onclick = () =>
    postJson("/api/ui/select-roi")
      .then(() => showToast(t("toast_roi_opened")))
      .catch((e) => showToast(e.message));

  if ($("automark-toggle-wrap")) {
    $("automark-toggle-wrap").onclick = async () => {
      const next = !lastAutoMark.enabled;
      try {
        await postJson("/api/ui/auto-mark", { enabled: next });
        showToast(next ? t("toast_automark_on") : t("toast_automark_off"));
      } catch (e) {
        showToast(e.message);
      }
    };
  }

  if ($("btn-automark-undo")) {
    $("btn-automark-undo").onclick = async () => {
      try {
        const r = await postJson("/api/auto-mark/undo");
        showToast(t("toast_automark_undone", { name: (r.undone && r.undone.name) || "" }));
      } catch (e) {
        showToast(e.message);
      }
    };
  }

  if ($("btn-automark-yes")) {
    $("btn-automark-yes").onclick = async () => {
      const mid = lastAutoMark.pending_confirm ? lastAutoMark.pending_confirm.marker_id : "";
      try {
        const r = await postJson("/api/auto-mark/confirm", { marker_id: mid });
        showToast(t("toast_automark_confirmed", { name: (r.confirmed && r.confirmed.name) || "" }));
      } catch (e) {
        showToast(e.message);
      }
    };
  }

  if ($("btn-automark-no")) {
    $("btn-automark-no").onclick = async () => {
      const mid = lastAutoMark.pending_confirm ? lastAutoMark.pending_confirm.marker_id : "";
      try {
        await postJson("/api/auto-mark/dismiss", { marker_id: mid });
        showToast(t("toast_automark_dismissed"));
      } catch (e) {
        showToast(e.message);
      }
    };
  }

  $("sel-monitor").onchange = () => {
    const idx = Number($("sel-monitor").value);
    postJson("/api/ui/switch-monitor", { monitor_index: idx })
      .then(() => showToast(t("toast_monitor_switched", { idx })))
      .catch((e) => showToast(e.message));
  };

  if ($("sel-minimap-mode")) {
    $("sel-minimap-mode").onchange = () => {
      const mode = $("sel-minimap-mode").value;
      postJson("/api/ui/minimap-mode", { mode })
        .then(() => {
          const lbl = t(`minimap_mode_${mode}`);
          showToast(t("toast_minimap_mode_changed", { mode: lbl }));
        })
        .catch((e) => showToast(e.message));
    };
  }

  $("btn-export").onclick = () => {
    window.location.href = "/api/progress/export";
    showToast(t("toast_exporting"));
  };

  $("btn-import").onclick = () => {
    const inp = $("import-input");
    inp.onchange = async () => {
      const f = inp.files && inp.files[0];
      inp.value = "";
      if (!f) return;
      let parsed;
      try {
        parsed = JSON.parse(await f.text());
      } catch (_e) {
        showToast("文件不是合法的 JSON 格式", 3500);
        return;
      }
      openModal(
        t("modal_import_title"),
        t("modal_import_body", { file: f.name }),
        [
          { label: t("modal_cancel") },
          {
            label: t("modal_import_replace"),
            cls: "btn-danger",
            onClick: () => runImport(parsed, "replace"),
          },
          {
            label: t("modal_import_merge"),
            cls: "btn-gold",
            onClick: () => runImport(parsed, "merge"),
          },
        ]
      );
    };
    inp.click();
  };

  async function runImport(parsed, mode) {
    try {
      const res = await postJson("/api/progress", { action: "import", mode, data: parsed });
      showToast(`导入成功：当前已清 ${res.surface_collected_count} 个地表点位`, 3200);
    } catch (e) {
      showToast("导入失败：" + e.message, 4000);
    }
  }

  $("btn-refresh-assets").onclick = async () => {
    const btn = $("btn-refresh-assets");
    btn.disabled = true;
    btn.textContent = "检查中...";
    try {
      const res = await postJson("/api/assets/refresh");
      if (res.warning) showToast(res.warning, 4000);
      else if (res.offline) showToast("当前无法连接网站，继续使用本地缓存");
      else if (res.updated_files && res.updated_files.length)
        showToast("已同步最新更新：" + res.updated_files.join(", "), 3500);
      else showToast("地图与标点已是最新版本");
    } catch (e) {
      showToast("检查失败：" + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "检查更新";
    }
  };

  $("btn-open-dir").onclick = () =>
    postJson("/api/ui/open-data-dir").catch((e) => showToast(e.message));

  $("btn-clear").onclick = () => {
    openModal(
      t("modal_clear_title"),
      t("modal_clear_body"),
      [
        { label: t("modal_cancel") },
        {
          label: t("modal_clear_confirm"),
          cls: "btn-danger",
          onClick: () =>
            postJson("/api/progress", { action: "clear" })
              .then(() => showToast(t("toast_cleared")))
              .catch((e) => showToast(e.message)),
        },
      ]
    );
  };

  // 雷达预览：可见性感知 + ETag 条件请求 + Blob 双缓冲串行刷新，避免后台空转、重复编码与切帧闪烁
  (function startRadarPreviewLoop() {
    const img = $("radar-img");
    if (!img) return;
    let timer = null;
    let inFlight = false;
    let lastEtag = "";
    let currentObjUrl = "";

    function scheduleNext(delayMs) {
      clearTimeout(timer);
      if (document.hidden) return;
      timer = setTimeout(fetchFrame, delayMs);
    }

    async function fetchFrame() {
      if (document.hidden || inFlight) return;
      inFlight = true;
      try {
        const headers = lastEtag ? { "If-None-Match": lastEtag } : {};
        const resp = await fetch("/api/frame.jpg", { cache: "no-store", headers });
        if (resp.status === 304 || !resp.ok) return;
        const etag = resp.headers.get("ETag") || "";
        const blob = await resp.blob();
        if (!blob || blob.size === 0) return;
        const nextUrl = URL.createObjectURL(blob);
        const pre = new Image();
        pre.onload = () => {
          img.src = nextUrl;
          if (currentObjUrl) URL.revokeObjectURL(currentObjUrl);
          currentObjUrl = nextUrl;
          if (etag) lastEtag = etag;
        };
        pre.onerror = () => {
          URL.revokeObjectURL(nextUrl);
        };
        pre.src = nextUrl;
      } catch (_e) {
        // 请求失败时保留上一帧画面，等待下次轮询恢复
      } finally {
        inFlight = false;
        scheduleNext(600);
      }
    }

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        clearTimeout(timer);
      } else {
        fetchFrame();
      }
    });
    window.addEventListener("beforeunload", () => {
      if (currentObjUrl) URL.revokeObjectURL(currentObjUrl);
    });

    fetchFrame();
  })();

  // Control WebSocket (live state + clean window-close lifecycle)
  function connectControl() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(proto + "//" + window.location.host + "/ws/control");
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg && msg.type === "control_state") applyState(msg);
      } catch (_e) {}
    };
    ws.onclose = () => {
      setTimeout(connectControl, 800);
    };
  }

  // 高 DPI 或旧配置文件导致独立 App 窗口偏小时，按当前屏幕逻辑可用区自动补足初始尺寸
  (function ensureReadableAppWindow() {
    try {
      const availW = Number(window.screen && window.screen.availWidth) || 0;
      const availH = Number(window.screen && window.screen.availHeight) || 0;
      if (availW < 960 || availH < 680) return;
      if (window.innerWidth < 940 || window.innerHeight < 700) {
        const targetW = Math.min(1080, availW - 40);
        const targetH = Math.min(760, availH - 40);
        if (targetW > window.outerWidth || targetH > window.outerHeight) {
          window.resizeTo(targetW, targetH);
        }
      }
    } catch (_e) {}
  })();

  connectControl();
})();
