# 架构设计与安全模型（群晖单容器纯 USB-ADB + 局域网 API 版）

---

## 1. 单容器隔离边界（`192.0.2.10`）

全部组件收敛在群晖本机 `/volume1/docker/pixel-photo-sync` 的**单个容器 `pixel-photo-sync`**，**零 Syncthing、零 NFS 导出/挂载、零跨机 ADB 桥接**：

| 挂载 / 网络边界 | 权限与用途 |
|---|---|
| `/volume1/homes/alice/Photos:/sources/alice:ro` | 只读挂载主账号群晖 Synology Photos 原片目录，物理禁止修改或删除任何原片。 |
| `/volume1/homes/bob/Photos:/sources/bob:ro` | 只读挂载副账号群晖 Synology Photos 原片目录，物理禁止修改或删除任何原片。 |
| `/dev/bus/usb:/dev/bus/usb` + `device_cgroup_rules: ["c 189:* rwm"]` | 直接访问透传给群晖 VM 的 Pixel 1 USB 口（无需全量 `privileged: true`），ADB 密钥持久化于 `./data/adb-home/.android/adbkey`。 |
| `./staging`、`./work`、`./data` | 仅容器内临时封包、SQLite WAL 状态库、云端清单/清理计划与脱敏日志使用，与只读源目录完全隔离。 |
| `http://0.0.0.0:8765`（可选，`API_ENABLED=true`） | 仅放行私网 RFC1918/回环 IP（`API_LAN_ONLY=true`）+ 共享 Bearer Token（常数时间校验），供浏览器油猴脚本免拷文件通讯；**不暴露任何 shell / NAS 写入 / PIN 接口**。 |

---

## 2. 状态机、5 GB 动态蓄水池与数据一致性保证

### 2.1 SQLite WAL 唯一事实源（`app/db.py`）
- **单活跃池子互斥**：引擎级部分唯一索引 `idx_batches_single_active ON batches((1)) WHERE status IN ('preparing','staged','pushing','on_device','stuck')`，同一时刻全机仅允许一个账号在机推片，杜绝跨账号并发撑爆 16GB/32GB 手机。
- **从新向老（`mtime DESC`）+ 防队头阻塞**：`select_pending_items` 按 `ORDER BY mtime DESC` 选批，并将设备可用空间硬预算 `hard_max_bytes` 下推至 SQL `WHERE (size + COALESCE(paired_video_size, 0)) <= ?`。
- **全链路活跃状态 CAS**：所有状态迁移均带 `EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN (...))` 校验；`update_batch` 禁止复活已终态批次，且结单前强制校验零残留 `staged`/`on_device` 项。

### 2.2 5 GB 滑窗蓄水池与单账号粘滞轮次（`app/dispatcher.py`）
- **动态维持 5 GB 池子**：活跃 `on_device` 池子在每次原生释放空间后，只要在机体积低于 `BATCH_MAX_BYTES`（默认 5 GB）达到 `POOL_REFILL_MIN_BYTES`（默认 1 GB）且仍在本账号轮次内，即原地封包并推送增量 `staged` 项补齐至 5 GB（重启崩溃恢复时若检测到 `on_device` 池子存在未推完的 `staged` 项，先补完推送再继续监控）。
- **单账号粘滞轮次**：`kv` 表持久化 `turn_account` 与 `turn_started_at`；默认 `ACCOUNT_TURN_HOURS=12`（或 `0` 表示 100% 同步完再切），轮次到期且另一账号有待传时停止补池、排空当前池子并切换账号；若当前账号受阻（PIN 错误/空间不足/残留拦截）自动清除粘滞标记，绝不饿死兄弟账号。
- **两阶段原子发布**：`stage_item(..., defer_publish=True)` 先落隐藏 `.*.tmp` → 校验全视频段 + 全文件 SHA-256 → 先提交 `db.mark_item_staged` → 再 `os.replace` 可见化，崩溃恢复优先补完发布再清孤立 `.tmp`。

