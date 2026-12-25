# 日常运维与故障排错手册（群晖单容器纯 USB-ADB 版）

---

## 1. CLI 速查（在群晖 `192.0.2.10` 执行）

| 场景 | 命令 |
|---|---|
| 查看双账号进度 / 5 GB 池子与轮次 / Pixel 1 电量温度空间 | `docker exec pixel-photo-sync pixel-sync status` |
| 探测 Pixel 1 多用户 / Work Profile 与 MediaStore 权限 | `docker exec pixel-photo-sync pixel-sync inspect-profiles` |
| 立即触发增量扫描 / 全库强制重扫 EXIF | `docker exec pixel-photo-sync pixel-sync scan [--account alice] [--force]` |
| 实时查看调度与 API 日志 | `docker logs -f --tail 100 pixel-photo-sync` |
| 查看失败/缺失项 | `docker exec pixel-photo-sync pixel-sync failed [--account alice] [--limit 50]` |
| 重试非活跃批次的失败项 | `docker exec pixel-photo-sync pixel-sync retry-failed [--account alice]` |
| 暂停 / 恢复单账号或全局调度 | `docker exec pixel-photo-sync pixel-sync pause [--account bob]` / `resume [--account bob]` |
| 安全中止卡死/异常批次并将未备份项归还 `pending` | `docker exec pixel-photo-sync pixel-sync abandon-batch --batch-id <BATCH_ID> [--reason ...]` |
| 单独触发某账号原生释放空间联调 | `docker exec pixel-photo-sync pixel-sync freeup-now --account alice [--force]` |
| 非破坏性抽样验证封装与 EXIF/mtime 保留 | `docker exec pixel-photo-sync pixel-sync test-mux --account alice --limit 3` |
| 撤销云端跳过标记（回退 `skipped_cloud → pending`） | `docker exec pixel-photo-sync pixel-sync unskip-cloud [--account alice]` |
| 运行全部 49 项回归单测 | `docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -v` |
| 核查局域网 API 健康状态 | `curl -s http://192.0.2.10:8765/api/v1/health` |
| 核查群晖本机直通 USB 与 ADB 状态 | `lsusb \| grep -i google` / `docker exec pixel-photo-sync adb devices -l` |

---

## 2. 5 GB 动态蓄水池与轮次调优（`.env`）

编辑 `/volume1/docker/pixel-photo-sync/.env` 后执行 `docker compose up -d` 立即生效（无需重建镜像）：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `BATCH_MAX_BYTES` | `5368709120` (5 GB) | 手机在机动态蓄水池目标上限（始终受 `手机剩余空间 - MIN_DEVICE_FREE_MB` 动态钳位）。 |
| `BATCH_MAX_FILES` | `3000` | 单池子最大文件数上限，避免小图过早截断。 |
| `POOL_REFILL_MIN_BYTES` | `1073741824` (1 GB) | 滑窗补池水位：池子腾出 `≥ 1 GB` 时立刻原地补齐到 `5 GB`；设 `0` 可退回传统「清空到 0 再推下一批」模式。 |
| `ACCOUNT_TURN_HOURS` | `12` | 单账号粘滞轮次小时数（跑满 12 小时且另一账号有待传时自动排空切换）；设 **`0`** 表示「当前账号 100% 同步完再切下一个」。 |
| `MIN_DEVICE_FREE_MB` | `4096` (4 GB) | Pixel 1 最低剩余空间保护底线。 |
| `PERIODIC_FREEUP_SEC` | `1200` (20 分钟) | 定时触发原生清理的间隔秒数。 |
| `FREEUP_SETTLE_TIMEOUT_SEC` | `600` (10 分钟) | `freed_ok` 后等待 MediaStore 异步删文件结算的硬上限。 |
| `FREEUP_SETTLE_QUIET_SEC` | `45` (45 秒) | 自适应静默收敛：只要每 3 秒还有文件在减少就持续刷新计时，连续 45 秒无新减少即刻完成结算。 |
| `MAX_STUCK_FREEUP_ATTEMPTS` | `12` | 连续空闲且未释放多少次才报 `stuck`（活跃上传 TX 期间的 `nothing_to_free_up` 不计次）。 |
| `API_ENABLED` / `API_PORT` / `API_LAN_ONLY` | `true` / `8765` / `true` | 油猴脚本直连的内网 API 开关、端口与仅放行私网 IP 开关（共享 `API_TOKEN` 配在 `.secrets.env`）。 |

