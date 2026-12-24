# 日常运维与故障排错手册

---

## 1. CLI 速查（在 `192.0.2.20` 执行）

| 场景 | 命令 |
|---|---|
| 查看双账号进度 / Syncthing / Pixel 1 电量温度空间 | `docker exec pixel-photo-sync pixel-sync status` |
| 探测 Pixel 1 多用户 / Work Profile 与目录权限 | `docker exec pixel-photo-sync pixel-sync inspect-profiles` |
| 立即触发增量扫描 / 全库强制重扫 EXIF | `docker exec pixel-photo-sync pixel-sync scan [--account alice] [--force]` |
| 实时查看调度日志 | `docker logs -f --tail 100 pixel-photo-sync` |
| 查看失败/缺失项 | `docker exec pixel-photo-sync pixel-sync failed [--account alice] [--limit 50]` |
| 重试非活跃批次的失败项 | `docker exec pixel-photo-sync pixel-sync retry-failed [--account alice]` |
| 暂停 / 恢复单账号或全局调度 | `docker exec pixel-photo-sync pixel-sync pause [--account bob]` / `resume [--account bob]` |
| 安全中止卡死/异常批次并将未备份项归还 `pending` | `docker exec pixel-photo-sync pixel-sync abandon-batch --batch-id <BATCH_ID> [--reason ...]` |
| 单独触发某账号原生释放空间联调 | `docker exec pixel-photo-sync pixel-sync freeup-now --account alice [--force]` |
| 重置某账号试跑完成标记 | `docker exec pixel-photo-sync pixel-sync reset-test --account alice` |
| 非破坏性抽样验证封装与 SHA-256 | `docker exec pixel-photo-sync pixel-sync test-mux --account alice --limit 3` |
| 导入云端清单（预览 / 应用跳过 / 撤销跳过） | `docker exec pixel-photo-sync pixel-sync import-cloud --account alice --file /data/cloud_inventory_alice.json [--apply]` / `unskip-cloud` |
| 生成云端旧静态替换 + 去重清理计划 | `docker exec pixel-photo-sync pixel-sync plan-cleanup --account alice --file /data/cloud_inventory_alice.json` |
| 运行全部 41 项回归单测 | `docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -v` |
| 核查 PVE 宿主机 ADB 服务（在 `192.0.2.30`） | `systemctl status pixel-adb-server pixel-adb-bridge` |

---

## 2. Telegram Topic 7 告警含义与处置速查

所有告警经 `http://192.0.2.20:8877/v1/send` 发送至 **Forum Topic `7`（基础设施与运维）**，且全链路自动脱敏 PIN 与 Syncthing 密钥。

| 告警关键词 | 原因 | 处置方式 |
|---|---|---|
| `PIN 熔断暂停` | 某账号连续 2 次锁屏 PIN 校验失败，已自动暂停防触发 Android 锁屏惩罚 | 检查 `docker-host:/root/pixel-photo-sync/.secrets.env` 中对应 `PIN_*`，修正后 `docker compose restart pixel-photo-sync`，再执行 `pixel-sync resume --account <acc>` |
| `检测到设备已接入 USB...授权 ADB` | Pixel 1 显示 `unauthorized` | 解锁手机勾选「一律允许使用这台计算机进行调试」并确认 |
| `源目录挂载异常` / `NFS 打包中途断挂` | 群晖 NFS 断挂或目录为空，程序已 Fail-Closed 拒绝打包且**未误标缺失** | 在 `docker-host` 检查 `mount \| grep synology-photos` 与群晖状态，必要时 `mount -a` |
| `异常清空拦截` (`wipe_guard`) | 非 `freed_ok` 授权窗口内发生文件消失（疑似误删或 Syncthing 反向清空），程序已置 `stuck` 拒绝误标已备份 | 核对手机与 Google Photos 云端；若确认已备份或需重传，执行 `pixel-sync abandon-batch --batch-id <ID>` |
| `批次滞留提醒` (`stuck`) | 经 6 次原生释放空间仍有文件未清（常见原因：`PixelSync_*` 备份开关未开、网络异常或 Photos UI 改版） | 查看 `data/logs/ui_dump_<account>.xml` 定位界面卡点；确认设备文件夹备份开关已开 |
| `电池温度达到 42.0°C` | 触发滞回温控，已 `force-stop` Photos 并熄屏降温 | 无需人工干预，降至 `≤36.0°C` 自动恢复；如频繁触发请改善 Pixel 1 散热或改用小电流充电头 |
| `Syncthing 传输滞留` / `待配对 Syncthing` | 副 Profile 的 Syncthing-Fork 未连上或目录未配对 | 检查副 Profile Syncthing-Fork 是否运行，登录 `https://192.0.2.20:8384` 查看连接状态 |
| `批次结单含失败项` | 生产模式批次完成但包含封装/推送失败项 | 执行 `pixel-sync failed --account <acc>` 查原因，修复后执行 `pixel-sync retry-failed --account <acc>` |

