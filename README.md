# Pixel 1 双账号无损 Live Photo 自动备份流水线

> 记录日期：2026-12-24  
> 涉及节点：PVE 物理机 `192.0.2.30` / 群晖 VM <VMID> `192.0.2.10`（`alice-DSM`）/ Docker 主机 CT 200 `192.0.2.20`（`docker-host`）  
> 核心服务路径：`192.0.2.20:/root/pixel-photo-sync/`  
> 告警通道：`192.0.2.20:8877`（`aio-tg-relay` → Forum Topic `7` 基础设施与运维）

---

## 1. 背景与硬约束

本流水线用于将家庭群晖 **Synology Photos** 中两个账号（`alice`、`bob`）备份的苹果与安卓照片，持续、无损、按批限流地推送到初代 **Google Pixel（Pixel 1，Android 10）** 的两个独立 Profile，完成合法的 **Google Photos 无限原画质备份**。

设计必须严守以下底线：
1. **Pixel 1 保持原厂未 Root、锁 Bootloader**：不破坏 Play 保护机制认证、不清空整机数据、避免触发 Google 账号风控。
2. **群晖原片三层只读绝对安全**：源目录在 NFS 服务端、宿主机挂载、Docker 卷三层强制只读（`ro`），严禁修改、重命名、删除源片，严禁将源目录直接同步给手机。
3. **Live Photo 真无损封装**：将成对 iPhone `HEIC/JPG + MOV` 无损封装为单文件标准 **Google Motion Photo**（含 `XMP-GCamera:MotionPhoto=1`、`Container:Directory` 及迁移后的 Apple 关键帧时间戳），保留原始拍摄时间、GPS、视频与音频轨；对小米等安卓原生标准 Motion Photo 原样透传，不破坏其 UltraHDR `GainMap`。
4. **双账号物理隔离不串号**：Pixel 1 的主/副 Profile 分别对应群晖 `alice` 与 `bob`，服务端独立队列、独立 `staging/` 目录、全机单批次互斥公平轮转。
5. **严禁撑爆 16GB/32GB 空间、严禁按时间盲删**：单批上限 `2.0 GB / 200 文件` 且实时校验手机 `/data` 剩余空间 `≥4 GB`；清理权 100% 交给 **Google Photos 原生「释放空间（Free up space）」**，程序绝不执行 `rm` 删除手机照片。

---

## 2. 总体架构与物理拓扑

实机探查确认：群晖 `192.0.2.10`（MAC `00:11:32:fa:6c:d3`）为 **PVE `192.0.2.30` 上的 VM <VMID>（无 Docker）**，`192.0.2.20` 为同一物理机上的特权 **LXC 200**。

因此，Pixel 1 的 USB 线直接插在 **PVE 物理机任意空余 USB 口**，由 PVE 宿主机原生运行持久化 `adb` Server 并通过白名单 `socat` 桥接给 `docker-host`——**零重启 CT 200 / VM <VMID>、热插拔不丢句柄、ADB 密钥持久化一次授权永久有效**。