---

## 3. Telegram Topic 7 告警含义与处置速查

| 告警关键词 | 原因 | 处置方式 |
|---|---|---|
| `PIN 熔断暂停` | 某账号连续 2 次锁屏 PIN 校验失败，已自动暂停防触发系统锁定 | 检查 `.secrets.env` 中 `PIN_*`，修正后 `docker compose restart pixel-photo-sync` 再 `pixel-sync resume --account <acc>` |
| `检测到设备已接入 USB...授权 ADB` | Pixel 1 显示 `unauthorized` | 解锁手机勾选「一律允许使用这台计算机进行调试」并确认 |
| `源目录异常` | 照片源目录不可达或为空，已 Fail-Closed 拒绝打包且未误标缺失 | 检查 `/volume1/homes/*/Photos` 权限与挂载状态 |
| `异常清空拦截` (`wipe_guard`) | 非 `freed_ok` 授权窗口内文件消失（疑似手动误删或超长删尾） | 核对手机与云端；如确认已备份或需重传，执行 `pixel-sync abandon-batch --batch-id <ID>` |
| `批次滞留提醒` (`stuck`) | 空闲态连续多次原生清理仍有未清项 | 查看 `data/logs/ui_dump_<account>.xml` 定位界面卡点；确认 `相机` 备份开关开启 |
| `电池温度达到 42.0°C` | 触发滞回温控，已 `force-stop` Photos 并熄屏降温 | 降至 `≤36.0°C` 自动恢复，无需人工干预 |
| `批次结单含失败项` | 批次中有单文件封包/源缺失异常 | 运行 `pixel-sync failed --account <acc>` 查看原因，修复后 `pixel-sync retry-failed --account <acc>` |

---

## 4. 常见故障排错 SOP

### 4.1 油猴脚本提示无法连接群晖 API (`http://192.0.2.10:8765`)
1. 在群晖确认接口存活：`curl -s http://192.0.2.10:8765/api/v1/health`。
2. 确认浏览器在家庭内网（`API_LAN_ONLY=true` 仅放行私网 IP），且 Tampermonkey/Violentmonkey 弹出的 `@connect 192.0.2.10` 权限已点「始终允许」。
3. 若报 `401 Invalid or missing API token`，点击油猴面板右上角 `⚙️` 核对 `.secrets.env` 中的共享 `API_TOKEN`。

### 4.2 Pixel 1 显示 `not_found` 或 USB-ADB 断连
1. 群晖检查：`lsusb | grep -i google` 与 `docker exec pixel-photo-sync adb devices -l`。
2. 若容器内 `adb` 卡住：`docker exec pixel-photo-sync adb kill-server && docker exec pixel-photo-sync adb devices -l`。

### 4.3 Google Photos 更新导致原生释放空间 UI 变化
1. 查看已自动脱敏的 UI 快照：`cat /volume1/docker/pixel-photo-sync/data/logs/ui_dump_<account>.xml`。
2. 对照 `app/adb_ctrl.py` 的 `trigger_native_free_up_space` 与 `_native_delete_from_device_in_camera` 更新控件选择器后 `docker compose up -d --build`。

---

## 5. 单节点灾备重建 SOP

1. 确保群晖 DSM 已安装 **Container Manager** 并已将 Pixel 1 USB 口透传给群晖 VM。
2. 克隆私有仓至 `/volume1/docker/pixel-photo-sync`：
   ```bash
   git clone git@github.com:comicchang/pixel-photo-sync.git /volume1/docker/pixel-photo-sync
   ```
3. 补齐 `.env`、`.secrets.env`（`chmod 600`）与 `profiles.json`，执行 `docker compose up -d --build` 即可一键恢复。