### 2.3 双用户纯 USB-ADB、全链路元数据保留与原生安全清理
- **全链路元数据保留**：
  - 普通照片/视频逐字节拷贝 + SHA-256 校验；Live Photo 经 `MotionPhoto2` 无损封包保留完整 EXIF `DateTimeOriginal` / 时区 / GPS / 相机型号 / 方向，并以 `os.utime(..., ns=...)` 保留纳秒级 `atime`/`mtime`；
  - **User 0 (`alice`)**：推送至 `/sdcard/DCIM/PixelSync_alice/` → `touch -d @mtime` 还原 Linux 文件时间戳 → 50 文件/批 `sha256sum` 校验 → `MEDIA_SCANNER_SCAN_FILE --user 0`；
  - **User 10 (`bob`)**：通过自研 3.7 KB 零依赖 DEX 助手 `app/assets/mediastore_io.jar`（传入调用包名 `"com.android.shell"` 修复 Android 10 AOSP `Content.java` `SecurityException`）将字节流直接写入 MediaStore `is_pending=1` 句柄 → 绑定原始 `date_modified` 与 `datetaken`（毫秒）并发布 `is_pending=0` → `MEDIA_SCANNER_SCAN_FILE --user 10` 补全宽/高/方向 → 回写原始 `date_modified`（无 EXIF 媒体同步保留 `datetaken`）→ `MediaStoreIO sha256` 校验。
- **OLED 物理熄屏（零发热不锁屏）**：`MediaStoreIO display 0` 调用 `SurfaceControl.setDisplayPowerMode(token, 0)`（与 `scrcpy -S` 同原理），配合 `stay_on_while_plugged_in=7` 与无限息屏超时，保持物理黑屏且 `uiautomator` 全程可用。
- **双重原生安全清理 + 自适应静默结算**：
  1. 校验账号菜单中 `acc.google_email` 匹配后，优先点击原生 **「释放此设备的空间」**；
  2. Google Photos 8.4.0 对近 30 天内新入机照片会返回「没有可释放的空间」；仅当账号菜单已明确显示 **`备份已完成`** 且无进行中备份时，才回退进入原生 `合集 → 相机`（核验自动备份开关开启），按日期组点选并**仅点击溢流菜单的 `从设备中删除`**（Google Photos 仅对 100% 已上云项显示该项；严禁点击 `move_to_trash` / 移至回收站；若菜单无该项立即 Fail-Closed 停止）；
  3. 仅收到 `freed_ok` 后启动自适应静默结算（`FREEUP_SETTLE_TIMEOUT_SEC=600` 硬上限 + `FREEUP_SETTLE_QUIET_SEC=45` 静默收敛）：只要每 3 秒仍有文件被 Google Photos 删除就刷新 `freeup_executed_at` 与静默计时，连续 45 秒无新减少即清空授权令牌；窗口外任何文件消失一律拦截至 `stuck`。

---

## 3. 局域网 API（`app/api_server.py`）与油猴脚本安全模型

| 接口 | 安全门禁与职责 |
|---|---|
| `GET /api/v1/health` | 仅限私网 IP，返回服务健康与是否启用 Token 认证。 |
| `GET /api/v1/status` | 需通过 LAN + 共享 Token 校验；返回双账号进度、`google_email` 映射（供油猴脚本按当前标签页邮箱自动锁定账号）、5 GB 池子状态与 15s 缓存设备状态（绝不含 PIN）。 |
| `POST /api/v1/inventory` | 校验 `account ↔ google_email` 与 `profiles.json` 一致、7 天新鲜度与 `total == len(items)`，原子写入 `/data/cloud_inventory_<account>_latest.json` 并返回 `import-cloud` 预检/应用结果。 |
| `POST /api/v1/import-apply` | 校验 `account ↔ google_email`，对最新清单执行可逆 `skipped_cloud` 写入（绝不触碰 `staged`/`on_device` 行）。 |
| `POST /api/v1/plan-cleanup` | 校验 `account ↔ google_email`，生成四类安全清理计划并将完整 `plan` 直接回传油猴脚本，免除手工拷贝。 |

---

## 4. 凭据脱敏与 49 项自动化回归测试

- **凭据脱敏**：`.secrets.env` (`0600`) 中的 `PIN_*` 与 `API_TOKEN` 均由日志 Filter + Formatter（含 `exc_info` traceback）、DB `note` 与 Telegram 告警统一替换为 `[REDACTED_PIN]` / `[REDACTED_TOKEN]`；ADB 子进程剥离全部 `pin_env` 且 PIN 通过 `adb shell -T` stdin 输入；UI dump 仅落 `/data/local/tmp`、写盘前清除密码节点并在 `finally` 删除。
- **回归测试覆盖（`tests/test_cloud_sync.py`，49/49 通过）**：覆盖 10 轮红队修复的传输安全、SQLite CAS、两阶段发布、Android 10 MediaStore 多用户推片与元数据保留、从新向老 2–5 GB 凑批、滑窗蓄水池补池与粘滞轮次排空、活跃上传 TX 防误判 `stuck`、原生 `相机 → 从设备中删除` 门禁、以及局域网 API 认证与跨账号邮箱拦截。
