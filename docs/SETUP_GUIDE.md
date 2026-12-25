# Pixel 1 首次接入与验收手册（群晖单容器纯 USB-ADB 版）

> 群晖 `192.0.2.10:/volume1/docker/pixel-photo-sync` 仅运行 1 个 `pixel-photo-sync` 容器，**无需安装 Syncthing 或任何手机端第三方同步 App**；首次部署默认开启 **`TEST_LIMIT=5`** 试跑护栏（每账号精选 3 Live Photo + 1 照片 + 1 视频），验收确认无误后改为 `TEST_LIMIT=0` 即自动切换为 **5 GB 动态蓄水池 + 从新向老 + 12 小时单账号粘滞轮次**全量同步。

---

## 第一步：填写凭据与双账号映射（群晖 `192.0.2.10`）

1. **填写锁屏 PIN 与共享油猴 API Token**（`chmod 600`，绝不入 Git，绝不进日志/TG）：
   ```bash
   ssh alice@192.0.2.10
   vi /volume1/docker/pixel-photo-sync/.secrets.env
   ```
   ```dotenv
   PIN_ALICE=你的主用户锁屏PIN
   PIN_BOB=你的副用户锁屏PIN
   # 可选：给油猴脚本直连局域网 API (:8765) 使用的共享 Token（多 Google 账号通用同一个）
   # 留空且 API_LAN_ONLY=true 时允许纯内网免 Token 访问
   API_TOKEN=你的随机高强度Token
   ```
2. **填写两个账号的 `google_email` 与 Profile 名称**：
   ```bash
   vi /volume1/docker/pixel-photo-sync/profiles.json
   ```
   为 `alice`（User 0）与 `bob`（User 10）各自填好准确的 `"google_email"` 与 `"profile_label"`。
3. **核对 `.env` 关键参数**（默认推荐值已写入 `.env.example`）：
   - `BATCH_MAX_BYTES=5368709120`（5 GB 动态池子目标）
   - `BATCH_MAX_FILES=3000`
   - `POOL_REFILL_MIN_BYTES=1073741824`（腾出 ≥ 1 GB 即原地补齐到 5 GB）
   - `ACCOUNT_TURN_HOURS=12`（单账号连续跑 12 小时或清空后切换，设 `0` 则单账号 100% 跑完再切）
   - `API_ENABLED=true`、`API_PORT=8765`、`API_LAN_ONLY=true`

---

## 第二步：Pixel 1 手机端基础准备（原厂锁 BL / 未 Root · 零第三方 App）

1. 保持原厂未 Root、锁 Bootloader，关闭省电模式，连稳定 5GHz Wi-Fi，放置通风处。
2. **强烈建议在两个 Profile 的 Play 商店关闭 Google Photos 自动更新**，防止 UI 改版影响自动化释放空间。
3. **确认备份设置**：分别打开主/副用户的 Google Photos → 备份设置，确认：
   - 备份已开启且显示「**此 Pixel XL 可以免费备份不限量的照片和视频**」；
   - 默认备份覆盖相机/`DCIM` 目录（`DCIM/PixelSync_*` 在 Google Photos 8.4.0 中自动归入 `合集 → 在此设备上 → 相机`）。
4. 主 Profile（User 0）开启 **开发者选项 → USB 调试**。
5. **发热与息屏说明**：流水线在运行期自动关闭自动锁屏并将 OLED 面板经 `SurfaceControl.setDisplayPowerMode(0)` 物理关闭（类似 `scrcpy -S`，零屏幕发热、不锁屏、后台 UI 自动化照常工作），机身实测稳定在 **19–29°C**。

---

## 第三步：将 Pixel 1 USB 口透传给群晖虚拟机并授权 ADB

1. 按 [`deploy/PVE-VMID-USB-PASSTHROUGH.md`](../deploy/PVE-VMID-USB-PASSTHROUGH.md) 按物理 USB 口透传给群晖 VM。
2. 解锁 Pixel 1 主用户，在「允许 USB 调试吗？」弹窗中勾选 **「一律允许使用这台计算机进行调试」** 并确认（密钥持久化在 `./data/adb-home/.android/adbkey`）。
3. 验证设备与双用户权限：
   ```bash
   docker exec pixel-photo-sync pixel-sync inspect-profiles
   ```
   确认主用户 `adb_storage_readable: true` 且副用户 `adb_mediastore_accessible: true`。

---

## 第四步：小批量验收（`TEST_LIMIT=5`）

等待或观察 `docker logs -f pixel-photo-sync` 推送首批 5 样本至双账号后，在 `photos.google.com` 确认：
- [ ] Live Photo 显示动态角标、播放流畅带原声，拍摄日期/时区/GPS/设备型号与原片一致；
- [ ] 详情显示 **原画质** 且 **此内容不会占用您的账号存储空间**；
- [ ] 原生「释放此设备的空间」（或 `备份已完成` 门禁下的原生 `相机 → 从设备中删除` 回退）成功清空本地副本，群晖原片完好；
- [ ] `pixel-sync status` 显示 `backed_up` 正常累加。

---

## 第五步：安装油猴脚本跳过云端旧照，并放开 5 GB 全量同步

1. 按 **[云端跳过与分批清理指南](CLOUD_CLEANUP_GUIDE.md)** 在 Chrome 安装 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js)，分别为两个 Google 账号一键提取并应用 `skipped_cloud` 跳过标记（可直接省掉几十上百 GB 重复上传）。
2. 将 `.env` 中 `TEST_LIMIT=5` 改为 `TEST_LIMIT=0` 并重启生效：
   ```bash
   sed -i 's/^TEST_LIMIT=.*/TEST_LIMIT=0/' /volume1/docker/pixel-photo-sync/.env
   cd /volume1/docker/pixel-photo-sync && docker compose up -d
   docker exec pixel-photo-sync pixel-sync status
   ```
