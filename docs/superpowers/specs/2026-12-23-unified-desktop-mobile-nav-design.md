# 《白银之城》一体化桌面控制台与手机无线副屏导航设计规格

**日期**：2026-12-23  
**项目目录**：`<project-root>`  
**前置基础**：复用现有 PC 端纯视觉识别引擎（WinRT WGC / `mss` + 大地图初锁 + 左上角小地图跟跑）与 `gucia-library.pages.dev` 的开源底图/标点数据（MulanPSL-1.0，保留原作者署名）。

---

## 1. 背景与目标（Intent & Why）

此前版本存在明显的“割裂感”：需要分别双击 `安装依赖.bat`、`框选小地图.bat`、`启动导航.bat`，还要手动打开 Chrome 开发者模式加载扩展，再去网页里倒腾数据。本版本将整套流程整合为**一款开箱即用的一体化桌面小软件**——只有一个入口，打开后在一个干净的无黑框桌面窗口里就能直接选择「**电脑浏览器副屏**」或「**手机/平板无线副屏**」，并直接在软件内管理进度导入/导出、小地图框选与实时状态。

### 1.1 核心目标（Goals）
- **单一入口、无黑框桌面软件体验**：
  - 用户和朋友只需双击唯一入口 **`白银之城导航.bat`**（首次运行自动创建 `.venv` 并安装依赖；之后自动以 `pythonw.exe` 无黑框启动独立暗金主题原生桌面软件窗口，关闭窗口即干净退出后台服务）。
- **软件内一键切换播放方式（可同时开，零重启）**：
  - **🖥️ 电脑浏览器副屏（免装扩展秒开）**：点击「在浏览器打开副屏地图」直接打开软件内置的本地响应式地图 `http://127.0.0.1:18765/map`，**不再强制安装 Chrome 插件**，秒开 6144×4096 底图与 1,500+ 标点，自带实时金色方向箭头、轨迹、筛选与区域一键批清/撤销；同时完整保留原有 `extension/`，兼容偏好原站 `gucia-library.pages.dev` 的玩家。
  - **📱 手机/平板无线副屏（iPhone / Android 通用 PWA）**：在软件内点击开启「手机无线副屏」开关，后台**热绑定**选定局域网 IP 端口（不中断电脑浏览器连接），窗口内直接渲染高清二维码与 6 位配对码；手机同 Wi-Fi 扫码即开全屏触屏地图，支持“添加到主屏幕”当独立 App 运行；关闭开关即刻关闭局域网监听并踢断局域网连接。
- **软件内统一数据管理 + 多端实时同步**：
  - 电脑副屏地图与手机副屏地图共享同一份电脑端进度文件 `data/progress.json`，且任一端勾选/批量清点后通过 WebSocket 实时广播，**电脑地图、手机地图与桌面软件进度计数三端实时同步**。
  - 桌面软件内置**原生 Windows 文件弹窗**实现：一键**导出 Gucia Library 100% 互通 JSON**（`__idScheme: "region-blocks-v1"`）、一键**导入 Gucia JSON**（弹窗可选「合并导入（默认）」或「覆盖恢复」）、一键打开数据目录、以及带二次确认的清空进度。
- **上游地图与标点自动同步（紧跟 Gucia 网站更新）**：
  - 本地缓存不锁死旧数据！每次软件启动时自动在后台静默校验 Gucia 网站的 HTTP `ETag`（`If-None-Match` 条件请求，无更新返回 `304` 零流量），一旦作者新增宝箱、修正错位标点或更新底图 `map.webp`，自动原子更新本地缓存、按需重建底图特征索引并通知已打开的电脑/手机地图即时刷新，**绝不丢失玩家已清进度**；
  - 桌面软件内置「**🔄 检查并更新地图数据**」一键按钮并展示当前缓存标点数量与同步状态；断网/节点波动时自动静默降级使用本地缓存，绝不卡死启动。
- **软件内一体化校准与监控**：
  - 直接在桌面软件窗口内嵌 160×160 实时小地图画面预览（带参考圆环）、一键调起主屏「框选小地图」覆盖层（确认后热生效，无需重启软件）、切换游戏显示器、一键「重锁大地图 / 暂停追踪」。

