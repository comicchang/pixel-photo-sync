# 云端旧照自动跳过与分批清理指南（油猴一键直连版）

> 本流程采用**零常驻 Google 登录态**的浏览器直连架构：在已登录 `https://photos.google.com` 的浏览器安装一体化油猴脚本 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js)，通过 `GM.xmlHttpRequest` 直连群晖 `pixel-photo-sync` 容器内置局域网 API（`http://192.0.2.10:8765`），**全程免拷 JSON 文件**即可一站式完成「**提取全库 → 自动跳过已备份 → 生成分批清理计划 → 待删复核相册 → 60 天回收站 / 一键还原**」。
>
> **严守红线**：脚本**不包含永久清空回收站接口**，所有清理动作均先进入**待审复核相册**供你目视确认，再移入 **60 天回收站**（随时可一键全量还原）；支持**随时分批清理**，无需等全量同步全部跑完。

---

## 一、安装与首次配置（仅需一次，全部 Google 账号共用）

1. 在浏览器安装 **Tampermonkey** / **Violentmonkey** / **Greasemonkey 4+** 扩展。
2. 新建脚本，粘贴 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js) 全文并保存（或直接拖入扩展管理页）。
3. 确认群晖 `192.0.2.10:/volume1/docker/pixel-photo-sync/` 已启用局域网 API：
   - `.env` 中 `API_ENABLED=true`、`API_PORT=8765`、`API_LAN_ONLY=true`；
   - `.secrets.env` 中配置共享 `API_TOKEN=<随机串>`（所有 Google 账号共用同一个 Token；如果留空且 `API_LAN_ONLY=true` 则启用纯内网免 Token 模式）；
   - `profiles.json` 中已为每个账号填好准确的 `google_email`（如 `alice` ↔ `alice@example.com`、`bob` ↔ `bob@example.com`）。
4. 打开任意账号的 `https://photos.google.com/`（或 `/u/1/`、`/u/2/`），点击右下角悬浮按钮 **`📷 Pixel Sync`** → 点右上角 **`⚙️`**，填入：
   - 群晖 API 地址：`http://192.0.2.10:8765`
   - 共享 API Token（免 Token 模式留空即可）
   - 点击 **「保存设置（所有 Google 账号共用）」**。

---

## 二、多账号自动防串号机制

- 每次打开面板或点击刷新 `↻`，脚本会自动读取**当前标签页**的 Google 登录邮箱（`WIZ_global_data.oPEP7c`）与 URL 路径前缀（`/` 或 `/u/2/`），并向群晖 `GET /api/v1/status` 拉取 `profiles.json` 映射表自动锁定对应本地账号：
  - `https://photos.google.com/`（`alice@example.com`）→ 自动锁定 **`alice`**；
  - `https://photos.google.com/u/2/`（`bob@example.com`）→ 自动锁定 **`bob`**；
  - 若切换到未在 `profiles.json` 配置的第 3 个 Google 账号，面板自动标红拦截并禁用同步/清理按钮。
- 所有写入请求（`/api/v1/inventory`、`/api/v1/import-apply`、`/api/v1/plan-cleanup`）在浏览器端和群晖端做**双重 `account ↔ google_email` 强校验**，杜绝跨账号误操作。

---

## 三、日常操作四步闭环（随时可按需分批跑）

> 两个账号各自在自己的 Google Photos 主图库标签页操作即可；**不必等 100% 同步完**，同步完几批后随时都能跑一轮分批清理。

### 步骤 ①：提取云端清单并直传群晖预检（100% 只读）
1. 确保停留在当前账号主图库首页（面板显示 `首页 ✅`，非首页可点黄色按钮一键跳回）。
2. 点击 **「提取并直传群晖预检（免拷文件）」**：
   - 浏览器同源只读遍历全库（`lcxiM` + `EWgK9e`，自动携带 `/u/N/` 前缀，补齐率 `<95%` 立即中止防截断）；
   - 完成后直接经内网 API 传到群晖 `/data/cloud_inventory_<账号>_latest.json`，当场返回跳过预检明细：
     - **自动跳过（`skipped_cloud`）**：云端已存在零配额原画质 Live Photo（同编号 ±10s + `size ≥ 原图`）或精确同字节零配额原片；
     - **自动保留重传**：云端仅有旧静态版的 Live Photo（`keep_to_replace_static`）与占存储空间的旧照（`keep_to_reclaim_quota`，若不想洗白配额可勾选面板上的复选框）。
