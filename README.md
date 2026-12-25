# pixel-photo-sync

> **免 Root、原厂锁 Bootloader 初代 Google Pixel（Pixel 1）双账号无损 Live Photo 自动备份流水线（群晖单容器纯 USB-ADB + 一体化油猴助手版）**

全部服务收敛为群晖本机（`192.0.2.10:/volume1/docker/pixel-photo-sync`）的**单个 Docker 容器 `pixel-photo-sync`**：**零 Syncthing、零手机端额外 App、零 NFS 跨机传输、零外部 ADB 桥接**。直接只读挂载群晖 Synology Photos 双账号照片目录，通过直通给群晖 VM 的 Pixel 1 USB 口，将 iPhone Live Photo（`HEIC/JPG + MOV`）、安卓原生 Motion Photo（如小米 `MVIMG_*.jpg` + UltraHDR GainMap）及普通照片/视频按**从新向老（`mtime DESC`）**顺序无损封装，并以 **5 GB 动态蓄水池 + 单账号粘滞轮次**持续推送至 Pixel 1 主/副两个 Profile 实现合法的 **Google Photos 无限原画质备份**；内置仅限内网的轻量 HTTP API（`:8765`）与一体化油猴脚本 [`tools/pixel-photo-sync.user.js`](tools/pixel-photo-sync.user.js)，在浏览器内一键完成**提取全库 → 自动跳过已备份 → 生成分批清理计划 → 待删复核相册 → 60 天回收站**（零文件拷来拷去）。

---

## 核心特性与安全红线

| 维度 | 实现与保证 |
|---|---|
| **群晖单机单容器** | 仅需 1 个容器 `pixel-photo-sync` 运行于 `192.0.2.10:/volume1/docker/pixel-photo-sync`；直接挂载本机 `/volume1/homes/*/Photos:ro`，零 NFS、零 Syncthing；可选内嵌仅限内网的轻量 HTTP API（`:8765`）对接油猴脚本。 |
| **Pixel 1 免 Root / 锁 BL / 物理熄屏** | USB 端口透传给群晖 VM，容器内通过 `/dev/bus/usb` 直连本机 ADB（密钥持久化于 `./data/adb-home/.android/adbkey`）；通过 `scrcpy` 同款 `SurfaceControl.setDisplayPowerMode(0)` 物理关闭 OLED 面板且不锁屏（待机/同步机身约 19–29°C）；清理权 100% 交给 Google Photos 原生「释放此设备的空间」及 `备份已完成` 门禁下的原生 `相机 → 从设备中删除`，**严禁 `rm` 或点「移至回收站」**。 |
| **双账号纯 USB-ADB + 全链路元数据保留** | 主 Profile（`alice`, User 0）直推 `/sdcard/DCIM/PixelSync_alice` + `touch -d @mtime` + `sha256sum`；副 Profile（`bob`, User 10）通过自研 3.7 KB 零依赖 DEX 助手 `MediaStoreIO` 绕过 Android 10 `content write` 的 `SecurityException`，免 Root 写入 `DCIM/PixelSync_bob` + `date_modified`/`datetaken` 保留 + `MediaScanner` 宽高方向补全 + `MediaStoreIO sha256` 校验。 |
| **Live Photo 真无损封装** | 固定 `PetrVys/MotionPhoto2@ff46699` 封装标准 `XMP-GCamera:MotionPhoto=1` + 关键帧时间戳迁移，原样保留 EXIF `DateTimeOriginal` / 时区 / GPS / 相机型号 / 音频轨与纳秒级 `atime`/`mtime`；**全视频段 + 移动后全文件 SHA-256 校验**。 |
| **5 GB 动态蓄水池 + 粘滞账号轮次** | 从新向老（`mtime DESC`）打包；池子目标 **`5 GB / 3000 文件`** + 手机剩余空间底线 `4 GB`；定时（默认 20 min）或空闲触发原生清理，**一旦腾出 `≥ 1 GB` 立即原地补齐到 `5 GB`**，无需等池子清空到 0；默认单账号连续运行 **`12 小时`**（`ACCOUNT_TURN_HOURS=12`，设 `0` 则单账号 100% 同步完再切）后自动排空切换，告别频繁跨用户 ping-pong；电池滞回温控 `42°C → 36°C`。 |
| **一键油猴闭环 + 多账号防串号** | 安装 [`tools/pixel-photo-sync.user.js`](tools/pixel-photo-sync.user.js) 后，自动识别当前 Google Photos 标签页邮箱（支持 `/u/0/`、`/u/1/`、`/u/2/`）并匹配群晖 `profiles.json`，所有 Google 账号共用单个 `API_TOKEN`（或内网免 Token）；浏览器内一键完成「提取→跳过已备份→分批清理」，**49/49 回归单测全部通过**。 |
| **凭据与隐私零泄露** | PIN 经 `adb shell -T` stdin 传入、子进程剥离 `pin_env`；日志 Filter+Formatter（含 traceback）、DB note 与告警全链路脱敏 PIN 与 `API_TOKEN`；PIN 连续失败 2 次自动熔断暂停账号。 |

