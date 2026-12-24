# Pixel 1 首次接入与验收手册

> 当前生产环境（`192.0.2.20:/root/pixel-photo-sync`）默认开启 **`TEST_LIMIT=5`** 试跑护栏：每个账号首次只会精选 **3 组 Live Photo + 1 张普通照片 + 1 个小视频** 推送验收，在你亲自确认全部无误并手动改为 `TEST_LIMIT=0` 之前，**绝不会推送全量 239 GB 照片**。

---

## 第一步：填写两个 Profile 的 PIN 与 Google 邮箱（在 `192.0.2.20`）

1. **填写锁屏 PIN**（`chmod 600`，绝不入 Git，绝不进日志/TG）：
   ```bash
   ssh root@192.0.2.20
   nano /root/pixel-photo-sync/.secrets.env
   ```
   填入：
   ```dotenv
   PIN_ALICE=你的主用户锁屏PIN
   PIN_BOB=你的副用户锁屏PIN
   ```
2. **填写两个账号的 `google_email`**（强校验防串号：云端导入/清理强制要求，且原生释放空间点击前会自动核对 Google Photos 界面邮箱）：
   ```bash
   nano /root/pixel-photo-sync/profiles.json
   ```
   在 `alice` 和 `bob` 节点中各自补充 `"google_email": "对应完整@gmail.com"`。
3. 重启生效：
   ```bash
   cd /root/pixel-photo-sync && docker compose restart pixel-photo-sync
   ```

---

## 第二步：Pixel 1 手机端基础准备（原厂锁 BL / 未 Root）

1. **保持原厂未 Root、锁 Bootloader**，确保 Play 保护机制认证正常。
2. **关闭省电模式（Battery Saver）**，连接稳定的家庭 5GHz Wi-Fi，机身放置在通风散热良好处（不要扣在软垫/被子里）。
3. **强烈建议在两个 Profile 的 Play 商店关闭 Google Photos 自动更新**：防止新版 UI 变更导致原生「释放空间」按钮文案或 `resource-id` 变动。
4. **重要提醒**：Google Photos 原生「释放空间（Free up space）」会清理当前 Profile 手机上**所有已备份到云端的本地副本**（不仅限于 `PixelSync_*` 目录）。请确保 Pixel 1 作为专用备份机，不要在手机本地存放尚未另行归档的孤本照片。
5. **分别核对两个 Profile 的 Google Photos 备份设置**：
   - 打开 Google Photos → 右上角头像 → 相册设置 → 备份：
     - 确认登录的是正确的 Google 账号；
     - 确认画质显示 **原画质（无限免费存储空间）**。
6. **主 Profile（User 0）开启 USB 调试**：
   - 设置 → 关于手机 → 连续点击「版本号」7 次开启开发者选项；
   - 设置 → 系统 → 开发者选项 → 开启 **USB 调试（USB debugging）**。

---

## 第三步：插 USB 到 PVE 并一键核对双 Profile 信息

1. 用带数据传输功能的 USB-C 线将 Pixel 1 直接插在 **PVE 物理机（`192.0.2.30`）** 任意空余 USB 口。
2. 解锁 Pixel 1 主用户，在弹出的「允许 USB 调试吗？」窗口中：
   - **勾选「一律允许使用这台计算机进行调试」**；
   - 点击 **允许**。（PVE 宿主机已将 ADB 密钥持久化在 `/var/lib/pixel-adb/.android/adbkey`，授权一次后长期免弹窗。）
3. 在 `192.0.2.20` 探测手机用户与权限：
   ```bash
   docker exec pixel-photo-sync pixel-sync inspect-profiles
   ```
   你会看到类似输出：
   ```json
   {
     "current_user_id": 0,
     "users": [
       {"id": 0, "name": "机主", "is_primary": true, "is_work_profile": false, "has_google_photos": true, "adb_storage_readable": true},
       {"id": 10, "name": "bob", "is_primary": false, "is_work_profile": false, "has_google_photos": true, "adb_storage_readable": false}
     ]
   }
   ```
4. **按实际输出核对 `/root/pixel-photo-sync/profiles.json`**：
   - `alice`：`android_user_id` 对应主用户（通常 `0`），`profile_label` 改成主用户在快捷设置里显示的精确名称（如 `"机主"` 或 `"Owner"`）。
   - `bob`：`android_user_id` 改成副用户实际 ID（通常 `10`），`profile_kind` 按 `is_work_profile` 设为 `"secondary"`（多用户）或 `"work"`（工作资料），`profile_label` 改成副用户在快捷设置里显示的精确名称。
   - 修改后执行 `docker compose restart pixel-photo-sync`。

---