```mermaid
flowchart TD
    subgraph NAS["群晖 VM <VMID> (192.0.2.10) · NFS ro 导出"]
        S1["/volume1/homes/alice/Photos"]
        S2["/volume1/homes/bob/Photos"]
    end

    subgraph DOCKER["Docker 主机 CT 200 (192.0.2.20) · /root/pixel-photo-sync"]
        M1["/mnt/synology-photos (ro)"]
        M2["/mnt/synology-photos-bob (ro)"]
        APP["pixel-photo-sync\n(Python + ExifTool + MotionPhoto2@ff46699 + SQLite WAL)"]
        ST1["staging/alice/"]
        ST2["staging/bob/"]
        SYNC["pixel-syncthing (HTTPS :8384)\n仅物理挂载 staging/bob，隔离源片与 alice"]
        TG["aio-tg-relay (:8877)\nTopic 7 运维告警"]
    end

    subgraph PVE["PVE 宿主机 (192.0.2.30)"]
        ADB["pixel-adb-server (127.0.0.1:5037)\n+ pixel-adb-bridge (usb-host:15037 仅放行 docker-host)"]
    end

    subgraph PIXEL["Pixel 1 (插 PVE USB 口 · 原厂锁 BL / 未 Root)"]
        U0["主 Profile (User 0 · alice)\nDCIM/PixelSync_alice\nUSB-ADB 直推 + SHA-256"]
        U10["副 Profile (User 10 · bob)\nDCIM/PixelSync_bob\nSyncthing-Fork 双向中转"]
    end

    S1 --> M1 --> APP
    S2 --> M2 --> APP
    APP --> ST1
    APP --> ST2 --> SYNC
    APP --> TG
    APP <-->|"ADB_SERVER_SOCKET"| ADB
    ST1 -->|"adb push + sha256sum"| U0
    SYNC <-->|"仅中转目录双向同步"| U10
    ADB <-->|"切 Profile / PIN 解锁 / 温控 / 流量监控 / 原生释放空间"| PIXEL
```

---

## 3. 双账号数据基线与机型实查

服务首次全库扫描（已自动过滤群晖 `@eaDir`、`#recycle`、`.SynologyWorkingDirectory`、`.DS_Store`、`Thumbs.db` 等约 ~47 GB 冗余缩略图）结果如下（**0 失败**）：

| 账号 | 群晖源路径 | 覆盖设备（`MobileBackup/`） | 待同步总数 | 净源片体积 | 媒体分布 |
|---|---|---|---|---|---|
| **`alice`** | `/volume1/homes/alice/Photos` | `iPhone`、`iPhone 12`、`Xiaomi 18 Fold`、`HBN-AL00` | **18,083 项** | **178.61 GB** | Live Photo `10,830`、普通照片 `5,828`、视频 `1,425` |
| **`bob`** | `/volume1/homes/bob/Photos` | `iPhone`、`yumiphone12` | **21,529 项** | **60.70 GB** | Live Photo `2,772`、普通照片 `16,613`、视频 `2,144` |
| **合计** | — | — | **39,612 项** | **239.31 GB** | iPhone Live Photo `13,602` 组 + 小米原生 MotionPhoto `354` 张 |

### 各机型动态照片实测核查
- **iPhone（`alice` + `bob`）**：成对 `HEIC/JPG + MOV`。采用 **L1 同目录同名 + EXIF 校验**（防碰巧同名的独立长视频被误合并）+ **L2 同目录 Apple `ContentIdentifier` 兜底**（兼容 `IMG_1234(1).MOV` 变体），要求源片 `mtime` 稳定 `≥120s` 后再入队。
- **小米 `Xiaomi 18 Fold`**：实测 448 张图中 **354 张 `MVIMG_*.jpg`** 本身已是标准 Google MotionPhoto v1 + UltraHDR GainMap（`XMP-GCamera:MotionPhoto=1`、`DirectoryItemSemantic: Primary, GainMap, MotionPhoto`）。扫描器检测到 `MotionPhoto=1` 后直接原样复制透传，保留完整动态视频与 UltraHDR。
- **华为 `HBN-AL00`（Pura 70 Pro+）**：实测 1,377 张 JPG 均无内嵌动态视频流（0 张私有动态图），按普通照片/视频原样备份。

---

## 4. 关键工程设计与安全机制

### 4.1 绕过 Android 10 免 Root 副用户存储隔离
Android 10 对多用户/工作资料实施严格的存储命名空间隔离，未 Root 的 `adbd` 仅能直写主用户 `/storage/emulated/0`，无法直写副用户 `/storage/emulated/10`。本方案采用**按 Profile 独立传输策略**：
- **主 Profile（`alice`, `user=0`, `transport=adb`）**：
  - 经 PVE USB-ADB 原子推送（`.tmp_sync` → `stat` 字节核对 → `mv` → 恢复 `mtime`）→ 按 50 文件一批在手机端跑 `sha256sum` 校验 bit-level 一致性 → 双保险触发 Android 10 媒体库扫描（每 20 文件批量 `MEDIA_SCANNER_SCAN_FILE` + `content call --method scan_volume --uri content://media --arg external_primary`）。
