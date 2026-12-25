# 架构设计与安全模型

---

## 1. 单容器隔离边界

全部服务端能力运行在群晖本机 `/volume1/docker/pixel-photo-sync` 的单个 `pixel-photo-sync` 容器内：

| 挂载 / 接口 | 权限与职责 |
|---|---|
| `/volume1/homes/alice/Photos:/sources/alice:ro` | 主账号群晖 Synology Photos 原片只读挂载 |
| `/volume1/homes/bob/Photos:/sources/bob:ro` | 副账号群晖 Synology Photos 原片只读挂载 |
| `/dev/bus/usb:/dev/bus/usb` + `device_cgroup_rules: ["c 189:* rwm"]` | 直连透传至群晖 VM 的 Pixel 1 USB 设备（不启用 `privileged: true`），ADB 密钥持久化于 `./data/adb-home/.android/adbkey` |
| `./staging`、`./work`、`./data` | 容器内临时封包、SQLite WAL 状态库、云端清单与脱敏 UI 快照 |
| `http://0.0.0.0:8765`（`API_ENABLED=true`） | 仅放行私网 RFC1918/回环 IP（`API_LAN_ONLY=true`）+ 共享 Bearer Token 校验，供油猴脚本通讯，不暴露 shell/NAS 写入/PIN 能力 |

---

## 2. 状态机与 5 GB 滑窗蓄水池

### 2.1 SQLite WAL 唯一事实源（`app/db.py`）
- **单活跃池子约束**：通过引擎级部分唯一索引 `idx_batches_single_active ON batches((1)) WHERE status IN ('preparing','staged','pushing','on_device','stuck')` 保证同一时刻全机仅有一个活跃推片池子，避免跨账号并发撑爆 16GB/32GB 手机存储。
- **从新向老与防队头阻塞**：`select_pending_items` 按 `ORDER BY mtime DESC` 选批，并将设备可用空间预算 `hard_max_bytes` 直接下推至 SQL `WHERE` 条件，防止超大视频阻塞后续小文件。
- **活跃状态 CAS**：`mark_item_staged`、`mark_item_failed`、`mark_batch_items_on_device_by_output`、`mark_items_backed_up_by_output` 均带批次活跃性校验；`update_batch` 拒绝复活终态批次，并在结单前校验零残留 `staged`/`on_device` 项。

### 2.2 滑窗补池与粘滞轮次（`app/dispatcher.py`）
- **动态补齐**：活跃 `on_device` 池子只要在机体积低于 `BATCH_MAX_BYTES`（默认 5 GB）达到 `POOL_REFILL_MIN_BYTES`（默认 1 GB）且未进入排空态，即原地封包并推送增量文件补齐至 5 GB。若补池过程意外中断，重启恢复会先完成残留 `staged` 项推送再继续监控。
- **粘滞轮次**：`kv` 表记录 `turn_account` 与 `turn_started_at`。在 `ACCOUNT_TURN_HOURS`（默认 12 小时，`0` 表示传完才切）内持续服务同一账号；到期且另一账号有待传时停止补池、排空当前池子并切换。遇到 PIN 错误、空间不足或残留拦截时自动清空粘滞状态，防止饿死兄弟账号。
- **两阶段原子发布**：`stage_item(..., defer_publish=True)` 先写隐藏 `.*.tmp` → 校验全视频段与全文件 SHA-256 → 先提交数据库 `staged` → 再 `os.replace` 可见化，重启恢复优先补完发布再清孤立临时文件。

---

## 3. 双用户免 Root 投递、元数据保留与原生清理

