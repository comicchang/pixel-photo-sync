# Pixel 1 首次接入与验收手册（群晖本机版）

> 当前群晖环境（`192.0.2.10:/volume1/docker/pixel-photo-sync`）默认开启 **`TEST_LIMIT=5`** 试跑护栏：每个账号首次只会精选 **3 组 Live Photo + 1 张普通照片 + 1 个小视频** 推送验收，在你亲自确认全部无误并手动改为 `TEST_LIMIT=0` 之前，**绝不会推送全量 239 GB 照片**。

---

## 第一步：填写两个 Profile 的 PIN 与 Google 邮箱（在群晖 `192.0.2.10`）

1. **填写锁屏 PIN**（`chmod 600`，绝不入 Git，绝不进日志/TG）：
   ```bash
   ssh alice@192.0.2.10
   vi /volume1/docker/pixel-photo-sync/.secrets.env
   ```
   填入：
   ```dotenv
   PIN_ALICE=你的主用户锁屏PIN
   PIN_BOB=你的副用户锁屏PIN
   ```
2. **填写两个账号的 `google_email`**（强校验防串号：云端导入/清理强制要求，且原生释放空间点击前会自动核对 Google Photos 界面邮箱）：
   ```bash
   vi /volume1/docker/pixel-photo-sync/profiles.json
   ```
   在 `alice` 和 `bob` 节点中各自补充 `"google_email": "对应完整@gmail.com"`。
3. 重启生效：
   ```bash
   cd /volume1/docker/pixel-photo-sync && docker compose restart pixel-photo-sync
   ```

---

## 第二步：Pixel 1 手机端基础准备（原厂锁 BL / 未 Root）

1. **保持原厂未 Root、锁 Bootloader**，确保 Play 保护机制认证正常。
2. **关闭省电模式（Battery Saver）**，连接稳定 5GHz Wi-Fi，机身放置在通风散热良好处。
3. **强烈建议在两个 Profile 的 Play 商店关闭 Google Photos 自动更新**：防止新版 UI 变更导致原生「释放空间」控件变动。
4. **重要提醒**：Google Photos 原生「释放空间（Free up space）」会清理当前 Profile 手机上**所有已备份到云端的本地副本**（不仅限于 `PixelSync_*` 目录）。请确保 Pixel 1 为专用备份机，勿在本地保留未另行归档的孤本照片。
5. **分别核对两个 Profile 的 Google Photos 备份设置**：确认登录对应 Google 账号且显示 **原画质（无限免费存储空间）**。
6. **主 Profile（User 0）开启 USB 调试**：设置 → 开发者选项 → 开启 **USB 调试**。

---

## 第三步：将 Pixel 1 USB 口透传给群晖虚拟机并核对双 Profile

1. 按 [`deploy/PVE-VMID-USB-PASSTHROUGH.md`](../deploy/PVE-VMID-USB-PASSTHROUGH.md) 将插着 Pixel 1 的物理 USB 口透传给群晖虚拟机（推荐按 **USB 物理端口**透传，支持热插拔且免疫 Android 重启 PID 变更）。
2. 解锁 Pixel 1 主用户，在弹出的「允许 USB 调试吗？」窗口中：
   - **勾选「一律允许使用这台计算机进行调试」**；
   - 点击 **允许**。（ADB 密钥已持久化在 `/volume1/docker/pixel-photo-sync/data/adb-home/.android/adbkey`，容器重建后长期免弹窗。）
3. 在群晖 `192.0.2.10` 探测手机用户与权限：
   ```bash
   docker exec pixel-photo-sync pixel-sync inspect-profiles
   ```
4. **按实际输出核对 `/volume1/docker/pixel-photo-sync/profiles.json`**：
   - `alice`：`android_user_id` 对应主用户（通常 `0`），`profile_label` 改成快捷设置里显示的精确名称（如 `"机主"` 或 `"Owner"`）。
   - `bob`：`android_user_id` 改成副用户实际 ID（通常 `10`），`profile_kind` 按 `is_work_profile` 设为 `"secondary"`（多用户）或 `"work"`（工作资料），`profile_label` 改成副用户在快捷设置里显示的精确名称。
   - 修改后执行 `cd /volume1/docker/pixel-photo-sync && docker compose restart pixel-photo-sync`。