- **副 Profile（`bob`, `user=10`, `transport=syncthing`）**：
  - 调度器经两阶段原子发布（先写 Syncthing 忽略的 `.*.tmp` → 提交 SQLite `staged` → `os.replace` 发布，并复核全视频段与跨 FS 移动后 SHA-256）写入 `staging/bob/` → ADB 切换到副 Profile 并输入 PIN 解锁 → 唤醒副 Profile 内的 **Syncthing-Fork** → 经 `pixel-syncthing` HTTPS REST API 逐文件校验 `/rest/db/file` 本地索引 + `/rest/db/completion` 全部 peer `100%` 送达 → 切回 Google Photos 监控上传并执行原生「释放空间」。
  - Google Photos 删空手机副 Profile 本地文件后，Syncthing 双向同步（`pixel-syncthing` 容器物理仅挂载 `./staging/bob/`）在 `freed_ok` 后的有界结算轮询窗口（默认 180s）内自动将宿主机 `staging/bob/` 清空，作为精确完成回执，完全不依赖受限的 `/storage/emulated/10` ADB 读权限；清空后自动停止副 Profile Syncthing-Fork 降温并轮转回主账号。

### 4.2 双 Profile 切换、PIN 解锁与安全熔断
- **多用户切换**：优先尝试 `am switch-user <uid>`；普通零售版 Android 10 无权时自动回退为 100% 免 Root 的 **UIAutomator 快捷设置多用户切换**（`cmd statusbar expand-settings` → 点击 `multi_user_switch` → 点击对应 Profile 名称）。若探测结果为 Work Profile，则直接在主用户下通过 `--user <uid>` 拉起工作版 Google Photos 并响应 Work Challenge。
- **PIN 与凭据保护**：PIN 存放在 `docker-host` 的 `chmod 600` 文件 `/root/pixel-photo-sync/.secrets.env` 中；`adb` 子进程环境变量强制剥离 `pin_env`，且 PIN 通过 `adb shell` stdin 传入（绝不进入进程 `argv`/`/proc/<pid>/cmdline`）；日志 Filter+Formatter 双层脱敏（覆盖异常 traceback）、DB note 与 Telegram 告警统一脱敏 PIN 与 Syncthing 密钥；UIAutomator 仅使用私有 `/data/local/tmp` 并在写盘前清洗 `password="true"`/PIN 节点且在 `finally` 中清除设备临时 XML。**同一账号连续 2 次 PIN 解锁失败会自动熔断暂停该账号并发告警**。Syncthing WebUI（`:8384`）已启用 **HTTPS (`tls="true"`) + bcrypt 账密认证**（无凭据访问 `/rest/*` 返回 `401`），明文凭据独立存放在宿主机 `chmod 600` 的 `/root/pixel-photo-sync/.syncthing-gui-creds`（未挂载进任何容器）。

