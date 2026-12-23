(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  let lastLanState = { enabled: false, lan_ip: null, pair_url: "", pair_code: "" };
  let lastAutoMark = { enabled: true, ready: true, count: 0, can_undo: false, last_event: null, pending_confirm: null };
  let lastQrUrl = "";
  let monitorsPopulated = false;
  let ipsPopulated = false;
  let toastTimer = null;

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

  function formatPose(pose) {
    if (!pose) return "正在启动视觉引擎...";
    const st = pose.state || "idle";
    if (st === "tracking") return `定位追踪中 (${Math.round(pose.x)}, ${Math.round(pose.y)})`;
    if (st === "locking") return "正在识别大地图锁点...";
    if (st === "paused") return "已手动暂停追踪";
    if (st === "lost") return "暂时丢锁 · 游戏内按 M 重锁";
    if (st === "loading") return "正在加载 6144×4096 底图与标点缓存...";
    return "等待游戏内按 M 打开大地图锁点";
  }

  function formatPairCode(code) {
    const s = String(code || "------");
    return s.length === 6 ? s.slice(0, 3) + " " + s.slice(3) : s;
  }

  function applyState(st) {
    const pose = st.pose || {};
    const pState = pose.state || "idle";
    $("st-dot").className = "dot " + pState;
    $("st-text").textContent = formatPose(pose);
    $("st-backend").textContent = st.backend === "winrt" ? "WinRT WGC" : (st.backend || "Ready");
    $("btn-pause").textContent = pState === "paused" ? "继续" : "暂停";

    // Progress
    const sc = Number(st.surface_collected_count || 0);
    const stot = Number(st.surface_total || 0);
    const totAll = Number(st.total_collected || 0);
    const pct = stot > 0 ? Math.round((sc / stot) * 1000) / 10 : 0;
    $("prog-col").textContent = String(sc);
    $("prog-tot").textContent = `/ ${stot} 地表点位`;
    $("prog-pct").textContent = `${pct}%`;
    $("prog-fill").style.width = `${Math.min(100, pct)}%`;
    $("prog-extra").textContent = totAll > sc ? `含室内共 ${totAll} 项` : "";
    if (st.sync_status) $("sync-text").textContent = st.sync_status;

    // Radar stats
    $("stat-lb").textContent = `${st.clients_loopback || 0} 台`;
    $("stat-lan").textContent = `${st.clients_lan || 0} 台`;
    $("radar-scale").textContent = st.scale ? `比例 ${st.scale}x` : "待自动标定";

    // Auto-mark chest status
    const am = st.auto_mark || { enabled: true, ready: true, count: 0, can_undo: false, last_event: null, pending_confirm: null };
    lastAutoMark = am;
    if ($("automark-switch")) {
      $("automark-switch").classList.toggle("on", Boolean(am.enabled));
    }
    if ($("automark-sub")) {
      if (!am.enabled) {
        $("automark-sub").textContent = "已关闭（仅手动或批量标注）";
      } else if (am.last_event && am.last_event.name) {
        $("automark-sub").textContent = `本次已标 ${am.count} 个 · 最近：${am.last_event.name}`;
      } else {
        $("automark-sub").textContent = "开启中 · 丢锁或不确定时会先弹窗询问";
      }
    }
    if ($("btn-automark-undo")) {
      $("btn-automark-undo").style.display = am.can_undo ? "inline-flex" : "none";
    }
    if ($("automark-confirm")) {
      const pc = am.pending_confirm;
      if (pc && pc.marker_id) {
        const lbl = pc.region ? `${pc.name || "点位"}（${pc.region}）` : (pc.name || "点位");
        $("automark-confirm-text").textContent = `检测到奖励：是否标记「${lbl}」？（${pc.reason || "请确认"}）`;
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
        opt.textContent = `显示器 #${m.index} (${m.width}×${m.height})`;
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
      showToast("已在浏览器打开原版完整副屏地图");
    } catch (e) {
      window.open("/gucia/", "_blank");
    }
  };

  $("btn-open-debug").onclick = () => postJson("/api/ui/open-debug").catch(() => window.open("/debug", "_blank"));

  $("btn-ext-help").onclick = () => {
    openModal(
      "原站 Chrome 扩展兼容说明",
      `<p>本软件点击「在浏览器打开副屏地图」即可免装插件使用 100% 完整原版 Gucia 地图。</p>
       <p>如果你仍习惯直接访问 <b>gucia-library.pages.dev</b> 官方网站，本软件后台依然完全兼容原扩展：</p>
       <div class="code-box">1. 打开 chrome://extensions 并开启「开发者模式」<br>2. 点击「加载未打包的扩展程序」，选择本项目内的 extension 文件夹<br>3. 打开官方网页即可自动连接</div>`,
      [{ label: "知道了", cls: "btn-gold" }]
    );
  };

  async function toggleLan(enable) {
    const ip = $("sel-ip").value || "";
    try {
      const res = await postJson("/api/ui/lan", { enabled: enable, ip });
      if (res.qr_svg) {
        lastQrUrl = res.lan.pair_url || "";
        $("qr-frame").innerHTML = res.qr_svg;
      }
      showToast(enable ? `手机无线副屏已开启 (${ip})` : "已关闭手机无线副屏并断开局域网");
    } catch (e) {
      showToast("操作失败：" + e.message, 3500);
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
      showToast("已复制手机配对链接");
    } catch (_e) {
      showToast("复制失败，请直接扫码");
    }
  };

  $("btn-rotate-lan").onclick = async () => {
    try {
      await postJson("/api/lan/rotate");
      lastQrUrl = "";
      showToast("已刷新令牌与 6 位配对码，旧手机已断开");
    } catch (e) {
      showToast("刷新失败：" + e.message);
    }
  };

  $("btn-relock").onclick = () =>
    postJson("/api/command", { action: "lock_bigmap" })
      .then(() => showToast("已触发重锁，请在游戏内按一次 M"))
      .catch((e) => showToast(e.message));

  $("btn-pause").onclick = () =>
    postJson("/api/command", { action: "toggle_pause" }).catch((e) => showToast(e.message));

  $("btn-roi").onclick = () =>
    postJson("/api/ui/select-roi")
      .then(() => showToast("已打开主屏框选器：拖动红金框选定小地图后按 Enter 确认"))
      .catch((e) => showToast("启动框选器失败：" + e.message));

  if ($("automark-toggle-wrap")) {
    $("automark-toggle-wrap").onclick = async () => {
      const next = !lastAutoMark.enabled;
      try {
        await postJson("/api/ui/auto-mark", { enabled: next });
        showToast(next ? "已开启开箱/清怪自动标点（丢锁时保守弹窗确认）" : "已关闭开箱/清怪自动标点");
      } catch (e) {
        showToast("切换失败：" + e.message);
      }
    };
  }

  if ($("btn-automark-undo")) {
    $("btn-automark-undo").onclick = async () => {
      try {
        const r = await postJson("/api/auto-mark/undo");
        showToast(`已撤销自动标点：${(r.undone && r.undone.name) || "点位"}`);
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
        showToast(`已确认标记：${(r.confirmed && r.confirmed.name) || "点位"}`);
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
        showToast("已忽略本次候选点位");
      } catch (e) {
        showToast(e.message);
      }
    };
  }

  $("sel-monitor").onchange = () => {
    const idx = Number($("sel-monitor").value);
    postJson("/api/ui/switch-monitor", { monitor_index: idx })
      .then(() => showToast(`已切换抓屏至显示器 #${idx}`))
      .catch((e) => showToast("切换失败：" + e.message));
  };

  $("btn-export").onclick = () => {
    window.location.href = "/api/progress/export";
    showToast("正在导出 Gucia 互通进度 JSON...");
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
        "选择进度导入模式",
        `<p>已选择文件：<b>${f.name}</b></p>
         <p>• <b>合并导入（推荐）</b>：保留当前软件已有已清记录，补上文件里新增的已清项。<br>• <b>覆盖恢复</b>：与 Gucia 原版一致，完全替换为该备份文件。</p>`,
        [
          { label: "取消" },
          {
            label: "覆盖恢复",
            cls: "btn-danger",
            onClick: () => runImport(parsed, "replace"),
          },
          {
            label: "合并导入（推荐）",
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
      "确认清空全部进度",
      "<p>确定要清空所有已清点位进度吗？清空后电脑副屏与手机副屏会同步归零，建议先点击「导出 Gucia JSON」留一份备份。</p>",
      [
        { label: "取消" },
        {
          label: "确认清空",
          cls: "btn-danger",
          onClick: () =>
            postJson("/api/progress", { action: "clear" })
              .then(() => showToast("已清空全部进度"))
              .catch((e) => showToast(e.message)),
        },
      ]
    );
  };

  // Live 2Hz radar thumbnail refresh
  setInterval(() => {
    const img = $("radar-img");
    if (img) img.src = "/api/frame.jpg?t=" + Date.now();
  }, 600);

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

  connectControl();
})();
