# pixel-photo-sync

> **免 Root、原厂锁 Bootloader 初代 Google Pixel（Pixel 1）双账号无损 Live Photo 自动备份流水线**

将群晖 Synology Photos 中多个账号的 iPhone Live Photo（`HEIC/JPG + MOV`）、安卓原生 Motion Photo（如小米 `MVIMG_*.jpg` + UltraHDR GainMap）及普通照片/视频，以**三层只读挂载、真无损 Motion Photo 封装、按批限流防撑爆、双 Profile 隔离轮转、零盲删原生释放空间**的方式持续推送至初代 Pixel 1，实现合法的 **Google Photos 无限原画质备份**；并提供半手动云端旧照跳过、静态图替换为动态图与早期重复照片清理（仅移入 60 天回收站，连拍零误删）。

---

## 核心特性与安全红线

| 维度 | 实现与保证 |
|---|---|
| **Pixel 1 免 Root / 锁 BL** | 保持原厂系统与 Play 保护机制认证；全部清理仅通过 UIAutomator 触发 Google Photos 原生「释放空间（Free up space）」，**严禁 `rm` 或按时间盲删手机照片**。 |
| **群晖原片三层只读** | NAS NFS 导出 `ro` + 宿主 `fstab` `ro` + Docker 卷 `:ro`；永不改删源片，永不把源目录直连手机。 |
| **Live Photo 真无损封装** | 固定 `PetrVys/MotionPhoto2@ff46699` 封装标准 `XMP-GCamera:MotionPhoto=1` + 关键帧时间戳迁移，保留原拍摄时间/GPS/音频轨；**全视频段 + 跨文件系统移动后全文件 SHA-256 校验**。 |
| **双账号物理隔离** | 主 Profile（`alice`, User 0）走 PVE USB-ADB 直推 + 手机端 `sha256sum`；副 Profile（`bob`, User 10）走独立 `pixel-syncthing`（物理仅挂载 `./staging/bob`）+ 逐文件 `/rest/db/file` 校验，绕过 Android 10 免 Root 副用户写隔离。 |
| **凭据与隐私零泄露** | PIN 经 `adb shell -T` stdin 传入、子进程剥离 `pin_env`（不进 `argv`/`environ`/回显）；日志 Filter+Formatter（含 traceback）、DB note 与 Telegram 全链路脱敏；Syncthing WebUI 强制 **HTTPS + bcrypt**；PIN 连续失败 2 次自动熔断暂停账号。 |
| **Fail-Closed 与防撑爆** | 单批上限 `2GB / 200 文件` + 手机剩余空间底线 `4GB` + 电池滞回温控 `42°C → 36°C`；SQLite 引擎级单活跃批次唯一索引 + 全链路活跃状态 CAS；容器内 **41/41 回归单测全部通过**。 |

---

## 总体拓扑

```mermaid
flowchart TD
    subgraph NAS["群晖 VM <VMID> (192.0.2.10) · NFS ro 导出"]
        S1["/volume1/homes/alice/Photos"]
        S2["/volume1/homes/bob/Photos"]
    end

    subgraph DOCKER["Docker 主机 CT 200 (192.0.2.20) · /root/pixel-photo-sync"]
        M1["/mnt/synology-photos (ro)"]
        M2["/mnt/synology-photos-bob (ro)"]
        APP["pixel-photo-sync\n(Python + ExifTool + MotionPhoto2 + SQLite WAL)"]
        ST1["staging/alice/"]
        ST2["staging/bob/"]
        SYNC["pixel-syncthing (HTTPS :8384)\n仅物理挂载 staging/bob"]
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

## 文档导航

| 文档 | 内容说明 |
|---|---|
| **[首次接入与验收手册 (docs/SETUP_GUIDE.md)](docs/SETUP_GUIDE.md)** | 填写 PIN / `google_email`、Pixel 1 插 PVE USB 授权、核对副用户 ID、配对 Syncthing-Fork、`TEST_LIMIT=5` 双账号闭环验收、放开全量轮转的逐屏操作指南。 |
| **[云端跳过与清理指南 (docs/CLOUD_CLEANUP_GUIDE.md)](docs/CLOUD_CLEANUP_GUIDE.md)** | 浏览器导出全库只读清单、全量推送前自动跳过已有 Live Photo（`import-cloud`）、推送后旧静态图替换为动态图 + 早期重复去重（`plan-cleanup` → `album` 目视复核 → 60 天回收站 `trash` / 一键 `restore`）。 |
| **[日常运维与排错手册 (docs/OPERATIONS_AND_TROUBLESHOOTING.md)](docs/OPERATIONS_AND_TROUBLESHOOTING.md)** | `pixel-sync` 全量 CLI 速查、Telegram Topic 7 告警含义与处置、常见故障排错（ADB 掉线、PIN 熔断、Syncthing 滞留、Photos UI 改版、批次卡死与 `abandon-batch`）、三节点重建 SOP。 |
| **[架构设计与安全模型 (docs/ARCHITECTURE_AND_SECURITY.md)](docs/ARCHITECTURE_AND_SECURITY.md)** | 三节点边界、SQLite 状态机与 CAS 不变量、两阶段原子发布、凭据脱敏链路、10 轮异构红队加固摘要与 41 项回归测试覆盖说明。 |

---

## 快速上手（在 `192.0.2.20:/root/pixel-photo-sync`）

```bash
# 1. 准备本地凭据与配置（首次部署；模板见 .env.example / .secrets.env.example / profiles.example.json）
cp -n .env.example .env
cp -n .secrets.env.example .secrets.env && chmod 600 .secrets.env
cp -n profiles.example.json profiles.json
# 编辑 .secrets.env 填入 PIN_ALICE / PIN_BOB，编辑 profiles.json 填入两账号 google_email