### 1.2 非目标（Non-Goals）
- 不做运行在手机本机上的游戏截屏/悬浮窗 APK/IPA（iOS 不可行，安卓跑 UE5 本身已满载）。
- 不做公网穿透或云端账号，仅服务本机与同一家庭 Wi-Fi 局域网。
- 不把 Gucia Library 的 `map.webp` / `data.js` 打包进分享压缩包（仅在首次运行时于用户本机自动联网缓存，并显著保留 `Gucia Library · 五号 Hyperlayer (MulanPSL-1.0)` 署名与出处）。
- 首版内置地图仅覆盖主城地表大地图（`map.webp`），不含地下下水道蓝图追踪。
- 本阶段不强制打包成 150MB+ 的 PyInstaller 单文件 `.exe`（保持轻量透明开源脚本包，朋友双击唯一 `.bat` 自动建环境启动；后续如需免 Python 单 `.exe` 可直接基于同一 `tracker/desktop_app.py` 入口打包）。

### 1.3 反目标（Anti-Goals）
- **默认暴露局域网端口**：软件刚打开时仅监听 `127.0.0.1:18765`，不弹 Windows 防火墙警告；只有用户主动开启「手机无线副屏」才绑定局域网 IP 且强制令牌鉴权。
- **拖累电脑游戏帧率**：桌面窗口仅 2Hz 刷新预览图与状态文字，视觉引擎严格复用现有 4Hz 单线程 + 静止跳帧 + WinRT WGC 零停顿捕获管线。
- **窗口关闭后残留僵尸进程**：关闭桌面窗口必须同步取消后台追踪循环、关闭所有 WebSocket 与 aiohttp 服务、释放 WinRT 采集器。

---

## 2. 约束条件与已核实前提（Constraints）

- **Windows 双监听已实测可行**：在同一 aiohttp `AppRunner` 中同时绑定 `127.0.0.1:18765` 与指定私有局域网 IP `<LAN_IP>:18765` 已在本机实测通过（`DUAL_BIND_OK`），因此开启/关闭手机副屏或切换网卡 IP 无需重启服务，也绝不中断电脑副屏连接。
- **Python 原生 GUI 零新增重依赖**：本机 `.venv` 已验证自带 `tkinter 8.6` 与 `Pillow (ImageTk)`，仅需在 `requirements.txt` 增加纯 Python 无依赖的 `segno`（约 100 KB）即可在桌面窗口与网页直接生成高清二维码。
- **Gucia Library 数据与协议（已核对 live 源码）**：
  - `POINT_ID_SCHEME = "region-blocks-v1"`；导出格式为 `{ "__idScheme": "region-blocks-v1", "<markerId>": true/false, "__notes"?: { "<markerId>": "..." } }`（所有点位 ID 值为严格布尔值）。
  - 静态资源 URL：`https://gucia-library.pages.dev/data.js`、`./assets/vendor/leaflet/leaflet.js`、`./assets/vendor/leaflet/leaflet.css`；下载须携带非默认 `User-Agent: SilverPalaceNav/1.0`（否则 Cloudflare 返回 403）。
  - `data.js` 的 `pos` 已是 `L.CRS.Simple` `[lat, lng]`；地表模式过滤 `m.indoor` 与 `m.provisional`，缺省 `region` 按 `name.lastIndexOf('-')` 后缀解析，缺省 `rewards` 回退 `REWARD_TEMPLATES[m.itemId]`。
- **多网卡选址与防火墙**：优先选择具有默认路由的私有局域网 IPv4（`192.168.x.x` / `10.x.x.x` / `172.16–31.x.x`），过滤 `127.*`、`169.254.*` 与常见虚拟网卡；首次开启手机副屏时需在 Windows 防火墙弹窗勾选“专用网络”放行；桌面窗口提供网卡下拉菜单一键切换。
- **iOS Safari & Android Chrome PWA 兼容**：
  - 提供 `/mobile/manifest.webmanifest`、`apple-mobile-web-app-capable`、`viewport-fit=cover`；
  - 针对 iOS 添加到主屏幕后 Cookie 罐隔离问题，采用双层凭证：扫码 URL 带 16 位 `lan_token` 种入 `HttpOnly` Cookie，主屏幕手动配对可输入窗口显示的 **6 位启动配对码**（带防爆破限流）。