---

## 单节点拓扑（群晖 `192.0.2.10`）

```mermaid
flowchart TD
    subgraph BROWSER["浏览器 · https://photos.google.com (/ 或 /u/N/)"]
        US["pixel-photo-sync.user.js (v2)\n自动识别邮箱 ↔ 本地账号\n提取全库 → 应用跳过 → 分批清理(相册/回收站/还原)"]
    end

    subgraph DSM["群晖本机 (192.0.2.10) · /volume1/docker/pixel-photo-sync (单容器)"]
        S1["/volume1/homes/alice/Photos (:ro 本机直读)"]
        S2["/volume1/homes/bob/Photos (:ro 本机直读)"]
        APP["pixel-photo-sync\n(Python + ExifTool + MotionPhoto2 + SQLite WAL + 本机 USB-ADB + LAN API :8765)"]
        ST["staging/{alice,bob}/\n(本机临时封包中转)"]
    end

    subgraph PIXEL["Pixel 1 (USB 端口透传至群晖 VM · 原厂锁 BL / 未 Root · OLED 物理熄屏)"]
        U0["主 Profile (User 0 · alice)\nDCIM/PixelSync_alice\nUSB-ADB 直推 + mtime + sha256sum"]
        U10["副 Profile (User 10 · bob)\nDCIM/PixelSync_bob\nMediaStoreIO + datetaken/mtime + sha256"]
    end

    US <-->|"GM.xmlHttpRequest (LAN :8765 + 共享 Token)"| APP
    S1 --> APP
    S2 --> APP
    APP --> ST
    ST -->|"直通 /dev/bus/usb adb push"| U0
    ST -->|"直通 /dev/bus/usb MediaStoreIO"| U10
    APP <-->|"直通 USB-ADB：切 Profile / PIN 解锁 / 物理熄屏 / 温控 / 原生释放空间"| PIXEL
```

---

## 文档导航

| 文档 | 内容说明 |
|---|---|
| **[首次接入与验收手册 (docs/SETUP_GUIDE.md)](docs/SETUP_GUIDE.md)** | 填写 PIN / `google_email` / `API_TOKEN`、群晖 VM 透传 Pixel 1 USB 口、`TEST_LIMIT=5` 双账号纯 ADB 验收、放开 5 GB 动态池子全量同步。 |
| **[云端跳过与分批清理指南 (docs/CLOUD_CLEANUP_GUIDE.md)](docs/CLOUD_CLEANUP_GUIDE.md)** | 安装一体化油猴脚本 `pixel-photo-sync.user.js`、配置内网 API 与共享 Token、在浏览器内按多账号一键完成「提取 → 自动跳过已备份 → 分批清理旧静态图/重复项（复核相册 → 60 天回收站 / 一键还原）」。 |
| **[日常运维与排错手册 (docs/OPERATIONS_AND_TROUBLESHOOTING.md)](docs/OPERATIONS_AND_TROUBLESHOOTING.md)** | `pixel-sync` 全量 CLI 速查、5 GB 池子与 `ACCOUNT_TURN_HOURS` 参数调优、告警处置、常见故障排错与单节点灾备 SOP。 |
| **[架构设计与安全模型 (docs/ARCHITECTURE_AND_SECURITY.md)](docs/ARCHITECTURE_AND_SECURITY.md)** | 单容器只读与隔离边界、5 GB 滑窗池与粘滞轮次状态机、Android 10 `MediaStoreIO` 与全链路元数据保留、LAN HTTP API 安全模型与 49 项回归测试清单。 |
| **[USB 端口透传说明 (deploy/PVE-VMID-USB-PASSTHROUGH.md)](deploy/PVE-VMID-USB-PASSTHROUGH.md)** | 将物理 USB 口热透传给群晖 VM <VMID> 的具体步骤与热插拔验证命令。 |