3. 核对面板预检数字无误后，点击 **「应用跳过标记到群晖 SQLite」** 即刻生效（纯本地可逆标记，随时可在群晖执行 `pixel-sync unskip-cloud --account <账号>` 撤销）。

### 步骤 ②：从群晖生成并拉取本批清理计划（免拷文件）
1. 点击 **「从群晖生成并拉取清理计划」**：
   - 群晖基于刚上传的最新清单（强制 `≤ 7 天` 新鲜度）生成四类安全清理计划，直接返回到油猴面板：
     1. **`replace_static_with_live`**：同编号 + ±2.5s + 严格同分辨率且已有零配额原画质 Live Photo → 仅清理**早于 Live 上传的旧静态副本**；
     2. **`orphan_live_mov`**：同组已有 Live Photo 且存在 `≤ 4.5s`、`< 30 MB` 的同名孤立 `.MOV` 碎片；
     3. **`reclaim_quota_dup`**：同图既有零配额原画质版又有早于其上传的占配额旧版；
     4. **`early_exact_dup`**：早期多份精确同字节同分辨率的重复副本，保留最优 1 份。
   - **硬安全守卫**（自动落入 `manual_review_only`，绝不自动清理）：连拍严格隔离（`IMG_3010 ≠ IMG_3011`、`BURST001 ≠ BURST002`）、收藏项（`isFavorite`）、共享/缺失 `dedupKey`、或与伙伴共享照片撞 `dedupKey` 的条目。
2. 面板会直接展示分类统计与前 8 条「保留项 ← 待删项」抽查列表（完整 Markdown 报告保存在群晖 `/volume1/docker/pixel-photo-sync/data/cleanup/`）。

### 步骤 ③：两阶段执行分批清理（先复核相册，再进 60 天回收站）
1. **阶段 A（0 删除风险）**：点击 **「① 生成待删复核相册（0 删除风险）」**
   - 自动创建 `PixelSync-待删复核-<账号>-YYYY-MM-DD` 相册并把本批待删项加入。
   - 建议先点进该相册快速浏览抽查（因 Google Photos 导出接口不含自定义相册归属信息，确认未误伤手工相册即可）。
2. **阶段 B（移入 60 天回收站）**：复核无误后回到主图库页，点击 **「② 移入 60 天回收站（可还原）」**
   - 二次弹窗核对当前邮箱与条数后，每批 100 项限速调用 `XwAOJf` 移入 60 天回收站。
   - **首次建议**：第一批执行前可先核对少量样本进入回收站并确认能正常还原。
3. **随时反悔还原**：60 天内点 **「③ 从回收站一键还原」** 即可全量恢复。

---

## 四、离线/命令行兜底方式

如在非内网环境或未启用 LAN API，仍保留传统离线兜底：
- 油猴面板中点击 **「仅下载本地 .json 备份」** 导出清单，或使用独立 Console 脚本 [`tools/export_cloud_inventory.js`](../tools/export_cloud_inventory.js) / [`tools/apply_cloud_cleanup.js`](../tools/apply_cloud_cleanup.js)；
- 群晖 CLI 手动导入与生成计划：
  ```bash
  docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice_latest.json [--apply]
  docker exec pixel-photo-sync pixel-sync plan-cleanup --account alice --file /data/cloud_inventory_alice_latest.json
  ```
- 油猴面板底部的 **「离线兜底：手动选择本地 cleanup_plan_*.json」** 也支持直接载入本地计划文件执行清理。