---

## 3. 方案比较与选择（Approaches）

| 方案 | 核心做法 | 优点 | 缺点 / 代价 | 结论 |
| :--- | :--- | :--- | :--- | :--- |
| **方案 1（采用）**：单一入口 `白银之城导航.bat` → 原生桌面软件窗口（Tkinter + Pillow）+ 内置统一响应式本地地图 `/map` + 热开关手机无线 PWA + 保留旧 Chrome 扩展兼容 | 打开即见独立软件窗口，内置电脑浏览器/手机二维码切换、原生文件弹窗导入导出、框选小地图与实时预览；电脑和手机共用 `/map` 与 `data/progress.json` | **极强一体感**；无黑框；电脑免装插件秒开；电脑/手机进度实时同步；零重量级框架膨胀（分享包 < 100 KB） | 需本机已装 Python 3.10+（首次运行自动建 `.venv` 装包） | **采用**（用户已确认） |
| **方案 2**：浏览器网页控制台 | 启动后打开网页仪表盘做控制中心 | 样式自由度高 | 后台仍留黑框；无法用原生文件弹窗；像脚本拼盘不像软件 | 不采用 |
| **方案 3**：Electron / PyQt 打包独立 `.exe` | 把 Chromium/Qt 和 Python 全打进 exe | 朋友免装 Python | 安装包 150–300 MB，杀软易误报，迭代分发慢；可留作未来可选打包步骤 | 首版不采用 |

---

## 4. 系统设计（Design）

```
[双击唯一入口] 白银之城导航.bat
   │  (首次自动创建 .venv 并安装 requirements.txt，随后以 pythonw.exe 无黑框拉起并退出黑框)
   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                白银之城导航 · 一体化桌面控制台 (tracker/desktop_app.py)     │
│  顶部状态条: ● 追踪中 (x, y) | winrt | [重锁] [暂停] [框选小地图] [显示器▼]│
├───────────────────────────────────┬─────────────────────────────────────┤
│  🖥️ 电脑浏览器副屏                 │  💾 扫图进度与数据 (142 / 1,538)     │
│   [ 在浏览器打开副屏地图 (/map) ]   │   [导出 Gucia JSON] [导入 Gucia JSON]│
│   [调试页]  [仍用原站扩展说明]      │   [🔄 更新地图数据] [目录] [清空]     │
├───────────────────────────────────┼─────────────────────────────────────┤
│  📱 手机 / 平板无线副屏             │  🎯 实时小地图预览 (160×160 + 参考环) │
│   开关: [ 开启 / 关闭手机无线副屏 ] │   ┌─────────────┐                     │
│   网卡: [ 192.168.1.10 ▼ ]       │   │  实时小地图  │  比例: 1.48x        │
│   ┌───────┐ 扫码打开全屏 PWA       │   │   圆形画面   │  已连: 本机1 手机1   │
│   │  QR   │ 6位配对码: 482916     │   └─────────────┘                     │
│   └───────┘ [复制链接] [刷新令牌]  │                                     │
└───────────────────────────────────┴─────────────────────────────────────┘
                      │ 后台单进程统一服务引擎 (NavEngineService)
                      ├─ 始终监听 127.0.0.1:18765（本机 /map、调试、旧 Chrome 扩展）
                      └─ 仅手机开关开启时热绑定 <LAN_IP>:18765（强制双层令牌鉴权）
```