---

## 快速上手（在群晖 `192.0.2.10`）

```bash
ssh alice@192.0.2.10
cd /volume1/docker/pixel-photo-sync

# 1. 首次部署配置本地凭据（模板见 .env.example / .secrets.env.example / profiles.example.json）
cp -n .env.example .env
cp -n .secrets.env.example .secrets.env && chmod 600 .secrets.env
cp -n profiles.example.json profiles.json
# 编辑 .secrets.env 填入 PIN_ALICE / PIN_BOB / API_TOKEN，编辑 profiles.json 填入两账号 google_email

# 2. 构建并启动（默认 TEST_LIMIT=5 试跑保护，验收后改为 TEST_LIMIT=0 开启 5 GB 动态池子）
docker compose up -d --build

# 3. 跑全量回归单测（49/49）
docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -v

# 4. 查看双账号进度、5 GB 池子状态与 Pixel 1 电量温度空间
docker exec pixel-photo-sync pixel-sync status

# 5. 非破坏性抽样验证 MotionPhoto2 封装与 SHA-256 完整性
docker exec pixel-photo-sync pixel-sync test-mux --account alice --limit 3
```

---

## 目录结构

```text
pixel-photo-sync/
├── app/                         # 核心服务端源码（config/db/scanner/muxer_wrap/adb_ctrl/dispatcher/cloud_sync/api_server/notifier/cli）
│   └── assets/mediastore_io.jar # Android 10 多用户 MediaStore 写入/SHA-256 + scrcpy 物理熄屏 DEX 助手
├── tools/
│   ├── pixel-photo-sync.user.js # 一体化 Greasemonkey / Tampermonkey / Violentmonkey 油猴脚本 (v2)
│   ├── export_cloud_inventory.js# 独立 Console 只读导出脚本（兜底）
│   ├── apply_cloud_cleanup.js   # 独立 Console 安全清理脚本（兜底）
│   └── mediastore_io/           # MediaStoreIO.java 源码
├── tests/test_cloud_sync.py     # 49 项端到端与红队回归单测
├── deploy/                      # 群晖 VM USB 端口透传说明
├── docs/                        # 接入指南、云端清理、运维排错与安全架构文档
├── Dockerfile                   # 唯一主服务镜像（固定 MotionPhoto2@ff46699 + PyExifTool 0.5.6 + adb）
└── docker-compose.yml           # 群晖本机单容器编排
```

---

## 参考开源项目

- [rikardstorm/PixelVault](https://github.com/rikardstorm/PixelVault) — Pixel 1 免 Root USB-ADB 批次推片、温控与原生释放空间实战参考
- [PetrVys/MotionPhoto2](https://github.com/PetrVys/MotionPhoto2) — iPhone Live Photo 无损封装标准 Google Motion Photo 核心引擎（固定 commit `ff46699`）
- [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy) — 免 Root `SurfaceControl.setDisplayPowerMode(0)` 物理关闭 OLED 屏幕思路参考
- [xob0t/Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit) — 浏览器端 Google Photos 元数据过滤与回收站批量管理参考
- [nbarari/gphotos-storage-recovery](https://github.com/nbarari/gphotos-storage-recovery) — 占配额云端旧图经 Pixel 1 洗白回收配额思路参考
