# 架构设计与安全模型（群晖单容器纯 USB-ADB 版）

---

## 1. 单容器隔离边界（`192.0.2.10`）

全部组件收敛在群晖本机 `/volume1/docker/pixel-photo-sync` 的**单个容器 `pixel-photo-sync`**，**零 Syncthing、零开放端口、零 NFS 导出/挂载、零跨机 ADB 桥接**：

| 挂载 / 设备边界 | 权限与用途 |
|---|---|
| `/volume1/homes/alice/Photos:/sources/alice:ro` | 只读挂载主账号群晖 Synology Photos 原片目录，物理禁止修改或删除任何原片。 |
| `/volume1/homes/bob/Photos:/sources/bob:ro` | 只读挂载副账号群晖 Synology Photos 原片目录，物理禁止修改或删除任何原片。 |
| `/dev/bus/usb:/dev/bus/usb` + `device_cgroup_rules: ["c 189:* rwm"]` | 直接访问透传给群晖 VM 的 Pixel 1 USB 口（无需全量 `privileged: true`），ADB 密钥持久化于 `./data/adb-home/.android/adbkey`。 |
| `./staging`、`./work`、`./data` | 仅容器内临时封包、SQLite WAL 状态库与脱敏日志使用，与只读源目录完全隔离。 |

---

## 2. 状态机与数据一致性保证

### 2.1 SQLite WAL 唯一事实源（`app/db.py`）
- **单活跃批次互斥**：引擎级部分唯一索引 `idx_batches_single_active ON batches((1)) WHERE status IN ('preparing','staged','pushing','on_device','stuck')`，从数据库层杜绝跨账号并发推片撑爆 16GB/32GB Pixel 1。
- **全链路活跃状态 CAS**：
  - `mark_item_staged`、`mark_item_failed`、`mark_batch_items_status`、`mark_batch_items_on_device_by_output`、`mark_items_backed_up_by_output` 均带 `EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN (...))` 活跃性校验与归属校验；
  - `update_batch` 禁止复活已终态（`completed`/`abandoned`）批次，且在 `status='completed'` 时引擎层拒绝仍有 `staged`/`on_device` 项的批次结单；
  - `abandon_batch` 支持幂等释放，防止竞态遗漏；`retry_failed` 排除活跃批次条目。
- **防队头阻塞**：`select_pending_items` 将设备可用空间硬预算 `hard_max_bytes` 直接下推至 SQL `WHERE (size + COALESCE(paired_video_size, 0)) <= ?`，避免超大老视频堵死后续小照片队列。

### 2.2 两阶段原子发布与崩溃恢复（`app/muxer_wrap.py` + `app/dispatcher.py`）
1. `stage_item(..., defer_publish=True)` 将封包/复制产物写入同文件系统下的隐藏临时文件 `.{final_name}.{pid}.{ns}.tmp`。
2. 封包校验通过（`MotionPhoto=1`、`DirectoryItemMime` 含 `image/* + video/*`、全视频段 SHA-256 + 移动后全文件 SHA-256 一致）后，先提交 `db.mark_item_staged(...)`。
3. 数据库提交成功后，再执行 `os.replace(tmp_path, final_path)` 原子可见化发布。
4. 若进程在步骤 2 与步骤 3 之间被强杀，重启后 `_recover_interrupted_preparing_batch` **先按 DB `staged` 行补完 `os.replace` 发布，再清理未被引用的孤立 `.*.tmp`**。

