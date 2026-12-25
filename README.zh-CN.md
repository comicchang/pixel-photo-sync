<div align="center">

![Pixel Photo Sync 视觉横幅](docs/assets/pixel-photo-sync-banner.png)

# Pixel Photo Sync

**面向初代 Pixel（保持原厂未 Root / 锁 Bootloader）的无人值守多账号照片桥接流水线：群晖原片只读挂载、iPhone Live Photo 无损封包、5 GB 动态滑窗蓄水池与引导式云端去重。**

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0%20(Source--Available)-38bdf8.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](Dockerfile)
[![Docker](https://img.shields.io/badge/Docker-单容器%20·%20非特权运行-0ea5e9.svg)](docker-compose.yml)
[![Pixel 1](https://img.shields.io/badge/Pixel%201-原厂未Root%20·%20锁BL-10b981.svg)](docs/ARCHITECTURE_AND_SECURITY.md)

[English](README.md) | **简体中文**

</div>

---

## 为什么做这个项目？

用初代 Pixel（Pixel 1 / Pixel XL）配合家庭 NAS（如 Synology Photos）做双账号家庭图库原画质备份时，往往会撞上五个顽疾：

1. **iPhone Live Photo 在 Android 上会“散架”**：直接同步成对的 `HEIC/JPG + MOV` 会被拆成一张静态图加一段短视频。本项目基于固定版本的 `MotionPhoto2` 无损封包为标准单文件 **Google Motion Photo**，完整保留原声、EXIF 拍摄时间、时区、GPS 与纳秒级文件时间戳。
2. **绝不为了自动化去解锁/Root 手机**：解锁 Bootloader / Root 会破坏原厂设备认证并增加风控风险。本项目全程保持 Pixel 1 **原厂未 Root、锁 Bootloader**。
3. **16GB / 32GB 存储极易撑爆**：本项目采用 **5 GB 动态滑窗蓄水池**（按拍摄时间从新向老 `mtime DESC` 推送），完全依赖 Google Photos **原生释放空间**确认已上云后再释放本地副本；每腾出 ≥ 1 GB 自动原地补齐到 5 GB，单账号粘滞轮次默认 12 小时后平稳切换。
4. **Android 10 副用户免 Root 写入限制**：AOSP `content write` 在 Android 10 上写入副用户（`uid != 0`）会触发 `SecurityException`。项目内置可复现构建的 3.7 KB 零依赖 DEX 助手（[`MediaStoreIO.java`](tools/mediastore_io/MediaStoreIO.java)），显式传入 `com.android.shell` 完成双用户免 Root 写片、SHA-256 校验与 `date_modified` / `datetaken` 元数据还原。
5. **历史静态旧图替换与配额回收**：配套 **极简两步浏览器油猴脚本** 直连容器内网 API（`:8765`），自动识别多账号 `/u/N/` 映射，一键扫描云端库并跳过已完好原片，先生成 **人工复核相册** 再移入 **60 天回收站**（全程不在服务端保存 Cookie，支持一键撤销还原）。

---

## 系统架构全景

![Pixel Photo Sync 端到端架构图](docs/assets/architecture-overview.svg)

---

## 5 GB 动态滑窗蓄水池与安全包络

![5 GB 滑窗生命周期与合成安全基线](docs/assets/pool-lifecycle-and-profile.svg)

> *上图曲线基于默认参数生成的合成说明基线（Synthetic Profile），用于展示 5 GB 滑窗与 42°C/36°C 温控滞回逻辑，非真实生产遥测数据。*

---

## 核心特性一览

| 模块 | 能力说明 | 硬安全护栏 |
|---|---|---|
| **NAS 原片扫描** | 按 `mtime DESC` 从新向老扫描 Synology Photos，过滤 `@eaDir` / `#recycle`，120s 稳定性防拆包 | 强制 **`:ro` 只读挂载**，永不修改、移动或删除 NAS 原片 |
| **无损 Live 封包** | 按同目录同名与 Apple `ContentIdentifier` 配对封装 Google Motion Photo，保留全部 EXIF 与时间戳 | 两阶段原子发布（隐藏 `.*.tmp` → SHA-256 → DB 提交 → `os.replace`） |
| **双用户免 Root 投递** | User 0（`adb push` + `touch -d` + `sha256sum`）与 User 10（`MediaStoreIO` DEX + `is_pending` + `datetaken`） | **原厂锁 BL / 零 Root**，容器不启用 `privileged: true`（仅放行 `c 189:* rwm`） |
| **物理熄屏与温控** | `SurfaceControl.setDisplayPowerMode(0)` 物理关闭 OLED 面板且不锁屏，`42°C` 暂停 / `36°C` 恢复 | `MIN_DEVICE_FREE_MB=4096` 空间底线 + SQLite 单活跃池唯一索引 + 异常清空拦截 |
| **原生释放空间** | 优先 Google Photos 原生「释放空间」，必要时回退原生「相机 → 从设备中删除」+ 45s 自适应静默结算 | 绝不触碰手机端删除云端按钮，未上云文件绝不丢失本地副本 |
| **两步油猴脚本 v2** | ① 一键扫描同步（跳过已有原片 + 算出待清理项）→ ② 生成复核相册 → 移入 60 天回收站 / 一键还原 | 零服务端 Cookie；双重校验 `account ↔ google_email`；RFC1918 私网拦截 + Bearer Token |

---

## 3 分钟零硬件离线快速验证

无需 NAS、无需接 Pixel 1、无需任何真实凭据，克隆仓库后一条命令即可离线跑完全部 50+ 项核心单测、脱敏免疫护栏、二进制白名单、JS 语法校验与文档死链检查：

```bash
git clone https://github.com/comicchang/pixel-photo-sync.git
cd pixel-photo-sync
make check
```

---

## 生产部署速览（群晖 / Linux + 直通 USB-ADB）

```bash
# 1. 从模板生成本机配置（全部已加入 .gitignore，严禁提交入库）
cp -n .env.example .env
cp -n .secrets.env.example .secrets.env && chmod 600 .secrets.env
cp -n profiles.example.json profiles.json

# 2. 按需编辑 docker-compose.yml（:ro 源目录）、profiles.json（多账号与邮箱）及 .secrets.env（PIN 与共享 API_TOKEN）

# 3. 启动单容器（默认 TEST_LIMIT=5 小批量试跑保护）
docker compose up -d --build

# 4. 检查手机多用户权限与同步进度
docker exec pixel-photo-sync pixel-sync inspect-profiles
docker exec pixel-photo-sync pixel-sync status
```

### 浏览器油猴脚本一键安装（支持自动检查更新）

安装 **Tampermonkey**、**Violentmonkey** 或 **Greasemonkey 4+** 后，直接点击或打开下方直链即可一键安装（直连 `raw.githubusercontent.com`，无 302 跳转、自动检测更新）：

- **一键安装**：[![安装油猴脚本](https://img.shields.io/badge/%E4%B8%80%E9%94%AE%E5%AE%89%E8%A3%85%E6%B2%B9%E7%8C%B4%E8%84%9A%E6%9C%AC-v2.1.4%20(Raw)-10b981.svg)](https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js)
- **Raw 直链**：`https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js`

> **国内构建镜像加速（可选）**：`Dockerfile` 默认走官方 Debian / PyPI 源；如需切换清华源，可在构建时追加 `--build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`。

---

## 仓库目录与文档导航

```text
pixel-photo-sync/
├── app/                     # 调度器、SQLite WAL 状态库、MotionPhoto2 封装、ADB/MediaStore 驱动与局域网 API
│   └── assets/              # 可复现构建的 3.7 KB MediaStoreIO DEX 助手（源码位于 tools/mediastore_io/）
├── tools/
│   ├── pixel-photo-sync.user.js   # 两步极简油猴脚本（支持 Tampermonkey / Violentmonkey / Greasemonkey 4+）
│   ├── console/                   # 离线控制台兜底脚本
│   └── mediastore_io/             # MediaStoreIO.java 源码与可复现构建文档
├── tests/                   # 离线回归单测 + 脱敏/二进制/文档链接守卫测试
├── docs/                    # 接入验收、USB 透传、云端清理、日常运维与安全模型手册
├── Dockerfile               # Python 3.12 slim + adb + exiftool + 固定版本 MotionPhoto2
├── docker-compose.yml       # 单容器非特权编排（源目录强制 :ro）
└── Makefile                 # 离线自检、单测、语法校验与文档检查入口
```

| 文档 | 内容 |
|---|---|
| [首次接入与验收手册](docs/SETUP_GUIDE.md) | 配置文件准备、Pixel 1 设置、ADB 授权、`TEST_LIMIT=5` 真机验收与切入 5 GB 全量同步 |
| [PVE 群晖 USB 透传指南](docs/USB_PASSTHROUGH.md) | 将 Pixel 1 物理 USB 端口稳定透传至群晖虚拟机 |
| [云端跳过与分批清理指南](docs/CLOUD_CLEANUP_GUIDE.md) | 油猴脚本安装、多账号自动绑定、复核相册与 60 天回收站操作 |
| [日常运维与故障排错手册](docs/OPERATIONS_AND_TROUBLESHOOTING.md) | CLI 速查、`.env` 调优参数、常见告警处置与灾备重建 |
| [架构设计与安全模型](docs/ARCHITECTURE_AND_SECURITY.md) | 单容器隔离边界、SQLite CAS、MediaStoreIO 实现细节与凭据脱敏机制 |
| [MediaStoreIO 可复现构建说明](tools/mediastore_io/README.md) | 从 `MediaStoreIO.java` 重新编译 `app/assets/mediastore_io.jar` 的完整步骤 |
| [安全策略](SECURITY.md) · [贡献指南](CONTRIBUTING.md) · [路线图](ROADMAP.md) · [变更记录](CHANGELOG.md) | 安全响应、协作规范与版本演进 |

---

## 免责声明与开源许可

- **独立项目免责声明**：本项目为个人家庭数据归档与自托管自动化工具，**与 Google LLC、Apple Inc. 及 Synology Inc. 无任何隶属、背书或赞助关系**。使用者应自行遵守所在地法律法规、设备保修政策及所涉第三方服务的使用条款。
- **许可协议**：本项目采用 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`）。请注意该协议属于 **源码可用（Source-Available）协议**（非 OSI 认证的传统 MIT），对 [`LICENSE`](LICENSE) 第 2 条所列排除方之外的所有个人与组织授予与 MIT 等同的使用、修改与分发权利。第三方组件归属详见 [`NOTICE`](NOTICE)。

<details>
<summary>为什么 2026 年了还在折腾一台 2016 年的手机？</summary>

> 当初买 Pixel 1 时以为只是台吃灰备用机，接上群晖后才发现它是全家最敬业的 7×24 小时照片搬运工——唯一诉求：**USB 线插紧点，电池别超 42°C**。

</details>