### 4.3 上传监测、原生释放空间与 Fail-Closed 守卫
- **跨用户精确流量采样**：读取 Google Photos 跨用户真实 Linux UID（`android_user_id * 100000 + appId`）在 `/proc/net/xt_qtaguid/stats`（或 `dumpsys netstats`）的上行 `tx_bytes`，连续 3 个 60 秒窗口增量 `<256 KB` 即判定空闲（首个空闲窗口会以极低亮度 `brightness=1` 轻唤 Photos 防止 Android Doze 休眠卡住上传）；若 Android 10 上流量遥测不可读，绝不盲判空闲，回退按 `periodic_freeup_sec` 温和节拍触发。
- **原生释放空间（零盲删 + 邮箱与用户核验）**：通过跨语言 `resource-id`（`account_particle_disc` → 核验当前账号菜单内可见配置的 `google_email` → `释放空间|Free up space` → 每轮复核当前前台 Android user ID → `free_up_button` → `free_up_space_completed_title` / `done_button`）配合中英文文字兜底自动点击（确认弹窗限定仅点击 Photos/系统权限包内按钮），内置 ANR 弹窗检测与重启恢复，删除等待超时 `300s`，UI 快照保存在 `data/logs/ui_dump_<account>.xml`。
- **双通道 Fail-Closed 异常清空拦截**：无论是 ADB 还是 Syncthing 通道，**仅当本批次确实收到原生释放空间 UI 完成信号（`freed_ok`，不含 `freed_timeout`）并在有界结算窗口内**，才允许将文件消失判定为 `backed_up`，结算完成后立即收回授权（`freeup_executed_at=None`）；任何失败尝试均不解除该守卫；在释放窗外发生 Syncthing 反向清空或手机端误删时立即置 `stuck` 并发告警。同时，NFS 源目录断挂/空目录/零媒体占位、设备 `free_mb`/`battery_temp_c` 不可读、设备端 `sha256sum` 失败、Syncthing API 瞬时不可达均实行 Fail-Closed（不标缺失、不误删 staging、不假完成）。
- **滞回电池温控**：全程监控 `dumpsys battery` 温度，达到 `≥42.0°C` 立即 `force-stop --user <uid>` Google Photos 并熄屏降温，直至 `≤36.0°C` 才恢复，保护 10 年机龄 Pixel 1 电池不鼓包。
- **崩溃自愈与单批次互斥**：SQLite 引擎级唯一局部索引强制全局单 active batch 互斥；`mark_item_staged`/`mark_item_failed`/`update_batch`/`mark_batch_items_status`/`mark_batch_items_on_device_by_output`/`mark_items_backed_up_by_output` 全链路带活跃状态与归属 CAS 防止废弃复活或跨批污染；中断的 `preparing` 批次重启先补完两阶段 `os.replace` 再清理孤立 `.tmp`；提供 `pixel-sync abandon-batch` CLI 逃生口幂等中止卡死批次并将未备份项归还 `pending`。容器内 **41/41 回归单测全部通过**。

---

## 5. 无损封装实测验证记录

使用 `docker exec pixel-photo-sync pixel-sync test-mux --account <alice|bob> --limit 5` 对两账号真实源片做了非破坏性封装验证（产物已清理，源片未受任何修改）：

| 账号 | 实测样本 | `XMP-GCamera:MotionPhoto` | 关键帧时间戳迁移 (`us`) | `DirectoryItemMime` / 嵌入视频体积 | 原始拍摄时间 & GPS | 嵌入视频流抽取校验 |
|---|---|---|---|---|---|---|
| `alice` | `2023/09/IMG_3010.HEIC + .MOV` | `1` (v1) | `1370000` | `image/heic, video/quicktime` / `3,533,941 B` | 完整保留 | 完整 `MOV`（`hvc1` + 3ch `lpcm` 音频，`1.97s`） |
| `alice` | `2023/09/IMG_3011.HEIC + .MOV` | `1` (v1) | `468333` | `image/heic, video/quicktime` / `3,254,984 B` | 完整保留 | 完整 `MOV`（`hvc1` + 3ch `lpcm` 音频，`1.99s`） |
| `alice` | `2023/09/IMG_3012.HEIC + .MOV` | `1` (v1) | `1441667` | `image/heic, video/quicktime` / `3,002,899 B` | 完整保留 | 完整 `MOV`（`hvc1` + 3ch `lpcm` 音频，`1.76s`） |
| `bob` | `2023/08/IMG_2755.HEIC + .MOV` | `1` (v1) | `1375000` | `image/heic, video/quicktime` / `4,387,815 B` | 完整保留 | XMP & 字节体积校验通过 |
| `bob` | `2023/07/IMG_6541.HEIC + .MOV` | `1` (v1) | `1356667` | `image/heic, video/quicktime` / `5,132,040 B` | 完整保留 | XMP & 字节体积校验通过 |
| `bob` | `2023/07/IMG_6540.HEIC + .MOV` | `1` (v1) | `1006667` | `image/heic, video/quicktime` / `5,006,140 B` | 完整保留 | XMP & 字节体积校验通过 |