# 2. 构建并启动（默认 TEST_LIMIT=5 试跑保护，验收前绝不推全量）
docker compose up -d --build

# 3. 跑全量回归单测（41/41）
docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -v

# 4. 查看双账号进度、Syncthing、Pixel 1 电量温度空间
docker exec pixel-photo-sync pixel-sync status

# 5. 非破坏性抽样验证 MotionPhoto2 封装与 SHA-256 完整性
docker exec pixel-photo-sync pixel-sync test-mux --account alice --limit 3
```

---

## 目录结构

```text
pixel-photo-sync/
├── app/                         # 核心服务端源码
│   ├── config.py                # 环境变量与 profiles.json 强校验加载
│   ├── db.py                    # SQLite WAL 进度库、单活跃批唯一索引与全链路 CAS
│   ├── scanner.py               # 只读源目录增量扫描、Live Photo 配对与原生 MVIMG 识别
│   ├── muxer_wrap.py            # MotionPhoto2 无损封包、全视频段与跨 FS 移动 SHA-256 校验
│   ├── adb_ctrl.py              # USB-ADB 传输、stdin 无回显 PIN 解锁、多用户切换与原生释放空间
│   ├── syncthing_client.py      # Syncthing HTTPS REST 客户端与逐文件 /rest/db/file 索引校验
│   ├── dispatcher.py            # 双账号公平轮转调度、两阶段发布、温控与有界结算状态机
│   ├── cloud_sync.py            # 云端清单导入跳过、旧静态替换动态与连拍安全去重规划
│   ├── notifier.py              # Telegram Topic 7 脱敏告警与冷却去重
│   └── cli.py                   # `pixel-sync` 运维命令行入口
├── tools/                       # 浏览器端半手动脚本（零常驻登录态）
│   ├── export_cloud_inventory.js
│   └── apply_cloud_cleanup.js
├── tests/
│   └── test_cloud_sync.py       # 41 项端到端与红队回归单测
├── deploy/                      # 三节点宿主机配置清单（群晖 NFS / PVE systemd / docker-host fstab）
├── docs/                        # 接入指南、云端清理、运维排错与安全架构文档
├── Dockerfile                   # 主服务镜像（固定 MotionPhoto2@ff46699 + PyExifTool 0.5.6）
├── Dockerfile.syncthing         # 伴生 Syncthing 镜像（物理仅挂载 ./staging/bob）
└── docker-compose.yml           # 服务编排
```

---

## 参考开源项目

- [rikardstorm/PixelVault](https://github.com/rikardstorm/PixelVault) — Pixel 1 免 Root USB-ADB 批次推片、温控与原生释放空间实战参考
- [PetrVys/MotionPhoto2](https://github.com/PetrVys/MotionPhoto2) — iPhone Live Photo 无损封装标准 Google Motion Photo 核心引擎（固定 commit `ff46699`）
- [xob0t/Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit) — 浏览器端 Google Photos 元数据过滤与回收站批量管理参考
- [nbarari/gphotos-storage-recovery](https://github.com/nbarari/gphotos-storage-recovery) — 占配额云端旧图经 Pixel 1 洗白回收配额思路参考
