# pixel-photo-sync

把群晖 Synology Photos 里的 iPhone Live Photo、小米动态照片及普通照片/视频，经 USB 直连推送到一台**未 Root、原厂锁 Bootloader 的初代 Pixel（Pixel 1）**，实现双账号自动无损备份至 Google Photos 无限原画质空间。

全部服务端逻辑收敛在群晖本机的单个 Docker 容器 `pixel-photo-sync` 中，手机端不需要安装任何额外同步 App；配套提供一体化浏览器油猴脚本 [`tools/pixel-photo-sync.user.js`](tools/pixel-photo-sync.user.js)，在 Google Photos 网页端一键完成「提取全库清单 → 跳过云端已有完好原片 → 分批清理旧静态副本与重复项」。

---

## 工作方式

```mermaid
flowchart LR
    subgraph NAS["群晖本机 · pixel-photo-sync 单容器"]
        SRC["Synology Photos 目录<br/>(:ro 只读挂载)"]
        CORE["调度器 + MotionPhoto2<br/>SQLite WAL · LAN API :8765"]
        STG["staging/ 临时封包"]
    end

    subgraph PHONE["Pixel 1 (USB 直通 · 原厂未 Root · 物理熄屏)"]
        U0["User 0 (主账号)<br/>DCIM/PixelSync_alice"]
        U10["User 10 (副账号)<br/>DCIM/PixelSync_bob"]
    end

    subgraph WEB["Chrome · photos.google.com (/ 或 /u/N/)"]
        US["pixel-photo-sync.user.js<br/>自动识别邮箱 ↔ 本地账号"]
    end

    SRC --> CORE --> STG
    STG -->|"USB-ADB + SHA-256"| U0
    STG -->|"MediaStoreIO + SHA-256"| U10
    CORE <-->|"切用户 / 解锁 / 物理熄屏 / 原生清理"| PHONE
    US <-->|"GM.xmlHttpRequest (LAN :8765)"| CORE
```

### 主要能力

- **原片只读与元数据完整保留**：群晖源目录以 `:ro` 只读挂载；普通照片/视频按字节原样拷贝 + SHA-256 校验，iPhone Live Photo 通过固定版本 `MotionPhoto2@ff46699` 无损封装为标准 Google Motion Photo（保留原始 EXIF 拍摄时间、时区、GPS、设备型号、音频轨与纳秒级 `atime`/`mtime`），推送到 Pixel 1 后同步还原文件系统时间戳与 Android MediaStore `date_modified`/`datetaken`/分辨率方向。
- **5 GB 动态蓄水池 + 单账号粘滞轮次**：按拍摄时间从新向老（`mtime DESC`）推片；手机在机池子默认维持 **5 GB**（同时保留 ≥ 4 GB 手机剩余空间）。每 20 分钟或上传空闲时自动调用 Google Photos 原生清理，只要腾出 ≥ 1 GB 空间就立即原地补齐到 5 GB；默认单账号连续运行 **12 小时**（可设为 `0` 表示单账号全部传完再切）后自动排空并切换另一账号，减少跨用户切换开销。
- **双用户免 Root 投递与物理熄屏**：主用户（User 0）直推 `/sdcard/DCIM/`；副用户（User 10）通过内置的 3.7 KB DEX 助手 `MediaStoreIO` 经 Android 10 原生 MediaStore ContentProvider 写入并校验 SHA-256。运行期采用 `scrcpy` 同款 `SurfaceControl.setDisplayPowerMode(0)` 物理关闭 OLED 面板且保持解锁，降低屏幕发热并维持电池温控保护（`42°C → 36°C` 滞回）。
- **云端原生清理闭环**：优先触发 Google Photos 原生「释放此设备的空间」；当系统跳过近 30 天内新入机照片时，在确认账号菜单显示「备份已完成」的前提下，回退调用原生 `合集 → 相机 → 从设备中删除`（仅对已上云文件生效，不触碰回收站）。
- **油猴一键免拷文件**：[`tools/pixel-photo-sync.user.js`](tools/pixel-photo-sync.user.js) 自动读取当前标签页登录邮箱与 `/u/N/` 前缀，匹配群晖 `profiles.json` 账号并直连 `:8765` 局域网 API，省去手工拷贝 JSON 文件。

---

## 目录结构

