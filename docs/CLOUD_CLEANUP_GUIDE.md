# 云端旧照跳过与分批清理指南

本方案使用浏览器油猴脚本 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js) 与群晖容器内置局域网 API（`http://192.0.2.10:8765`）直接通讯，**无需拷贝 JSON 文件，也无需在服务器保存任何 Google 账号 Cookie**。

所有清理操作均采用两阶段设计：**先创建待删复核相册目视确认，再移入 60 天回收站**（60 天内支持随时一键还原，脚本不包含永久清空回收站接口）。同步期间可随时按需分批执行，不必等全量同步全部跑完。

---

## 1. 安装与一次性配置

1. 在浏览器安装 **Tampermonkey**、**Violentmonkey** 或 **Greasemonkey 4+**。
2. 新建脚本，粘贴 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js) 全文保存（macOS 可用 `pbcopy < tools/pixel-photo-sync.user.js` 复制）。
3. 打开任意一个 Google Photos 主图库页面（`https://photos.google.com/` 或 `/u/1/`、`/u/2/`），点击右下角 **`📷 Pixel Sync`** → 右上角 **`⚙️`**，填写：
   - **群晖 API 地址**：`http://192.0.2.10:8765`
   - **共享 API Token**：填写群晖 `.secrets.env` 中的 `API_TOKEN`（如服务端留空免 Token，此处也留空）
4. 点击 **「保存设置（所有 Google 账号共用）」**。插件首次访问 `192.0.2.10` 弹出 `@connect` 确认时，选择「始终允许」。

---

## 2. 多账号自动识别与防串号

- 面板打开或点击 `↻` 时，脚本自动读取当前标签页登录的 Google 邮箱（`WIZ_global_data.oPEP7c`）与路径前缀（`/` 或 `/u/2/`），与群晖 `profiles.json` 中的 `google_email` 自动配对并锁定当前本地账号（例如 `alice@example.com` → `alice`，`bob@example.com` → `bob`）。
- 切换到未在 `profiles.json` 配置的第三方 Google 账号时，面板自动标红提示并禁用所有同步与清理按钮。
- 所有发往群晖的写入和计划生成请求都会在客户端与服务端双重校验 `account ↔ google_email` 一致性。

---

## 3. 日常操作三步闭环

两个账号分别在各自的 Google Photos 主图库标签页操作：

### ① 提取清单并跳过云端已有原片
1. 确认面板顶部显示 `首页 ✅`（如在相册或设置页，点黄色按钮跳回主图库首页）。
2. 点击 **「提取并直传群晖预检（免拷文件）」**：
   - 浏览器同源只读遍历全库（`lcxiM` + `EWgK9e`，补齐率不足 95% 自动中止防截断），完成后直接上传至群晖 `/data/cloud_inventory_<账号>_latest.json` 并返回预检统计：
     - **自动跳过（`skipped_cloud`）**：云端已有零配额原画质 Live Photo，或精确同字节的零配额原片；
     - **保留重传**：云端仅有旧静态版的 Live Photo（`keep_to_replace_static`），以及正在占用云端存储配额的旧照（`keep_to_reclaim_quota`，如不想洗白配额可勾选面板复选框）。
3. 核对统计无误后，点击 **「应用跳过标记到群晖 SQLite」** 即刻生效。该标记完全可逆，随时可在群晖用 `pixel-sync unskip-cloud --account <账号>` 撤销。

### ② 从群晖拉取本批清理计划
点击 **「从群晖生成并拉取清理计划」**，群晖基于最近上传的清单（要求 ≤ 7 天内导出）生成四类安全清理计划并回传面板展示抽查样本：

| 类别 | 清理条件 |
|---|---|
| `replace_static_with_live` | 同编号、拍摄时间 ±2.5s、分辨率完全一致且已有零配额原画质 Live Photo，仅清理早于 Live 上传的旧静态副本 |
| `orphan_live_mov` | 同组已有 Live Photo 且存在 ≤ 4.5s、小于 30 MB 的同名孤立 `.MOV` 碎片 |
| `reclaim_quota_dup` | 同图既有零配额原画质版又有早于其上传的占配额旧版 |
| `early_exact_dup` | 早期多份精确同字节且同分辨率的重复副本，保留最优 1 份 |

以下边界项自动归入 `manual_review_only`，不会加入回收站：连拍不同帧（`IMG_3010` ≠ `IMG_3011`、`BURST001` ≠ `BURST002`）、已收藏照片、缺失或共享 `dedupKey`、以及与伙伴共享副本撞 `dedupKey` 的条目。

### ③ 分批执行清理（相册复核 → 60 天回收站）
1. **点击「① 生成待删复核相册（0 删除风险）」**：自动创建 `PixelSync-待删复核-<账号>-YYYY-MM-DD` 相册并将待删项加入。因 Google Photos 导出接口不含自定义相册归属，建议点进该相册快速浏览抽查。
2. **点击「② 移入 60 天回收站（可还原）」**：二次确认当前账号与条数后，每批 100 项限速调用 `XwAOJf` 移入 60 天回收站。
3. **随时撤销**：60 天内点击 **「③ 从回收站一键还原」** 即可全量恢复。

---

## 4. 离线与命令行兜底

在不方便直连内网 API 时，仍可通过离线文件流程操作：
- 油猴面板点击 **「仅下载本地 .json 备份」**，或使用 [`tools/console/export_cloud_inventory.js`](../tools/console/export_cloud_inventory.js) / [`tools/console/apply_cloud_cleanup.js`](../tools/console/apply_cloud_cleanup.js)；
- 群晖命令行手动导入与生成计划：
  ```bash
  docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice_latest.json [--apply]
  docker exec pixel-photo-sync pixel-sync plan-cleanup --account alice --file /data/cloud_inventory_alice_latest.json
  ```
- 油猴面板底部的「离线兜底」折叠栏支持直接选择本地 `cleanup_plan_*.json` 执行清理。