---

## 6. 三节点落盘文件清单

| 节点 | 路径 / 服务 | 作用 |
|---|---|---|
| **群晖 `192.0.2.10`** | `/etc/exports.d/pixel-photo-sync.exports` | 对 `192.0.2.20` 只读（`ro`）导出 `alice`（`uid=1026`）与 `bob`（`uid=1027`）照片目录；独立于 `/etc/exports` 防 DSM 面板覆盖 |
| **PVE `192.0.2.30`** | `/etc/systemd/system/pixel-adb-server.service` | 持久化本地 ADB Server（`127.0.0.1:5037`，密钥存 `/var/lib/pixel-adb/.android/adbkey`） |
| **PVE `192.0.2.30`** | `/etc/systemd/system/pixel-adb-bridge.service` | `socat` 监听 `192.0.2.30:15037`，白名单仅放行 `192.0.2.20/32`（实测 `docker-host` 握手 `OKAY00040029`，`nas-host` 被立即拒绝） |
| **Docker 主机 `192.0.2.20`** | `/etc/fstab` | 持久化只读挂载 `/mnt/synology-photos` 与 `/mnt/synology-photos-bob` |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/docker-compose.yml` | 编排 `pixel-photo-sync` 与 `pixel-syncthing`（均采用本地 Debian trixie 构建，与 PVE `adb 1:34.0.5-12` 协议 41 同源一致） |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/profiles.json` | 双账号源目录、目标 `android_user_id`、`profile_kind`、`profile_label`、传输模式映射 |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/.env` | 批次大小、空间底线、滞回温控、试跑数量 `TEST_LIMIT`、告警 Topic 7 等全局参数 |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/.secrets.env` (`0600`) | 存放 `PIN_ALICE` 与 `PIN_BOB` |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/.syncthing-gui-creds` (`0600`) | 存放 Syncthing WebUI 登录账密（`pixelsync` + 随机密码，未挂载进容器） |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/data/progress.db` | SQLite WAL 持久化进度、批次状态与失败记录 |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/app/` | 模块化源码：`config.py` / `db.py` / `scanner.py` / `muxer_wrap.py` / `adb_ctrl.py` / `syncthing_client.py` / `cloud_sync.py` / `dispatcher.py` / `notifier.py` / `cli.py` |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/tools/` | 浏览器端半手动工具：`export_cloud_inventory.js`（只读全库清单导出）与 `apply_cloud_cleanup.js`（先加待审相册复核，再移入 60 天回收站/一键还原） |
| **Docker 主机 `192.0.2.20`** | `/root/pixel-photo-sync/tests/` | 单元测试：`test_cloud_sync.py`（覆盖自动跳过、配额洗白、静态替换、孤立短 MOV、早期重复与连拍零误删） |

---

## 7. Pixel 1 首次接入与验收步骤

> 当前状态：默认已开启 `TEST_LIMIT=5`（每个账号首次仅自动精选 **3 组 Live Photo + 1 张普通照片 + 1 个小视频** 推送验收），验收通过前绝不会跑全量 239 GB。

1. **填写两个 Profile 的 PIN（在 `192.0.2.20`）**：
   ```bash
   nano /root/pixel-photo-sync/.secrets.env   # 填入 PIN_ALICE 与 PIN_BOB
   cd /root/pixel-photo-sync && docker compose restart pixel-photo-sync
   ```
2. **手机端基础准备（原厂未 Root、锁 BL）**：
   - 关闭省电模式（Battery Saver），连接稳定 Wi-Fi，放在通风散热处。
   - **强烈建议在两个 Profile 的 Play 商店关闭 Google Photos 自动更新**，避免 UI 改版影响释放空间控件定位。
   - **注意**：Google Photos「释放空间」会清理该 Profile 下所有已备份的本地照片（不仅限于 `PixelSync_*`），请确保 Pixel 1 为专用备份机、勿在手机本地留存未另行归档的独立照片。
   - 确认两个 Profile 下的 Google Photos 均已登录对应 Google 账号，且设置 → 备份显示 **原画质（无限免费存储空间）**。
   - 主 Profile 开启开发者选项 → **USB 调试**。