---

## 3. 常见故障排错 SOP

### 3.1 Pixel 1 显示 `not_found` 或 ADB 断连
1. 在 PVE（`192.0.2.30`）检查 USB 枚举与服务：
   ```bash
   lsusb | grep -i google
   systemctl status pixel-adb-server pixel-adb-bridge
   HOME=/var/lib/pixel-adb adb -P 5037 devices -l
   ```
2. 如换过 USB 线或重启过手机，先确认手机端 USB 用途不是「仅充电导致断连」，可尝试在 PVE 重启桥接：
   ```bash
   systemctl restart pixel-adb-server pixel-adb-bridge
   ```
3. 在 `docker-host` 验证桥接连通性：
   ```bash
   docker exec pixel-photo-sync adb devices -l
   ```

### 3.2 Google Photos 更新导致「释放空间」按钮找不到
1. 查看最新 UI 快照（写盘前已自动清洗所有 `password="true"` 与 PIN 节点）：
   ```bash
   cat /root/pixel-photo-sync/data/logs/ui_dump_alice.xml
   ```
2. 核对按钮的 `resource-id`、`text` 与 `content-desc`，对照 `app/adb_ctrl.py` 中 `trigger_native_free_up_space` 的匹配模式微调后重新 `docker compose up -d --build`。
3. 再次确认两个 Profile 的 Play 商店已关闭 Google Photos 自动更新。

### 3.3 批次卡在 `stuck` / 暂停账号阻塞兄弟账号
本流水线为防止撑爆 16GB/32GB 手机，采用**全机单活跃批次互斥**。如果某账号批次长期卡在 `stuck` 阻塞另一账号：
1. 查看活跃批次 ID：
   ```bash
   docker exec pixel-photo-sync pixel-sync status
   ```
2. 确认原因并安全中止该批次（未备份项会自动归还 `pending`）：
   ```bash
   docker exec pixel-photo-sync pixel-sync abandon-batch --batch-id <BATCH_ID> --reason "manual_unblock"
   ```
   - 如为 `alice`（ADB），可先暂停 `alice` 让 `bob` 跑，或等残留门清理。
   - 如为 `bob`（Syncthing）且 `staging/bob/` 仍有未同步文件，**切勿直接 `rm` 宿主机文件**（双向同步可能反向删除手机未备份文件）；请确认手机已释放或先在手机端核查后再清理。

### 3.4 调大批次上限或修改同步节奏
编辑 `/root/pixel-photo-sync/.env` 后执行 `docker compose up -d` 立即生效（无需重建镜像）：
- `BATCH_MAX_BYTES=2147483648`（默认 `2 GB`，32GB 机器空间充裕时可调至 `4294967296`）
- `BATCH_MAX_FILES=200`（默认 `200` 文件）
- `MIN_DEVICE_FREE_MB=4096`（始终保留 `≥4 GB` 防系统卡死）
- `FREEUP_SETTLE_TIMEOUT_SEC=180`（`freed_ok` 后等待 Syncthing 反向删除结算的秒数上限，最大 `300`）

---

## 4. 三节点灾备重建 SOP

三节点的宿主机参考配置均已归档在 [`deploy/`](../deploy/) 目录：
1. **群晖 `192.0.2.10`**：恢复 `deploy/nas-host-synology-nfs.exports` 至 `/etc/exports.d/pixel-photo-sync.exports`，执行 `exportfs -ra`。
2. **PVE `192.0.2.30`**：安装 `adb` 与 `socat`，恢复 `deploy/usb-host-pixel-adb-server.service` 与 `deploy/usb-host-pixel-adb-bridge.service` 至 `/etc/systemd/system/`，`systemctl daemon-reload && systemctl enable --now pixel-adb-server pixel-adb-bridge`。
3. **Docker 主机 `192.0.2.20`**：按 `deploy/docker-host-fstab.example` 挂载只读 NFS，拉取本私有仓库至 `/root/pixel-photo-sync`，补齐 `.secrets.env` 与 Syncthing HTTPS/bcrypt 配置，执行 `docker compose up -d --build`。
