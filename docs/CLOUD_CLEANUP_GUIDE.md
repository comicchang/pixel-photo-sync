# 云端旧照跳过与分批清理指南

本方案使用浏览器油猴脚本 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js) 与群晖容器内置局域网 API（例如 `http://192.0.2.10:8765`）直接通讯，**无需拷贝 JSON 文件，也无需在服务器保存任何 Google 账号 Cookie**。

所有清理操作均采用两阶段设计：**先创建待删复核相册目视确认，再移入 60 天回收站**（60 天内支持随时一键还原，脚本不包含永久清空回收站接口）。同步期间可随时按需分批执行，不必等全量同步全部跑完。

---

## 1. 安装与一次性配置

1. 在浏览器安装 **Tampermonkey**、**Violentmonkey** 或 **Greasemonkey 4+**。
2. 在浏览器直接打开直链 **`https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js`**，油猴扩展会自动弹出安装/更新页，点击「安装」即可（内置 `@updateURL` / `@downloadURL` 直连 `raw.githubusercontent.com`，后续直接在插件里一键检查更新）。
3. 打开任意一个 Google Photos 主图库页面（`https://photos.google.com/` 或 `/u/1/`、`/u/2/`），点击右下角 **`📷 Pixel Sync`** → 右上角 **`⚙️`**，填写：
   - **群晖 API 地址**：填写你的 NAS 内网地址（例如 `http://192.0.2.10:8765`）
   - **共享 API Token**：填写群晖 `.secrets.env` 中的 `API_TOKEN`（如服务端留空免 Token，此处也留空）
4. 点击 **「保存设置（所有 Google 账号共用）」**。插件首次访问该内网地址弹出 `@connect` 确认时，选择「始终允许」。

---

## 2. 多账号自动识别与防串号

- 面板打开或点击 `↻` 时，脚本自动读取当前标签页登录的 Google 邮箱（`WIZ_global_data.oPEP7c`）与路径前缀（`/` 或 `/u/2/`），与群晖 `profiles.json` 中的 `google_email` 自动配对并锁定当前本地账号（例如 `alice@example.com` → `alice`，`bob@example.com` → `bob`）。
- 切换到未在 `profiles.json` 配置的第三方 Google 账号时，面板自动标红提示并禁用所有同步与清理按钮。
- 所有发往群晖的写入和计划生成请求都会在客户端与服务端双重校验 `account ↔ google_email` 一致性。

---

## 3. 日常极简两步操作

两个账号分别在各自的 Google Photos 主图库标签页操作，面板里只有两个主按钮，顺着点即可：

### ① 点击「一键扫描同步（更新跳过 + 查待清理）」
一次点击自动完成全部三件事：
1. **实时扫描当前账号最新云端图库**（`lcxiM` + `EWgK9e`，补齐率不足 95% 自动中止防截断）；
2. **直传群晖并自动应用跳过标记**（云端已有零配额原画质 Live Photo 或精确同字节原片自动跳过，旧静态 Live Photo 与占配额旧照自动保留重传；跳过标记随时可用 `pixel-sync unskip-cloud` 撤销）；
3. **基于这份最新清单实时算出当前待清理项**，并在面板中展示抽查样本（保留项 ← 待删旧项）。

### ② 若提示有待清理项，顺着点下方引导按钮
1. **点绿色主按钮「② 生成复核相册（不删照片）」**：自动建 `PixelSync-待删复核-<账号>-YYYY-MM-DD` 相册供你抽查（如已确认无需相册，也可点下方小字直接移入回收站）；
2. **主按钮自动变为红色「③ 确认移入 60 天回收站」**：二次确认后分批移入 60 天回收站（完成后自动清空当前计划并给出「打开回收站查看」与「↩️ 撤销还原」入口，60 天内随时可一键还原）；
3. **删完后想看最新剩余数量**：直接再点一次蓝色 **「① 一键扫描同步」** 刷新实时云端库即可（注意：直接读群晖上次缓存计划不会反映刚删完的状态）。

四类自动清理规则与安全保护：

| 类别 | 清理条件 |
|---|---|
| `replace_static_with_live` | 同编号、拍摄时间 ±2.5s、分辨率完全一致且已有零配额原画质 Live Photo，仅清理早于 Live 上传的旧静态副本 |
| `orphan_live_mov` | 同组已有 Live Photo 且存在 ≤ 4.5s、小于 30 MB 的同名孤立 `.MOV` 碎片 |
| `reclaim_quota_dup` | 同图既有零配额原画质版又有早于其上传的占配额旧版 |
| `early_exact_dup` | 早期多份精确同字节且同分辨率的重复副本，保留最优 1 份 |

以下边界项自动归入 `manual_review_only`，不会加入回收站：连拍不同帧（`IMG_3010` ≠ `IMG_3011`、`BURST001` ≠ `BURST002`）、已收藏照片、缺失或共享 `dedupKey`、以及与伙伴共享副本撞 `dedupKey` 的条目。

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