### 4.1 统一后台服务引擎（`NavEngineService`）与热操作
- 将原 `tracker/server.py` 的生命周期封装为可被桌面窗口与 CLI 共用的 `NavEngineService`：
  - **非阻塞初始化**：启动桌面窗口后在后台线程加载 `map.webp`、SIFT 索引并按需缓存 `data/mobile_cache/{data.js, leaflet.js, leaflet.css}`，窗口实时显示进度条/文字（加载期间按钮自动置灰防误点）。
  - **热切换局域网手机副屏**：
    - `enable_lan(ip)`：在现有 `AppRunner` 上创建并启动 `web.TCPSite(runner, ip, port)`，生成本次会话 6 位 `pair_code` 与确保存在持久化 16 位 `lan_token`。
    - `disable_lan()`：立即断开所有非回环局域网 WebSocket 客户端并调用 `await lan_site.stop()`；本机 `127.0.0.1` 监听器与所有本机连接完全不受影响。
    - `switch_lan_ip(new_ip)`：先停旧 `lan_site` 再绑新 IP（不踢断本机，踢断旧网卡局域网连接）。
    - `rotate_lan_credentials()`：重新生成 `lan_token`（写回 `config.json`）与新 `pair_code`，立即关闭所有非回环局域网 WebSocket。
  - **热修改小地图框选与显示器**：
    - 窗口点击「框选小地图」以子模态 `tk.Toplevel` 覆盖选定显示器，确认后保存 `config.json` 并热更新运行中抓屏 ROI + 触发 `recalibrate_scale`（无需重启软件）。
    - 窗口切换「游戏显示器」下拉菜单后保存 `config.json` 并安全重建 `ScreenCapturer`（先暂停单帧循环锁、释放旧采集器、按新显示器重建）。

### 4.2 局域网安全与双层配对机制（沿用已审查方案）
- **双层凭证**：
  - `AppConfig.lan_token: str | None = None`（16 位 URL-safe 随机令牌，持久化到 `config.json`，兼容已有旧配置）。
  - `pair_code`（6 位数字，每次开启手机副屏内存随机生成，不落盘），专供 iOS 添加主屏独立 Cookie 罐等手动输入场景。
  - `POST /api/pair` 接受 `{ "code": "<6位配对码或16位lan_token>" }`，验证通过下发 `Set-Cookie: sp_nav_token=<lan_token>; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000`。内置防爆破保护：单 IP 连续失败 5 次锁定 60 秒；累计全局失败 10 次自动刷新 `pair_code`。
- **鉴权边界（按回环/局域网身份控制权限，与屏幕宽度无关）**：
  - 回环请求（`127.0.0.1` / `::1`）：沿用 `Origin` 白名单（本机 `/map`、`/debug`、`/qr`、旧 Chrome 扩展免令牌直连），拥有全部权限。
  - 非回环局域网请求（手机与 iPad 平板同等适用）：
    - 仅 `/mobile/manifest.webmanifest`、图标、`/api/pair` 及未登录时的 `/map`/`/mobile` 配对表单页允许免鉴权访问；
    - `/map`（及别名 `/mobile`）携带合法 `?token=<lan_token>` 时种入 `HttpOnly` Cookie 并由前端 `history.replaceState` 立即擦除地址栏令牌；
    - `/ws`、`/api/state`、`/api/command`、`/api/progress`、`/api/frame.jpg`、`/assets/map.webp`、`/mobile/vendor/*` 一律校验 `sp_nav_token` Cookie / `Authorization: Bearer` / `?token=`，失败返回 `401/403`；
    - **局域网写权限收紧（工程定案）**：已认证局域网设备允许单点勾选、区域批量标注/撤销、导出进度 JSON、以及 `lock_bigmap` / `toggle_pause` 指令；**禁止**从局域网触发 `recalibrate_scale`（会写 `config.json`）、导入覆盖/合并进度、清空进度、`/qr`、`/api/lan/rotate` 与 `/api/assets/refresh`（均返回 `403`，且服务端下发 `capabilities` 标记让 `/map` 按身份隐藏受限按钮，防止 iPad 宽屏误现本机管理按钮）；
    - 手机/平板端「断开/重新配对」调用 `POST /api/logout`（仅清除当前设备 Cookie，绝不允许局域网修改电脑端配置）。

### 4.3 统一进度存储与多端实时同步（`tracker/progress_store.py`）
- 统一进度文件：`data/progress.json`（原子替换写入，线程安全锁保护），记录全量 `collected`（点位 ID 集合，**无损保留**导入的室内/下水道/临时/未来点位 ID，绝不因地表视图而丢弃）、`notes`（无损保留 Gucia `__notes`）与 `updated_at`。
- **地表计数与全量导出分离（工程定案）**：
  - 界面展示进度（如 `142 / 1,538` 与 `progress_sync.surface_count`）严格按地表有效标点集合计算，避免室内点位把地表计数顶破上限；
  - **导出**：取缓存 `data.js` 解析出的全量点位 ID 与 `data/progress.json` 已存 ID 的并集，生成 `{ "__idScheme": "region-blocks-v1", "<id>": true/false, "__notes"?: {...} }`（若首次离线尚未缓存 `data.js`，优雅回退仅导出已存 ID 集合仍符合协议），确保用户从 Gucia 导入（含地下/室内进度）再导回 Gucia **零数据丢失**。
  - **导入**（仅本机桌面软件与回环网页可用）：支持 `mode="merge"`（默认：并集保留现有已清，不因导入文件的 `false` 抹掉新清点位，同时合并非空备注）与 `mode="replace"`（覆盖恢复，与 Gucia 原版一致）；严格校验 `__idScheme === "region-blocks-v1"` 及布尔/字符串类型，非法文件拒绝并返回明确中文原因。
