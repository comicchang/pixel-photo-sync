# 云端旧照自动跳过、旧静态替换动态与早期重复清理指南

> 本流程采用**零常驻 Google 登录态**的半手动安全设计：由你在已登录 `https://photos.google.com` 的浏览器（或交由 Agent 经 Chrome DevTools）运行只读导出与回收站脚本，由群晖 `192.0.2.10` 上的 `pixel-photo-sync` 引擎做严格 Fail-Closed 精确匹配与计划生成。
>
> **严守红线**：脚本**不包含永久清空回收站接口**，所有清理动作均先进入**待审复核相册**供你目视确认，再移入 **60 天回收站**（随时可一键全量 `restore` 还原）。

---

## 前置条件

1. 在 `192.0.2.10:/volume1/docker/pixel-photo-sync/profiles.json` 中已为目标账号填好准确的 `google_email`（例如 `"alice@example.com"`），未配置时程序会 Fail-Closed 直接拒绝执行。
2. 清单新鲜度强制 **`≤ 7 天`**，超期请重新导出，绝不用陈旧清单做跳过或清理决策。

---

## 推荐方式：安装 Greasemonkey / Tampermonkey / Violentmonkey Userscript

直接安装单文件用户脚本 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js)（支持 Chrome Tampermonkey / Violentmonkey、Firefox Greasemonkey、Safari Userscripts）：
- 打开任意账号的 `https://photos.google.com/`（含 `/u/1/`、`/u/2/` 等多账号路径），右下角自动出现 **`📷 Pixel Sync`** 悬浮按钮；
- **一键导出清单**：自动读取当前登录邮箱与 `/u/N/` 前缀，实时进度条展示并自动下载 `cloud_inventory_<账号>_YYYY-MM-DD.json`；
- **免粘贴分批清理**：直接通过文件选择器载入 `cleanup_plan_<账号>_*.json`，自动完成邮箱匹配、有效期与键一致性强校验，再依次点击 **「① 生成待删复核相册」→「② 移入 60 天回收站」**（60 天内可随时点 **「③ 从回收站一键还原」**，全程无永久删除接口）。

*(下文仍保留纯 DevTools Console 手动粘贴方式作为兜底。)*

---

## 阶段一：导出云端只读全库清单（100% 只读）

> 两个账号（`alice`、`bob`）各自独立操作一次。

1. 在 Chrome 中打开目标账号的 Google Photos 主图库首页：`https://photos.google.com/`（或 `/u/1/`）。
2. 按 `F12` 打开 DevTools → 切换到 **Console** 标签页。
3. 复制粘贴 [`tools/export_cloud_inventory.js`](../tools/export_cloud_inventory.js) 全文并回车运行。
4. 脚本会自动读取当前登录的 Google 邮箱并弹窗让你**手动输入本地账号名**（`alice` 或 `bob`，无默认值防串号）。
5. 静待遍历完成（100% 只读，调用 `lcxiM` + `EWgK9e`，补齐率 `<95%` 或任何 RPC 报错会立即中止防截断），完成后浏览器会自动下载：
   - `cloud_inventory_alice_YYYY-MM-DD.json`
6. 拷贝到群晖 `192.0.2.10`：
   ```bash
   scp ~/Downloads/cloud_inventory_alice_*.json alice@192.0.2.10:/volume1/docker/pixel-photo-sync/data/cloud_inventory_alice.json
   ```

---

## 阶段二：全量推送前自动跳过云端已有完好照片（`import-cloud`）

1. **先预览（Dry-run，不修改数据库）**：
   ```bash
   ssh alice@192.0.2.10 \
     'docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice.json'
   ```
   判定规则（全部 Fail-Closed）：
   - **自动跳过（标记 `skipped_cloud`）**：
     - 本地 Live Photo / 小米 MotionPhoto：云端已存在同规范编号 + 同拍摄时间（`±10s`，必要时自动核对本地 EXIF `DateTimeOriginal`）+ `isLivePhoto == true` + `isOriginalQuality == true` + `size >= 本地原图体积` + `takesUpSpace == false`。
     - 普通照片/视频：云端已存在同规范编号 + `±60s` + **精确同字节数** + `isOriginalQuality == true` + `takesUpSpace == false`。
   - **自动放行重传（绝不跳过）**：
     - 云端仅有旧静态版（`isLivePhoto == false`）的 Live Photo → `keep_to_replace_static`，放行经 Pixel 1 重传无损动态版；
     - 云端虽已是动态/原画质但正在占存储空间（`takesUpSpace == true`）→ 默认 `keep_to_reclaim_quota`，借 Pixel 1 重新备份为零配额（如不想洗白配额，可加 `--skip-quota-consuming`）；
     - 此前标过 `skipped_cloud` 但新清单里已消失或质量不达标的条目 → **自动自愈重排回 `pending`**。