```text
pixel-photo-sync/
├── README.md
├── Dockerfile                          # 单容器镜像（Python 3.12 + ExifTool + MotionPhoto2 + adb）
├── docker-compose.yml                  # 群晖本机单容器编排（host 网络 + USB 设备直通）
├── .env.example                        # 同步节奏、5 GB 池子与 LAN API 配置模板
├── .secrets.env.example                # 锁屏 PIN 与共享 API_TOKEN 模板（实盘文件不入 Git）
├── profiles.example.json               # 多账号目录与 Google 邮箱映射模板（实盘文件不入 Git）
├── app/
│   ├── config.py                       # 环境变量与 profiles.json 加载校验
│   ├── db.py                           # SQLite WAL 状态机与单活跃池子互斥索引
│   ├── scanner.py                      # 源目录增量扫描、Live Photo 配对与小米动态图识别
│   ├── muxer_wrap.py                   # MotionPhoto2 封装、SHA-256 与纳秒时间戳保留
│   ├── adb_ctrl.py                     # USB-ADB、多用户切换/解锁、MediaStoreIO、物理熄屏与原生清理
│   ├── dispatcher.py                   # 5 GB 滑窗蓄水池调度、粘滞轮次与温控守护
│   ├── cloud_sync.py                   # 云端清单匹配跳过与四类安全清理计划生成
│   ├── api_server.py                   # 局域网 HTTP API (:8765)，对接浏览器油猴脚本
│   ├── notifier.py                     # Telegram Forum Topic 告警通知
│   ├── cli.py                          # `pixel-sync` 命令行入口
│   └── assets/mediastore_io.jar        # Android 10 副用户 MediaStore 读写与物理熄屏 DEX 助手
├── tools/
│   ├── pixel-photo-sync.user.js        # 一体化油猴脚本（Tampermonkey / Violentmonkey / Greasemonkey）
│   ├── console/                        # 独立 DevTools Console 脚本（离线兜底）
│   │   ├── export_cloud_inventory.js
│   │   └── apply_cloud_cleanup.js
│   └── mediastore_io/
│       └── MediaStoreIO.java           # mediastore_io.jar 源码
├── tests/
│   └── test_cloud_sync.py              # 49 项自动化回归单测
└── docs/
    ├── SETUP_GUIDE.md                  # 首次部署、USB 授权与试跑验收
    ├── CLOUD_CLEANUP_GUIDE.md          # 油猴脚本安装、自动跳过旧照与分批清理指南
    ├── OPERATIONS_AND_TROUBLESHOOTING.md # CLI 速查、参数调优与排错手册
    ├── ARCHITECTURE_AND_SECURITY.md    # 架构细节、状态机与安全模型
    └── USB_PASSTHROUGH.md              # PVE 群晖虚拟机物理 USB 端口透传指南
```

---

## 快速开始

以下在群晖宿主机（如 `/volume1/docker/pixel-photo-sync`）执行：

```bash
# 1. 复制配置模板并填写实盘参数
cp -n .env.example .env
cp -n .secrets.env.example .secrets.env && chmod 600 .secrets.env
cp -n profiles.example.json profiles.json
# 编辑 .secrets.env 填入 PIN_ALICE / PIN_BOB / API_TOKEN
# 编辑 profiles.json 填入各账号的 google_email 与 profile_label

# 2. 构建并启动（默认 TEST_LIMIT=5 试跑保护）
docker compose up -d --build

# 3. 运行测试与查看状态
docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -q
docker exec pixel-photo-sync pixel-sync status
```

首次接入完整步骤见 [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)；油猴脚本安装与云端跳过/清理见 [docs/CLOUD_CLEANUP_GUIDE.md](docs/CLOUD_CLEANUP_GUIDE.md)。

---

## 文档导航

- [首次接入与验收手册](docs/SETUP_GUIDE.md) — 填写凭据、透传 USB、双账号小批量验收及切入 5 GB 全量同步
- [云端跳过与分批清理指南](docs/CLOUD_CLEANUP_GUIDE.md) — 安装油猴脚本、多账号自动识别、跳过已备份原片与分批清理旧静态图/重复项
- [日常运维与排错手册](docs/OPERATIONS_AND_TROUBLESHOOTING.md) — CLI 速查、参数调优、告警说明与常见故障处理
- [架构设计与安全模型](docs/ARCHITECTURE_AND_SECURITY.md) — 隔离边界、5 GB 滑窗池状态机、MediaStoreIO 原理与 LAN API 鉴权
- [PVE 群晖虚拟机 USB 透传指南](docs/USB_PASSTHROUGH.md) — 物理 USB 口热透传与设备核验

---

## 参考项目

- [rikardstorm/PixelVault](https://github.com/rikardstorm/PixelVault) — Pixel 1 免 Root USB-ADB 推片与原生释放空间思路
- [PetrVys/MotionPhoto2](https://github.com/PetrVys/MotionPhoto2) — iPhone Live Photo 无损封装核心引擎（固定 commit `ff46699`）
- [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy) — 免 Root `SurfaceControl.setDisplayPowerMode(0)` 物理关闭 OLED 屏幕实现参考
- [xob0t/Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit) — 浏览器端 Google Photos 元数据检索与回收站批量管理参考
- [nbarari/gphotos-storage-recovery](https://github.com/nbarari/gphotos-storage-recovery) — 占配额云端旧照洗白回收空间思路