- **多端实时同步**：
  - 无论是桌面软件导入/清空、电脑浏览器 `/map` 点击标点/批量清点，还是手机 `/map` 操作，只要 `progress_store` 变更，服务端立即通过 WebSocket 广播 `{"type": "progress_sync", "collected": [...], "surface_count": N}` 并通知桌面软件刷新进度计数。

- **上游地图与标点热同步（`tracker/mobile_assets.py` + `tracker/map_assets.py`）**：
  - `gucia-library.pages.dev` 已实测对 `data.js`、`assets/map.webp`、`leaflet.js`、`leaflet.css` 均稳定返回强 `ETag`。
  - 缓存元数据记录在 `data/mobile_cache/meta.json`（每项保存 `etag`、`updated_at`、`size`、`marker_count`）。
  - **启动自动静默同步**：软件启动先用现有本地缓存立即秒开（若首次运行无缓存则先下载），同时后台异步对 `data.js`、`assets/map.webp`、`leaflet.js`、`leaflet.css` 发起带 `If-None-Match` 的条件请求：
    - `304 Not Modified` → 零流量跳过，状态显示「地图已是最新」；
    - `200 OK` → 下载到 `.tmp` 文件校验合法后原子替换，更新 `meta.json`：
      - 若 `data.js` 变更：刷新服务端已知点位 ID（全量与地表集合），并通过 WebSocket 广播 `{"type": "assets_updated", "files": ["data.js"], "version": "<etag>"}`，电脑/手机 `/map` 收到后自动重新拉取 `/mobile/vendor/data.js?v=<etag>` 并无损重绘标点（保留当前进度与视野）；
      - 若 `map.webp` 变更：**严格校验 `6144×4096` 尺寸不变式（工程定案）**，校验通过后原子替换 `data/map.webp`、后台重建 SIFT 索引并线程安全热切换 `BigMapMatcher`/`MinimapTracker` 底图引用，同时广播 `assets_updated` 刷新网页底图；若未来官方改了画布分辨率，安全拒绝替换并保留现有可用缓存，在桌面软件给出明确提示“上游底图尺寸已变更，已保留当前可用缓存”；
    - 网络超时/失败 → 静默保留现有本地缓存并在状态栏温和提示“离线使用本地缓存”，不中断导航。
  - **手动一键更新**：桌面软件内点击「🔄 更新地图数据」（或 `/api/assets/refresh` 回环接口）立即触发同一套 `ETag` 增量检查并在界面显示结果（如“已同步最新：更新标点共 1,546 个”或“已是最新版本”）。
  - **服务端响应防浏览器旧缓存**：`/mobile/vendor/data.js` 与 `/assets/map.webp` 返回 `Cache-Control: no-cache` + `ETag`（并支持前端带 `?v=<etag>` 强制破缓存），保证网站一更新，电脑和手机刷新后立刻看到最新标点。

### 4.4 统一响应式本地副屏地图（`/map`，兼容 `/mobile` 路由）
- 直接复用本地缓存的 `map.webp`、`data.js`、`leaflet.js`、`leaflet.css` 以及 `extension/nav_core.js`、`extension/batch_core.js`（由 `/mobile/vendor/*` 下发，一套核心算法同时驱动电脑内置地图、手机 PWA 与旧 Chrome 扩展）。
- **自适应双布局**：
  - **桌面宽屏（`>= 768px`）**：左侧可折叠暗金侧栏（区域/分类筛选、隐藏已清、区域一键批清与撤销、导入导出入口），右上浮层显示连接/追踪状态、坐标、跟随/回正/重锁/清迹，支持 `Alt+C` 回正快捷键。
  - **手机/平板窄屏（`< 768px`）**：精简顶部状态条（状态灯 + 隐藏已清开关）+ 全屏地图（可视面积 ≥ 80%）+ 底部 5 键拇指栏（`[跟随] [回正] [筛选] [批量] [更多]`）+ 半屏抽屉 + PWA 添加主屏清单。