---

## 第四步：副 Profile 配对 Syncthing-Fork（仅需一次，独立端口 `:8385`）

> 群晖本机已运行原生 Syncthing（占用 `:8384` / `:22000`）。本方案的伴生 `pixel-syncthing` 容器使用独立端口 **WebUI HTTPS `:8385` / 数据同步 `:22001`**，物理上**仅挂载 `./staging/bob`**，与原生 Syncthing 零冲突、与照片源目录完全隔离。

1. 在 Pixel 1 切换到 **副 Profile（`bob`）**，安装开源的 **Syncthing-Fork**（F-Droid 或 Google Play），授予「全部文件存储权限」，并在系统电池优化中设为**不受限制**。
2. 在群晖 `192.0.2.10` 查看伴生 Syncthing WebUI 账密：
   ```bash
   cat /volume1/docker/pixel-photo-sync/.syncthing-gui-creds
   ```
3. 在电脑浏览器打开 **`https://192.0.2.10:8385`**（信任自签证书），使用上述账密登录。
4. 添加设备 & 共享目录：
   - **添加远程设备**：扫描或输入手机副 Profile Syncthing-Fork 的设备 ID；
   - **添加文件夹**：
     - 文件夹 ID（Folder ID）：必须严格填写 **`pixel-bob`**；
     - 文件夹路径（Folder Path）：**`/var/syncthing/staging/bob`**；
     - 共享对象：勾选 Pixel 1 副 Profile 设备；
     - 文件夹类型：**发送与接收（Send & Receive）**。
5. 在手机副 Profile Syncthing-Fork 接受配对与共享目录：
   - 本地目录指向 **`DCIM/PixelSync_bob`**；
   - 类型设为 **发送与接收（Send & Receive）**（Google Photos 原生释放空间后反向清空宿主机 `staging/bob` 触发下一批）。
6. 在群晖 `192.0.2.10` 确认识别成功：
   ```bash
   docker exec pixel-photo-sync pixel-sync status
   ```
   确认 `bob` 的 Syncthing 行显示 `configured=True connected=True`。

---

## 第五步：小批量真机端到端验收（`TEST_LIMIT=5`）

1. 等待调度器自动推送首批 5 样本，分别在 Pixel 1 的两个 Profile 打开 Google Photos → 合集/库 → **设备上的照片**，为 **`PixelSync_alice`** 与 **`PixelSync_bob`** 开启 **备份** 开关（空文件夹默认不显示，收到首批样本后立即可见）。
2. 在 `photos.google.com` 网页端与手机端核查：
   - [ ] 3 组 iPhone Live Photo 显示动态角标且**播放流畅、带原声**；
   - [ ] 详情显示 **原拍摄时间、GPS 保留** 且 **原画质不占 Google 账户存储空间**；
   - [ ] 自动触发一次「释放空间」后（也可手动联调 `docker exec pixel-photo-sync pixel-sync freeup-now --account alice --force`），手机目录与 `staging/` 清空，群晖 `/volume1/homes/*/Photos` 原片完好；
   - [ ] `pixel-sync status` 显示两账号 `test_completed=True`。

---

## 第六步：（可选）先导入云端清单跳过旧照，再放开全量轮转

若云端已有大量旧照，建议先按 **[云端跳过与清理指南](CLOUD_CLEANUP_GUIDE.md)** 导入清单跳过已有完好照片，再放开全量：

```bash
ssh alice@192.0.2.10
sed -i 's/^TEST_LIMIT=.*/TEST_LIMIT=0/' /volume1/docker/pixel-photo-sync/.env
cd /volume1/docker/pixel-photo-sync && docker compose up -d
docker logs -f --tail 50 pixel-photo-sync
```

> 建议给 Pixel 1 充电口配智能插座按电量通断电（如 25%–80% 循环），配合程序内置 `42°C → 36°C` 滞回电池温控保护 10 年机龄电池。