### 2.3 双用户纯 USB-ADB 投递与释放空间 Fail-Closed 闭环
- **主账号 `alice`（User 0 直通 USB-ADB）**：`.tmp_sync` 推送（超时自动清理残留）→ `stat` 字节核对 → `mv`（失败绝不删 `remote_final`）→ 50 文件/批 `sha256sum` 校验（失败返回 `None` 拒放行）→ 双重媒体库注册。
- **副账号 `bob`（User 10 免 Root Android 10 MediaStore ContentProvider）**：
  1. 原生 USB 高速 `adb push` 至 `/data/local/tmp/.pixel_sync_xfer_<pid>.tmp` 并校验 `stat -c %s`；
  2. `content insert --user 10` 向 `images/media` 或 `video/media` 插入 `relative_path=DCIM/PixelSync_bob/` + `is_pending=1` 独占占位行（Google Photos 在发布前不可见）；
  3. 手机本地闪存内执行 `content write --user 10 --uri <uri>/<id> < <tmp>`（100% 二进制无损、零 PTY 换行污染）；
  4. `content update --user 10 --uri <uri>/<id> --bind is_pending:i:0` 原子发布并触发系统扫描，并在 `finally` 立即清理 `/data/local/tmp`；
  5. 手机端执行 `content read --user 10 --uri <uri>/<id> | sha256sum` 做全文件 SHA-256 校验（失败返回 `None` 拒放行）；
  6. 监控与释放核对通过 `content query --user 10` Fail-Closed 查已发布行（任何 `Permission Denial` / 异常返回 `None` 拒放行）。
- **原生释放空间授权窗**：
  - 点击头像后校验 `acc.google_email`（已配置时）出现在账号菜单内；确认与清理循环每轮复核当前前台 Android user ID；
  - 仅收到 UI 完成标志 `freed_ok`（不含 `freed_timeout`）时写入 `freeup_executed_at`；
  - 在同一次调用内以有界 deadline 轮询吸收本地/MediaStore 删除并增量标记 `backed_up`，结束后立即清空 `freeup_executed_at=None`；
  - 窗口外任何文件消失一律拦截至 `stuck` 并发告警，绝不 Fail-Open 误标已备份。

---

## 3. 凭据保护与隐私脱敏链路

| 凭据 | 存储方式 | 运行期隔离与脱敏 |
|---|---|---|
| `PIN_ALICE` / `PIN_BOB` | `/volume1/docker/pixel-photo-sync/.secrets.env` (`0600`)，`.gitignore` 排除 | `adb` 子进程 `_base_env()` 剥离所有 `pin_env` 与空 `ADB_SERVER_SOCKET`；输入 PIN 走 `adb shell -T` stdin（无 `argv` 暴露、无 PTY 回显、返回值清空，且本机 USB 直连零网络明文传输）；日志 Filter + Formatter（含 `exc_info` traceback）、DB `note` 与告警统一替换为 `[REDACTED_PIN]`；锁屏 UI dump 仅落私有 `/data/local/tmp`、写盘前清除 `password="true"`/PIN 节点并在 `finally` 删除设备文件。 |

---

## 4. 10 轮异构红队批判性校验（`/critical-review`）与单测覆盖

通过异构双模型（`oracle-glm` + `oracle-deepseek`）10 轮冷上下文背靠背红队审阅与实证反核查，累计闭环修复全部确认 P0 及高价值 P1，并全部沉淀为容器内 **42 项自动化回归单测**（`tests/test_cloud_sync.py`）：

- **传输与认证安全**：PIN 超时/traceback 脱敏、`adb shell -T` stdin + env 剥离、空 `ADB_SERVER_SOCKET` 自动剥离、Android 10 MediaStore 多用户免 Root 写入/SHA-256 校验与查询异常 Fail-Closed、UI dump 先删旧文件 + 写盘前清除密码节点、锁屏焦点正验证与 `deviceLocked=true` 兼容。
- **状态机与防误删**：引擎级单活跃批次唯一索引、全链路 SQLite 活跃状态与归属 CAS、`hard_max_bytes` SQL 下推防队头阻塞、两阶段原子发布 + 崩溃先发布后清 tmp 恢复、有界释放空间授权窗与窗口外消失拦截、Free up space 账号邮箱与每轮前台用户核验。
- **扫描与云端清理**：源目录空挂载 Fail-Closed、`scanner` 缺失自愈/安静目录孤儿 MOV 释放/活跃图 defer/小米 `MVIMG` 保级、全视频段 SHA-256 校验、云端清单 7 天新鲜度与账号邮箱三层绑定、全格式连拍隔离、全库（含非自有）`dedupKey` 互斥与 `reclaim_quota_dup` 上传顺序保护。