- **高性能标点与交互**：
  - `L.map(..., { crs: L.CRS.Simple, preferCanvas: true })` 渲染 1,500+ 地表标点（过滤 `indoor` / `provisional`），按大类/小类区分配色与圆点半径，已清点位半透明或一键隐藏，老手机也能 60fps 流畅缩放。
  - 点击任意标点弹出详情卡片：名称、区域、类别、提取出的 4 位保险箱密码（若有）、内置说明、只读展示的自定义备注（`__notes`）、奖励预览，以及大按钮 **`标为已清` / `取消已清`**。
  - 底部/页脚显著保留原作者署名：`底图与标点数据来源：Gucia Library · 五号 Hyperlayer (MulanPSL-1.0)`。

### 4.5 入口脚本与朋友分享包（`v1.2.0`）
- 项目新增主入口 **`白银之城导航.bat`**（严格 CRLF + 纯 ASCII 跳转）：
  1. 检查 Python 是否存在（缺则提示安装指引并暂停）；
  2. 检查 `.venv` 及关键包（含 `segno`），缺失则自动创建并安装 `requirements.txt`；
  3. 用 `start "" ".venv\Scripts\pythonw.exe" -m tracker.desktop_app` 无黑框启动一体化桌面软件并退出黑框。
- 保留原 `启动导航.bat`（CLI 高级用法兼容），更新 `README.md` 与 `dist/白银之城副屏导航_v1.2.0.zip`：
  - 分享包根目录只放唯一主启动脚本 **`白银之城导航.bat`** + `使用说明.txt` + 核心源码 + 可选 `extension/` 文件夹，让朋友解压后彻底做到“**双击一个文件就全搞定**”。

---

## 5. 交由实现阶段决策的细节（Left to the Builder）

- 桌面窗口内 `tkinter` 控件的精确边距、字号与暗金配色细节。
- 从 `data.js` 提取全量 marker ID 列表用于服务端导出时的解析方式（轻量正则/JSON 段解析，无须在 Python 侧引入 JS 引擎）。
- 手机/桌面响应式地图 Canvas 标点在不同缩放层级下的半径与点击热区微调。
- `/map` 与 `/mobile` 路由共享同一套模板与静态资源的组织方式。

---

## 6. 实测验证项

- **自动化测试**：
  - `lan_utils`：多网卡私有 IPv4 筛选与优先级、SVG/PIL 二维码生成。
  - `progress_store`：原子读写、单点/批量更新、Gucia JSON（`region-blocks-v1`）merge/replace 导入、导出回灌校验、非法文件拒绝。
  - `server.py` / `NavEngineService`：双监听热启停（`127.0.0.1` + `<LAN_IP>`）、双层鉴权（回环放行、非回环拦截 `401/403`、`/api/pair` 防爆破限流、`/api/logout`、`/api/lan/rotate` 踢断局域网 WS 不影响回环）、`progress_sync` WebSocket 广播。
  - `mobile_assets`：自定义 `User-Agent` 下载校验与失败降级。
  - 前端共享逻辑（`node --test`）：`nav_core.js`、`batch_core.js`、标点过滤（排除 `indoor`/`provisional`）与 Gucia JSON 互转。
  - `.bat` 回归测试：`白银之城导航.bat` 严格 CRLF 与无括号内中文跳转。
- **实机/界面联调**：
  - 实际拉起 `tracker/desktop_app.py` 或后端服务并截图/浏览器实测：验证桌面宽屏 `/map` 与手机窄屏 `/map`（模拟手机视口）地图渲染、1,500+ 标点显示、点击勾选实时跨端同步、批量清点与撤销、以及桌面软件导入导出与二维码渲染。
  - 打包并检查 `dist/白银之城副屏导航_v1.2.0.zip` 内容清单（零个人数据/零 Gucia 缓存资源/单一入口清晰）。