3. **插 USB 并一键核对 Profile 参数**：
   - 将 Pixel 1 插入 PVE 物理机（`192.0.2.30`）任意空余 USB 口，手机弹窗勾选**「一律允许使用这台计算机进行调试」**并确认。
   - 在 `192.0.2.20` 运行：
     ```bash
     docker exec pixel-photo-sync pixel-sync inspect-profiles
     ```
   - 对照输出的 `id`、`name`、`is_work_profile`，核对并更新 `/root/pixel-photo-sync/profiles.json` 中两账号的 `google_email`（强烈建议填写，云端导入/清理强制校验，原生释放空间亦会核对界面邮箱）以及 `bob` 的 `android_user_id`、`profile_kind`（`secondary` 或 `work`）与 `profile_label`（与手机显示名称一致），更新后 `docker compose restart pixel-photo-sync`。
4. **副 Profile 配对 Syncthing-Fork（仅需一次）**：
   - 在 Pixel 1 副 Profile 安装开源 **Syncthing-Fork**（F-Droid / Google Play）。
   - 在 `192.0.2.20` 查看 WebUI 账密：`cat /root/pixel-photo-sync/.syncthing-gui-creds`，使用 **HTTPS** 登录 `https://192.0.2.20:8384`（接受本机自签证书）与副 Profile 配对：
     - 共享目录 ID 设为 **`pixel-bob`**，服务端路径 `/var/syncthing/staging/bob` ↔ 手机副 Profile 路径 `DCIM/PixelSync_bob`，类型设为**发送与接收（Send & Receive）**（容器会自动在 staging 根目录维护 `.stignore` 忽略 `.*.tmp` 临时文件）。
5. **开启设备文件夹备份开关 & 验收 5 样本闭环**：
   - 两个账号各收到 5 个试跑样本后（Telegram Topic 7 会推送通知），**务必在各自 Profile 的 Google Photos → 合集/库 → 设备上的照片 中开启 `PixelSync_alice` 与 `PixelSync_bob` 的备份开关**（空目录不会显示，收到首批后立即可见）。
   - 在 Google Photos 网页端/手机端逐项确认：
     - Live Photo 显示动态角标且**播放有声音**；
     - 详情页显示**原画质且不占用存储空间**；
     - 自动触发一次「释放空间」后（可跑 `docker exec pixel-photo-sync pixel-sync freeup-now --account alice` / `bob` 联调），手机目录清空且群晖原片完好。
6. **放开双账号全量自动轮转**：
   ```bash
   sed -i 's/^TEST_LIMIT=.*/TEST_LIMIT=0/' /root/pixel-photo-sync/.env
   cd /root/pixel-photo-sync && docker compose up -d
   ```

---

## 8. 旧照片自动跳过、静态替换与早期重复清理（定期半手动 / via Agent）

采用**零常驻 Google 登录态**的半手动安全闭环（浏览器临时执行只读/回收站脚本 + 服务端精确比对与规划），支持三大能力：

### 8.1 全量推送前：自动跳过云端已有 Live Photo 与完好旧图
1. **导出云端只读清单**：在已登录 `https://photos.google.com` 的 Chrome DevTools Console 中运行 `192.0.2.20:/root/pixel-photo-sync/tools/export_cloud_inventory.js`（或交由 Agent 通过 Chrome DevTools 执行），只读遍历全库（`lcxiM` + `EWgK9e`）并下载 `cloud_inventory_<account>_YYYY-MM-DD.json`。
2. **拷贝至服务端并预览跳过计划（默认 Dry-run）**：
   ```bash
   scp cloud_inventory_alice_*.json root@192.0.2.20:/root/pixel-photo-sync/data/cloud_inventory_alice.json
   ssh root@192.0.2.20 'docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice.json'
   ```
   - **自动跳过条件**：
     - 本地 Live Photo / 小米 MotionPhoto：云端已存在同文件名编号 + 同拍摄时间（±10s，必要时自动核对 EXIF `DateTimeOriginal`）+ **`isLivePhoto == true`** 且 **`takesUpSpace == false`** → 标为 `skipped_cloud`。
     - 普通照片/视频：云端已存在同文件名编号 + 精确同字节数且 **`takesUpSpace == false`** → 标为 `skipped_cloud`。
   - **默认保留不跳过（自动放行）**：
     - 云端仅有旧静态版（`isLivePhoto == false`）的 Live Photo → 计入 `keep_to_replace_static`，放行重传动态版；
     - 云端虽已是动态版但仍在占存储空间（`takesUpSpace == true`）→ 默认计入 `keep_to_reclaim_quota`，借 Pixel 1 洗白为零配额（如不想洗白可加 `--skip-quota-consuming`）。