## 第四步：副 Profile 配对 Syncthing-Fork（仅需一次）

> 因为 Android 10 未 Root 时 `adbd` 无法写入 `/storage/emulated/10`，副 Profile 采用独立的 `pixel-syncthing` 容器仅同步 `staging/bob` 中转目录。

1. 在 Pixel 1 切换到 **副 Profile（`bob`）**，安装开源的 **Syncthing-Fork**（F-Droid 或 Google Play）。
   - 授予 Syncthing-Fork「全部文件存储权限」，并在系统电池优化中将其设为**不受限制**。
2. 在 `192.0.2.20` 查看 Syncthing WebUI 账密：
   ```bash
   cat /root/pixel-photo-sync/.syncthing-gui-creds
   ```
3. 在电脑浏览器打开 **`https://192.0.2.20:8384`**（已启用 TLS + Basic Auth，首次访问请信任自签证书），使用上述账密登录。
4. 添加设备 & 共享目录：
   - **添加远程设备**：扫描或输入手机副 Profile Syncthing-Fork 的设备 ID；
   - **添加文件夹**：
     - 文件夹 ID（Folder ID）：必须严格填写 **`pixel-bob`**（与 `profiles.json` 的 `syncthing_folder_id` 一致）；
     - 文件夹路径（Folder Path）：**`/var/syncthing/staging/bob`**（容器物理上仅挂载此目录）；
     - 共享对象：勾选刚添加的 Pixel 1 副 Profile 设备；
     - 文件夹类型：**发送与接收（Send & Receive）**。
5. 在手机副 Profile Syncthing-Fork 接受配对与共享目录：
   - 本地目录指向 **`DCIM/PixelSync_bob`**；
   - 类型设为 **发送与接收（Send & Receive）**（Google Photos 原生释放空间删除本地副本后，需能反向删空宿主机 `staging/bob` 以触发下一批）。
6. 在 `192.0.2.20` 确认识别成功：
   ```bash
   docker exec pixel-photo-sync pixel-sync status
   ```
   确认 `bob` 的 Syncthing 行显示 `configured=True connected=True`。

---

## 第五步：小批量真机端到端验收（`TEST_LIMIT=5`）

1. 等待调度器自动推送（每 30 秒一轮），Telegram Topic 7 会收到两账号各自的「试跑批次已送达」通知。
2. **首次必做（开启设备文件夹备份开关）**：
   - 空文件夹在 Google Photos 里不会出现；当首批 5 个样本到达后：
     - 在主 Profile（`alice`）打开 Google Photos → 合集/库 → **设备上的照片** → 点进 **`PixelSync_alice`** → 打开 **备份** 开关；
     - 切到副 Profile（`bob`）打开 Google Photos → 合集/库 → **设备上的照片** → 点进 **`PixelSync_bob`** → 打开 **备份** 开关。
3. **在 `photos.google.com` 网页端与手机端逐项验收**：
   - [ ] 3 组 iPhone Live Photo 显示动态角标，点击播放**画面流畅且有原声**；
   - [ ] 展开详情面板，确认显示 **原始拍摄时间、GPS 位置未丢失**，且标注 **原画质（不占存储空间 / This item doesn't take up space in your account storage）**；
   - [ ] 等待系统自动触发原生释放空间（或手动联调一次）：
     ```bash
     docker exec pixel-photo-sync pixel-sync freeup-now --account alice --force
     ```
     确认手机 `DCIM/PixelSync_*` 与宿主机 `staging/*` 自动清空，且群晖源片完好无损。
   - [ ] 确认 `pixel-sync status` 显示两账号均为 `test_completed=True`。

---

## 第六步：（可选）先导入云端清单自动跳过已传旧照，再放开全量

如果两个 Google Photos 账号里此前已经备份过大量照片，**强烈建议在放开 `TEST_LIMIT=0` 之前先执行一次云端清单导入**，跳过云端已完好存在的原画质 Live Photo 与普通照片，省去数天无效重传——详见 **[云端跳过与清理指南](CLOUD_CLEANUP_GUIDE.md)**。

验收无误后，放开双账号全量自动轮转：

```bash
ssh root@192.0.2.20
sed -i 's/^TEST_LIMIT=.*/TEST_LIMIT=0/' /root/pixel-photo-sync/.env
cd /root/pixel-photo-sync && docker compose up -d
docker logs -f --tail 50 pixel-photo-sync
```

> 建议同时配合 Home Assistant 智能插座给 Pixel 1 充电口设置按电量定时通断电（如 25%–80% 区间循环），配合程序内置 `42°C → 36°C` 滞回电池温控，最大程度延长 Pixel 1 电池寿命。
