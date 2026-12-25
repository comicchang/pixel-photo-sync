# 首次接入与验收手册

本指南说明如何在群晖上完成首次部署、USB 授权、双账号小批量试跑（`TEST_LIMIT=5`）以及切入 5 GB 全量动态同步。

---

## 1. 准备配置文件（群晖宿主机）

在 `/volume1/docker/pixel-photo-sync` 目录中从模板复制出三份运行态配置文件（均已加入 `.gitignore`，不会误入 Git）：

```bash
cp -n .env.example .env
cp -n .secrets.env.example .secrets.env && chmod 600 .secrets.env
cp -n profiles.example.json profiles.json
```

1. **编辑 `.secrets.env`**（填入双用户锁屏 PIN 与油猴共用 API Token）：
   ```dotenv
   PIN_ALICE=你的主用户锁屏PIN
   PIN_BOB=你的副用户锁屏PIN
   # 油猴脚本直连群晖 :8765 接口的共享 Token（多 Google 账号通用同一个；留空则仅限内网免 Token）
   API_TOKEN=你的随机高强度Token
   ```
2. **编辑 `profiles.json`**：为 `alice`（User 0）和 `bob`（User 10）填写准确的 `google_email` 与快捷设置中显示的 `profile_label`（如 `"Owner"`、`"Secondary"`）。
3. **核对 `.env`**：首次保持 `TEST_LIMIT=5`（每账号只精选 3 组 Live Photo + 1 张照片 + 1 个视频），其余默认参数如下：
   - `BATCH_MAX_BYTES=5368709120`（5 GB 蓄水池目标）
   - `BATCH_MAX_FILES=3000`
   - `POOL_REFILL_MIN_BYTES=1073741824`（腾出 ≥ 1 GB 即原地补齐）
   - `ACCOUNT_TURN_HOURS=12`（单账号连续跑 12 小时或清空后切换；设 `0` 则单账号全部跑完再切）
   - `API_ENABLED=true`、`API_PORT=8765`、`API_LAN_ONLY=true`

---

## 2. Pixel 1 手机端准备

1. 保持原厂未 Root、锁 Bootloader 状态，关闭省电模式，连接稳定 5GHz Wi-Fi 并置于通风处。
2. 在两个 Profile 的 Google Play 商店中**关闭 Google Photos 自动更新**，避免新版 UI 变动影响自动化控件识别。
3. 分别进入两个 Profile 的 Google Photos → 备份设置，确认：
   - 备份开关已开启，页面提示「此 Pixel XL 可以免费备份不限量的照片和视频」；
   - 默认备份覆盖相机目录（`DCIM/PixelSync_*` 会自动归入 `合集 → 在此设备上 → 相机`）。
4. 在主用户（User 0）开启 **开发者选项 → USB 调试**。

> 运行期间程序会自动延长息屏超时并将 OLED 面板物理断电（不锁屏、零屏幕发热，后台 UI 自动化正常运行）。

---

## 3. 透传 USB 接口并授权 ADB

1. 按 [USB 透传指南](USB_PASSTHROUGH.md) 将 Pixel 1 所在的物理 USB 端口透传给群晖虚拟机。
2. 启动容器：
   ```bash
   docker compose up -d --build
   ```
3. 解锁 Pixel 1 主用户，在「允许 USB 调试吗？」弹窗中勾选 **「一律允许使用这台计算机进行调试」** 并确认（ADB 密钥持久化在 `./data/adb-home/.android/adbkey`）。
4. 核对双用户 ID 与存储权限：
   ```bash
   docker exec pixel-photo-sync pixel-sync inspect-profiles
   ```
   确认主用户 `adb_storage_readable: true` 且副用户 `adb_mediastore_accessible: true`。若用户 ID 或 `profile_label` 与 `profiles.json` 不一致，更新后执行 `docker compose restart pixel-photo-sync`。

---

## 4. 小批量端到端验收（`TEST_LIMIT=5`）

等待调度器自动推完两个账号的首批 5 个样本后，在 `https://photos.google.com` 逐项核对：

- [ ] 3 组 iPhone Live Photo 显示动态角标、播放流畅且保留原声；
- [ ] 拍摄时间、时区、GPS、设备型号与群晖原片一致；
- [ ] 显示 **原始画质** 且 **此内容不会占用您的账号存储空间**；
- [ ] 自动释放空间后，手机对应目录与 `staging/` 清空，群晖源目录原片完好；
- [ ] `docker exec pixel-photo-sync pixel-sync status` 显示 `backed_up` 正常计数。

---

## 5. 跳过云端已有照片并开启 5 GB 全量同步

1. 按 [云端跳过与分批清理指南](CLOUD_CLEANUP_GUIDE.md) 安装油猴脚本 [`tools/pixel-photo-sync.user.js`](../tools/pixel-photo-sync.user.js)，分别为两个 Google 账号一键提取并应用跳过标记，避开云端已有的完好原片。
2. 将 `.env` 中 `TEST_LIMIT=5` 改为 `TEST_LIMIT=0` 并重启生效：
   ```bash
   sed -i 's/^TEST_LIMIT=.*/TEST_LIMIT=0/' /volume1/docker/pixel-photo-sync/.env
   cd /volume1/docker/pixel-photo-sync && docker compose up -d
   docker exec pixel-photo-sync pixel-sync status
   ```