2. **确认统计无误后正式应用**：
   ```bash
   ssh alice@192.0.2.10 \
     'docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice.json --apply'
   ```
   > 随时可用 `docker exec pixel-photo-sync pixel-sync unskip-cloud --account alice` 一键撤销跳过标记。

---

## 阶段三：推送完成后清理旧静态图与早期重复（`plan-cleanup`）

> 建议等一批或全量新 Live Photo 经 Pixel 1 备份完成后，**重新导出最新云端清单**，再执行本阶段。

### 3.1 生成清理计划与可读审查报告（只读）

```bash
ssh alice@192.0.2.10 \
  'docker exec pixel-photo-sync pixel-sync plan-cleanup --account alice --file /data/cloud_inventory_alice.json'
```

程序会在 `/volume1/docker/pixel-photo-sync/data/cleanup/` 生成两份文件：
- `cleanup_report_alice_YYYYMMDD_HHMMSS.md`：分类计数、预计回收配额 GB、抽查对照表（含保留项 vs 待删项详情与相册复核提醒）；
- `cleanup_plan_alice_YYYYMMDD_HHMMSS.json`：含 `google_email`、`generated_epoch`、`trash_media_keys`、`trash_dedup_keys`（严格 1:1 对齐）。

四类自动清理规则与安全护栏：
1. **`replace_static_with_live`**：同规范编号 + 两两拍摄时间 `±2.5s` + 严格分辨率一致 + 已有零配额原画质 Live Photo → 保留最优 Live Photo，将**早于 Live 上传的旧静态图**列入待删（晚于 Live 上传的静态编辑导出自动进 `manual_review_only`）。
2. **`orphan_live_mov`**：同组已有 Live Photo 且存在 `≤4.5s`、明确 `<30MB` 的同名孤立 `.MOV` 碎片 → 列入待删。
3. **`reclaim_quota_dup`**：同图既有零配额原画质版又有早于其上传的占配额旧版 → 保留零配额版，占配额旧版列入待删（绝不用压缩版替换原画质付费版）。
4. **`early_exact_dup`**：早期多份**精确同字节大小**且严格同分辨率的重复副本 → 保留最优 1 份，多余副本列入待删。

**硬安全守卫（自动转入 `manual_review_only`，绝不自动清理）**：
- 连拍严格隔离：`IMG_3010` ≠ `IMG_3011`，`IMG_3010_BURST001` ≠ `IMG_3010_BURST002`，安卓 `IMG_YYYYMMDD_HHMMSS_1` ≠ `_2`；
- 任何**收藏（`isFavorite`）**、缺失/共享 `dedupKey`、与全库任意非回收站项或伙伴共享项（`isOwned=false`）撞 `dedupKey`、未知质量/配额状态的项，一律保护不自动清理。

---

### 3.2 首次必做：单张 Canary 实测

**首次执行 `MODE="trash"` 前**，务必先拿 1 张无关紧要的测试照片验证 `XwAOJf` 行为：
1. 构造只含 1 项的测试 plan（或从 plan 中临时截取 1 项）；
2. 依次运行 `MODE="album"` → `MODE="trash"` → 在 Google Photos「回收站」确认该照片进入 60 天回收站而非永久删除 → 运行 `MODE="restore"` 确认一键还原成功。

---

### 3.3 两阶段正式执行（先相册目视复核，再进 60 天回收站）

1. 在 `https://photos.google.com` 的 Chrome DevTools Console 中载入计划 JSON：
   ```javascript
   window.PIXEL_CLEANUP_PLAN = /* 粘贴 cleanup_plan_alice_*.json 全文 */;
   ```
2. **阶段 A（零删除风险 — 加入待审复核相册）**：
   ```javascript
   window.PIXEL_CLEANUP_MODE = "album";
   ```
   粘贴运行 [`tools/apply_cloud_cleanup.js`](../tools/apply_cloud_cleanup.js)。脚本会自动校验登录邮箱与计划有效期（`≤7 天`），创建 `PixelSync-待删复核-alice-YYYY-MM-DD` 相册并将所有待删项加入。
   > **提示**：Google Photos 导出接口不含自定义相册归属信息，请在此相册里快速浏览抽查，确认没有误伤重要手工相册/特殊编辑图。
3. **阶段 B（移入 60 天回收站）**：
   复核无误后，在同一 Console 执行：
   ```javascript
   window.PIXEL_CLEANUP_MODE = "trash";
   ```
   再次粘贴运行 [`tools/apply_cloud_cleanup.js`](../tools/apply_cloud_cleanup.js)，确认弹窗后每批 100 项限速调用 `XwAOJf` 移入 60 天回收站。完成后刷新页面并重新导出清单核对回收站数量。
4. **一键反悔还原（60 天内随时可用）**：
   ```javascript
   window.PIXEL_CLEANUP_MODE = "restore";
   ```
   使用同一份 `PIXEL_CLEANUP_PLAN` 再次运行 `tools/apply_cloud_cleanup.js` 即可全量还原。
