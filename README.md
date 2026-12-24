# pixel-photo-sync

> **免 Root、原厂锁 Bootloader 初代 Google Pixel（Pixel 1）双账号无损 Live Photo 自动备份流水线（群晖单容器纯 USB-ADB 版）**

全部服务收敛为群晖本机（`192.0.2.10:/volume1/docker/pixel-photo-sync`）的**单个 Docker 容器 `pixel-photo-sync`**：**零 Syncthing、零手机端额外 App、零 NFS 跨机传输、零外部 ADB 桥接**。直接只读挂载群晖 Synology Photos 双账号照片目录，通过直通给群晖 VM 的 Pixel 1 USB 口，将 iPhone Live Photo（`HEIC/JPG + MOV`）、安卓原生 Motion Photo（如小米 `MVIMG_*.jpg` + UltraHDR GainMap）及普通照片/视频无损封装、按批限流推送至 Pixel 1 的主/副两个 Profile，实现合法的 **Google Photos 无限原画质备份**；并提供半手动云端旧照跳过、旧静态图替换为动态图与早期重复照片清理（仅移入 60 天回收站，连拍零误删）。

---

## 核心特性与安全红线

| 维度 | 实现与保证 |
|---|---|
| **群晖单机单容器** | 仅需 1 个容器 `pixel-photo-sync` 运行于 `192.0.2.10:/volume1/docker/pixel-photo-sync`；直接挂载本机 `/volume1/homes/*/Photos:ro`，零 NFS、零 Syncthing、零开放端口。 |
| **Pixel 1 免 Root / 锁 BL** | USB 端口透传给群晖 VM，容器内通过 `/dev/bus/usb` 直连本机 ADB（密钥持久化于 `./data/adb-home/.android/adbkey`）；清理权 100% 交给 Google Photos 原生「释放空间」，**严禁 `rm` 或按时间盲删手机照片**。 |
| **双账号纯 USB-ADB 投递** | 主 Profile（`alice`, User 0）直推 `/sdcard/DCIM/PixelSync_alice` + 手机端 `sha256sum` 校验；副 Profile（`bob`, User 10）通过 Android 10 原生 **MediaStore ContentProvider**（`adb push /data/local/tmp` → `content insert --user 10 is_pending=1` → 机内 `content write` → `is_pending=0` 发布 → `content read \| sha256sum` 校验）免 Root 写入 `DCIM/PixelSync_bob`，**Pixel 1 上无需安装任何第三方同步 App**。 |
| **Live Photo 真无损封装** | 固定 `PetrVys/MotionPhoto2@ff46699` 封装标准 `XMP-GCamera:MotionPhoto=1` + 关键帧时间戳迁移，保留原拍摄时间/GPS/音频轨；**全视频段 + 移动后全文件 SHA-256 校验**。 |
| **凭据与隐私零泄露** | PIN 经 `adb shell -T` stdin 传入、子进程剥离 `pin_env`（不进 `argv`/`environ`/回显）；日志 Filter+Formatter（含 traceback）、DB note 与告警全链路脱敏；PIN 连续失败 2 次自动熔断暂停账号。 |
| **Fail-Closed 与防撑爆** | 单批上限 `2GB / 200 文件` + 手机剩余空间底线 `4GB` + 电池滞回温控 `42°C → 36°C`；SQLite 引擎级单活跃批次唯一索引 + 全链路活跃状态 CAS；容器内 **42/42 回归单测全部通过**。 |

---

## 单节点拓扑（群晖 `192.0.2.10`）

```mermaid
flowchart TD
    subgraph DSM["群晖本机 (192.0.2.10) · /volume1/docker/pixel-photo-sync (单容器)"]
        S1["/volume1/homes/alice/Photos (:ro 本机直读)"]
        S2["/volume1/homes/bob/Photos (:ro 本机直读)"]
        APP["pixel-photo-sync\n(Python + ExifTool + MotionPhoto2 + SQLite WAL + 本机 USB-ADB)"]
        ST["staging/{alice,bob}/\n(本机临时封包中转)"]
    end

    subgraph PIXEL["Pixel 1 (USB 端口透传至群晖 VM · 原厂锁 BL / 未 Root · 零第三方 App)"]
        U0["主 Profile (User 0 · alice)\nDCIM/PixelSync_alice\nUSB-ADB 直推 + sha256sum"]
        U10["副 Profile (User 10 · bob)\nDCIM/PixelSync_bob\nAndroid 10 MediaStore ContentProvider + sha256sum"]
    end

    S1 --> APP
    S2 --> APP
    APP --> ST
    ST -->|"直通 /dev/bus/usb adb push + sha256sum"| U0
    ST -->|"直通 /dev/bus/usb adb content --user 10 + sha256sum"| U10
    APP <-->|"直通 USB-ADB：切 Profile / PIN 解锁 / 温控 / 流量监控 / 原生释放空间"| PIXEL
```