- **全链路元数据保留**：
  - 普通照片/视频逐字节拷贝 + SHA-256 校验；Live Photo 经 `MotionPhoto2` 无损封装保留 EXIF `DateTimeOriginal`、时区、GPS、设备型号与方向，并以 `os.utime(..., ns=...)` 保持纳秒级 `atime`/`mtime`。
  - **User 0 (`alice`)**：推送至 `/sdcard/DCIM/PixelSync_alice/` 后用 `touch -d @mtime` 还原 Linux 文件时间戳，50 文件/批校验 `sha256sum`，再发 `MEDIA_SCANNER_SCAN_FILE --user 0`。
  - **User 10 (`bob`)**：内置 3.7 KB 零依赖 DEX 助手 `app/assets/mediastore_io.jar`（源码见 `tools/mediastore_io/MediaStoreIO.java`），显式传入 `"com.android.shell"` 修复 Android 10 AOSP `content write` 的 `SecurityException`，将字节流写入 MediaStore `is_pending=1` 句柄并绑定原始 `date_modified` 与 `datetaken`（毫秒）；发布 `is_pending=0` 后触发 `MEDIA_SCANNER_SCAN_FILE --user 10` 补全宽/高/方向，再回写原始 `date_modified`（无 EXIF 文件同步保留 `datetaken`），最后由 `MediaStoreIO sha256` 校验完整性。
- **物理熄屏**：`MediaStoreIO display 0` 调用 `SurfaceControl.setDisplayPowerMode(token, 0)`，在不锁屏的前提下物理关闭 OLED 屏幕（`uiautomator` 照常运行）。
- **原生安全清理与自适应静默结算**：
  1. 校验 Google Photos 账号菜单中 `acc.google_email` 匹配后，优先点击原生「释放此设备的空间」；
  2. 当 Google Photos 跳过近 30 天内新入机照片返回「没有可释放的空间」时，仅当账号菜单明确显示 `备份已完成` 且无活跃备份，才进入原生 `合集 → 相机`（核验自动备份开关开启），按日期组点选并只点击溢流菜单的 `从设备中删除`（未上云项不会出现该菜单项，缺失即 Fail-Closed 停止；绝不点击 `move_to_trash`）；
  3. 仅收到 `freed_ok` 后进入自适应结算（`FREEUP_SETTLE_TIMEOUT_SEC=600` 硬上限 + `FREEUP_SETTLE_QUIET_SEC=45` 静默退出）：只要每 3 秒仍有文件减少就滚动刷新 `freeup_executed_at` 与静默计时，连续 45 秒无新减少即清空授权令牌；授权窗外任何文件消失一律拦截至 `stuck`。

---

## 4. 局域网 API（`app/api_server.py`）与凭据保护

| 接口 | 说明 |
|---|---|
| `GET /api/v1/health` | 仅限私网 IP，返回服务存活与鉴权模式 |
| `GET /api/v1/status` | 返回双账号进度、`google_email` 映射、5 GB 池子状态与 15 秒缓存设备状态（不含 PIN） |
| `POST /api/v1/inventory` | 校验 `account ↔ google_email`、7 天新鲜度与 `total == len(items)`，原子保存清单并返回 `import-cloud` 结果 |
| `POST /api/v1/import-apply` | 校验邮箱映射，对最新清单写入可逆 `skipped_cloud` 标记 |
| `POST /api/v1/plan-cleanup` | 校验邮箱映射，生成清理计划并将完整 `plan` JSON 回传油猴脚本 |

- **凭据脱敏**：`.secrets.env` (`0600`) 中的 `PIN_*` 与 `API_TOKEN` 经日志 Filter + Formatter（含 traceback）、DB `note` 与告警全链路替换为 `[REDACTED_PIN]` / `[REDACTED_TOKEN]`；ADB 子进程剥离全部 `pin_env` 且 PIN 通过 `adb shell -T` stdin 输入；UI dump 仅落 `/data/local/tmp`，写盘前清洗密码节点并在 `finally` 删除。
- **回归测试**：`tests/test_cloud_sync.py` 共 **49 项**自动化单测，覆盖传输安全、SQLite CAS、两阶段发布、Android 10 MediaStore 多用户投递与元数据保留、从新向老 5 GB 滑窗蓄水池与粘滞轮次、原生 `相机 → 从设备中删除` 门禁以及 LAN API 鉴权与跨账号拦截。
