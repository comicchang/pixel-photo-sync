# 架构设计与安全模型（群晖本机单节点版）

---

## 1. 单节点隔离边界（`192.0.2.10`）

全部组件收敛在群晖本机 `/volume1/docker/pixel-photo-sync`，**无 NFS 导出/挂载、无跨机 ADB 桥接**：

| 组件 | 挂载与权限边界 |
|---|---|
| **`pixel-photo-sync` 容器** | 以 `:ro` 只读挂载本机 `/volume1/homes/alice/Photos` 与 `/volume1/homes/bob/Photos`；通过 `/dev/bus/usb:/dev/bus/usb` + `device_cgroup_rules: ["c 189:* rwm"]` 直接访问透传给群晖 VM 的 Pixel 1 USB 口（无需全量 `privileged: true`），ADB 密钥持久化于 `./data/adb-home/.android/adbkey`。 |
| **`pixel-syncthing` 容器** | 物理上**仅挂载 `./staging/bob`**，无法触及群晖照片源目录与 `alice` 中转目录；监听独立端口 **HTTPS WebUI `:8385` / 数据传输 `:22001` / 本地发现 `:21028`**，与群晖本机原生 Syncthing（`:8384` / `:22000`）完全隔离零冲突。 |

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
1. `stage_item(..., defer_publish=True)` 将封包/复制产物写入同文件系统下被 `.stignore` 忽略的隐藏临时文件 `.{final_name}.{pid}.{ns}.tmp`。
2. 封包校验通过（`MotionPhoto=1`、`DirectoryItemMime` 含 `image/* + video/*`、全视频段 SHA-256 + 移动后全文件 SHA-256 一致）后，先提交 `db.mark_item_staged(...)`。
3. 数据库提交成功后，再执行 `os.replace(tmp_path, final_path)` 原子可见化发布。
4. 若进程在步骤 2 与步骤 3 之间被强杀，重启后 `_recover_interrupted_preparing_batch` **先按 DB `staged` 行补完 `os.replace` 发布，再清理未被引用的孤立 `.*.tmp`**，彻底消除 Syncthing 孤儿文件死锁或产物误删。

### 2.3 双通道投递与释放空间 Fail-Closed 闭环
- **主账号 `alice`（直通 USB-ADB）**：`.tmp_sync` 推送（超时自动清理残留）→ `stat` 字节核对 → `mv`（失败绝不删 `remote_final`）→ 50 文件/批 `sha256sum` 校验（失败返回 `None` 拒放行）→ 双重媒体库注册。
- **副账号 `bob`（独立 Syncthing `:8385`/`:22001`）**：`trigger_scan` 必须返回成功 + 逐文件调用 `/rest/db/file?folder=...&file=...` 验证每个批次文件本地已索引、非删除、非无效且与 `global.version` 一致 + 所有已配对 peer `completion >= 99.9%` 且 `needItems == 0 && needBytes == 0`。
- **原生释放空间授权窗**：
  - 点击头像后校验 `acc.google_email`（已配置时）出现在账号菜单内；确认与清理循环每轮复核当前前台 Android user ID；
  - 仅收到 UI 完成标志 `freed_ok`（不含 `freed_timeout`）时写入 `freeup_executed_at`；
  - 在同一次调用内以 deadline 轮询（Syncthing 默认 180s / ADB 30s）吸收反向删除传播并增量标记 `backed_up`，结束后立即清空 `freeup_executed_at=None`；
  - 窗口外任何文件消失一律拦截至 `stuck` 并发告警，绝不 Fail-Open 误标已备份。

---

## 3. 凭据保护与隐私脱敏链路

| 凭据 | 存储方式 | 运行期隔离与脱敏 |
|---|---|---|
| `PIN_ALICE` / `PIN_BOB` | `/volume1/docker/pixel-photo-sync/.secrets.env` (`0600`)，`.gitignore` 排除 | `adb` 子进程 `_base_env()` 剥离所有 `pin_env`；输入 PIN 走 `adb shell -T` stdin（无 `argv` 暴露、无 PTY 回显、返回值清空，且本机 USB 直连零网络明文传输）；日志 Filter + Formatter（含 `exc_info` traceback）、DB `note` 与告警统一替换为 `[REDACTED_PIN]`；锁屏 UI dump 仅落私有 `/data/local/tmp`、写盘前清除 `password="true"`/PIN 节点并在 `finally` 删除设备文件。 |
| Syncthing API Key & GUI 密码 | `syncthing-config/config.xml`（`tls="true"` + bcrypt）；明文存于容器外 `.syncthing-gui-creds` (`0600`) | WebUI 无凭据返回 `401`；客户端仅对回环地址允许自签 TLS，非回环强制标准证书校验且禁止明文 HTTP；日志与告警脱敏器同步读取并屏蔽密钥。 |

---

## 4. 10 轮异构红队批判性校验（`/critical-review`）加固摘要

通过异构双模型（`oracle-glm` + `oracle-deepseek`）10 轮冷上下文背靠背红队审阅与主机实证反核查，累计闭环修复全部确认 P0 及高价值 P1，并全部沉淀为容器内 **41 项自动化回归单测**（`tests/test_cloud_sync.py`）：

- **Rounds 1–3**：PIN 超时异常脱敏、Syncthing WebUI bcrypt 认证与无条件 vanish 守卫、`freeup_executed_at` 释放门控、源目录断挂检查、安卓全格式连拍 stem 保留、副用户 `resolve-activity` 精确拉起、云端清理 RPC fail-closed 与全局 keeper `dedupKey` 互斥。
- **Rounds 4–6**：UI dump 先删旧文件防陈旧复用、有界授权窗口、`scanner` 缺失自愈/孤儿 MOV 释放/小米 `MVIMG` 保级、Syncthing 启用 HTTPS 并物理隔离仅挂 `./staging/bob`、全视频段 SHA-256 校验（真实 NAS 样本实测通过）、锁屏焦点正验证、Handler 级日志脱敏、7 天清单新鲜度与原画质统一守卫。
- **Rounds 7–10**：Syncthing 180s 有界结算防慢传播死锁、全链路 SQLite 活跃批次与归属 CAS、`hard_max_bytes` SQL 下推、两阶段原子发布 + 崩溃先发布后清 tmp 恢复、逐文件 `/rest/db/file` 索引验证、PIN 走 `adb shell -T` stdin + 环境剥离、Free up space 邮箱与每轮用户核验、安静目录孤儿 MOV 释放与活跃图 defer、Android 10 `deviceLocked=true` 兼容、以及 `reclaim_quota_dup` 上传顺序保护。