---

## 文档导航

| 文档 | 内容说明 |
|---|---|
| **[首次接入与验收手册 (docs/SETUP_GUIDE.md)](docs/SETUP_GUIDE.md)** | 填写 PIN / `google_email`、群晖 VM 透传 Pixel 1 USB 口、核对副用户 ID、`TEST_LIMIT=5` 双账号纯 ADB 闭环验收、放开全量轮转。 |
| **[云端跳过与清理指南 (docs/CLOUD_CLEANUP_GUIDE.md)](docs/CLOUD_CLEANUP_GUIDE.md)** | 浏览器导出全库只读清单、全量推送前自动跳过已有 Live Photo（`import-cloud`）、推送后旧静态图替换为动态图 + 早期重复去重（`plan-cleanup` → `album` 目视复核 → 60 天回收站 `trash` / 一键 `restore`）。 |
| **[日常运维与排错手册 (docs/OPERATIONS_AND_TROUBLESHOOTING.md)](docs/OPERATIONS_AND_TROUBLESHOOTING.md)** | `pixel-sync` 全量 CLI 速查、告警处置、常见故障排错（USB 透传掉线、PIN 熔断、Photos UI 改版、批次 `stuck`/`abandon-batch`）、灾备恢复 SOP。 |
| **[架构设计与安全模型 (docs/ARCHITECTURE_AND_SECURITY.md)](docs/ARCHITECTURE_AND_SECURITY.md)** | 单容器只读与隔离边界、SQLite 状态机与 CAS 不变量、两阶段原子发布、Android 10 MediaStore 多用户免 Root 投递、凭据脱敏链路与 42 项回归测试清单。 |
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
# 编辑 .secrets.env 填入 PIN_ALICE / PIN_BOB，编辑 profiles.json 填入两账号 google_email

# 2. 构建并启动（默认 TEST_LIMIT=5 试跑保护，验收前绝不推全量）
docker compose up -d --build

# 3. 跑全量回归单测（42/42）
docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -v

# 4. 查看双账号进度与 Pixel 1 电量温度空间
docker exec pixel-photo-sync pixel-sync status

# 5. 非破坏性抽样验证 MotionPhoto2 封装与 SHA-256 完整性
docker exec pixel-photo-sync pixel-sync test-mux --account alice --limit 3
```

---

## 目录结构

```text
pixel-photo-sync/
├── app/                         # 核心服务端源码（config/db/scanner/muxer_wrap/adb_ctrl/dispatcher/cloud_sync/notifier/cli）
├── tools/                       # 浏览器端半手动工具（export_cloud_inventory.js / apply_cloud_cleanup.js）
├── tests/test_cloud_sync.py     # 42 项端到端与红队回归单测
├── deploy/                      # 群晖 VM USB 端口透传说明
├── docs/                        # 接入指南、云端清理、运维排错与安全架构文档
├── Dockerfile                   # 唯一主服务镜像（固定 MotionPhoto2@ff46699 + PyExifTool 0.5.6 + adb）
└── docker-compose.yml           # 群晖本机单容器编排
```

---

## 参考开源项目

- [rikardstorm/PixelVault](https://github.com/rikardstorm/PixelVault) — Pixel 1 免 Root USB-ADB 批次推片、温控与原生释放空间实战参考
- [PetrVys/MotionPhoto2](https://github.com/PetrVys/MotionPhoto2) — iPhone Live Photo 无损封装标准 Google Motion Photo 核心引擎（固定 commit `ff46699`）
- [xob0t/Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit) — 浏览器端 Google Photos 元数据过滤与回收站批量管理参考
- [nbarari/gphotos-storage-recovery](https://github.com/nbarari/gphotos-storage-recovery) — 占配额云端旧图经 Pixel 1 洗白回收配额思路参考