3. **确认无误后应用跳过**（随时可用 `pixel-sync unskip-cloud --account alice` 一键撤销）：
   ```bash
   ssh root@192.0.2.20 'docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice.json --apply'
   ```

### 8.2 推送完成后：自动替换旧静态图 + 清理早期重复（仅移入 60 天回收站）
1. **重新导出最新云端清单**并生成清理计划与审查报告：
   ```bash
   ssh root@192.0.2.20 'docker exec pixel-photo-sync pixel-sync plan-cleanup --account alice --file /data/cloud_inventory_alice.json'
   ```
   在 `/root/pixel-photo-sync/data/cleanup/` 下生成：
   - `cleanup_report_<account>_*.md`（分类统计 + 预计释放配额 GB + 保留项/待删项抽查对照表）；
   - `cleanup_plan_<account>_*.json`（待操作 `mediaKeys` / `dedupKeys`）。
2. **四类精确清理规则（连拍防误删 + 邮箱强绑定 + Fail-Closed 守卫）**：
   - **账号邮箱端到端强绑定**：`export_cloud_inventory.js` 无默认账号名且强制校验登录邮箱 `google_email`；`profiles.json` **强制配置 `google_email`**（`import-cloud` 与 `plan-cleanup` 均校验 `≤7 天` 导出新鲜度与邮箱一致）；`apply_cloud_cleanup.js` 执行前强校验 `plan.google_email === signedInEmail`、`trash_media_keys` 与 `trash_dedup_keys` 1:1 对齐；
   - **连拍与编辑变体零误删**：强制按规范完整编号（同时精确保留 iPhone `IMG_3010` 及安卓 `IMG_YYYYMMDD_HHMMSS` / `MVIMG_...` / `DSC_YYYYMMDD_HHMMSS` 秒级与连拍后缀）+ 拍摄时间两两 `±2.5s` + 严格像素分辨率匹配（缺维度直接跳过）+ 全库非回收站与非自有项 `dedupKey` 互斥（共享或缺失 `dedupKey` / 收藏项 / 晚于原件上传的编辑变体 / 压缩版替原画质均转入 `manual_review_only` 不自动清理）；
   - **`replace_static_with_live`**：同组已有 `isLivePhoto=true` 且 `isOriginalQuality=true` → 保留最优动态版，早于动态版上传的旧静态图进回收站（且绝不用占配额或未知配额动态图替换零配额静态图）；
   - **`orphan_live_mov`**：同组已有 `isLivePhoto=true` 且存在 `≤4.5s` 且字节大小明确 `<30 MB` 的同名孤立 `.MOV` 碎片 → 进回收站；
   - **`reclaim_quota_dup`**：同图既有零配额原画质版又有早于其上传的占配额旧版 → 保留零配额版，占配额旧版进回收站；
   - **`early_exact_dup`**：早期多份**精确同字节大小**重复 → 按「Live > 零配额 > 原画质 > 体积大 > 收藏 > 新上传」留 1 份，多余副本进回收站（注：导出接口不含相册归属，务必先用 `MODE="album"` 在待审相册中目视确认后再 `trash`）。
3. **两阶段执行（先复核相册，再进 60 天回收站）**：
   - 在已登录 `https://photos.google.com` 的 Console 载入计划并运行 `tools/apply_cloud_cleanup.js`：
     - **阶段 1（默认 `PIXEL_CLEANUP_MODE = "album"`）**：先自动创建 `PixelSync-待删复核-...` 相册把待删项加入相册，在手机/网页端扫一眼抽查（0 删除风险）；
     - **阶段 2（设 `PIXEL_CLEANUP_MODE = "trash"`）**：限速批量调用 `XwAOJf` 移入 **60 天回收站**（脚本不包含永久清空回收站功能；如需反悔设 `PIXEL_CLEANUP_MODE = "restore"` 一键全量还原）。

### 8.3 已知兼容性边界
- **iPhone HDR 网页端展示**：Google Photos 服务端目前仅对符合 ISO/CD 21496-1 的 iPhone 15+ / iOS 18+ HEIC 显示网页端 HDR 标识；旧机型 HDR HEIC 封装为 Motion Photo 后，**文件内仍无损保留 Apple HDR GainMap**（下载回 iOS 仍为 HDR），仅 Google Photos 网页端按 SDR 渲染。
- **长期插电护电池**：除软件滞回温控（`42°C → 36°C`）外，建议给 Pixel 1 充电口串联现有 Home Assistant 智能插座按电量定时通断电，进一步延长 10 年老电池寿命。

---

## 9. 日常运维速查（在 `192.0.2.20` 执行）

| 场景 | 命令 |
|---|---|
| 查看双账号进度 / Syncthing / Pixel 1 电量温度空间 | `docker exec pixel-photo-sync pixel-sync status` |
| 探测 Pixel 1 多用户 / Work Profile 及权限 | `docker exec pixel-photo-sync pixel-sync inspect-profiles` |
| 实时查看调度日志 | `docker logs -f --tail 100 pixel-photo-sync` |
| 查看失败项 / 一键重试 | `docker exec pixel-photo-sync pixel-sync failed` / `retry-failed` |
| 安全中止卡死/异常批次并归还 pending | `docker exec pixel-photo-sync pixel-sync abandon-batch --batch-id <BATCH_ID>` |
| 单独触发某账号原生释放空间联调 | `docker exec pixel-photo-sync pixel-sync freeup-now --account alice`（或 `bob`） |
| 暂停 / 恢复单账号或全局 | `docker exec pixel-photo-sync pixel-sync pause --account bob` / `resume --account bob` |
| 导入云端清单预览 / 应用自动跳过 | `docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice.json [--apply]` |
| 撤销某账号云端跳过标记 | `docker exec pixel-photo-sync pixel-sync unskip-cloud --account alice` |
| 生成旧静态替换 + 去重清理计划与报告 | `docker exec pixel-photo-sync pixel-sync plan-cleanup --account alice --file /data/cloud_inventory_alice.json` |
| 排查 Google Photos UI 改版导致的点击失败 | `cat /root/pixel-photo-sync/data/logs/ui_dump_alice.xml`（或 `ui_dump_bob.xml`） |
| 核查 PVE 宿主机 ADB 服务（在 `192.0.2.30`） | `systemctl status pixel-adb-server pixel-adb-bridge` |

### 参考开源项目
- **[rikardstorm/PixelVault](https://github.com/rikardstorm/PixelVault)**：原版 Pixel 1 Android 10 免 Root USB-ADB 批次推片、SHA-256 校验、滞回温控与原生「释放空间」UIAutomator 实战参考。
- **[PetrVys/MotionPhoto2](https://github.com/PetrVys/MotionPhoto2)**：iPhone Live Photo 无损封装 Google/Samsung Motion Photo v2/v3 核心工具（固定 commit `ff46699`）。
- **[xob0t/Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit)**：浏览器端开源 Google Photos 元数据过滤、相似去重与回收站批量管理工具。
- **[nbarari/gphotos-storage-recovery](https://github.com/nbarari/gphotos-storage-recovery)**：云端既有占配额照片经 Pixel 1 洗白回收配额参考项目。
