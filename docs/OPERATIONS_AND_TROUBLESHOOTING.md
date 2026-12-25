# 日常运维与故障排错手册

---

## 1. 常用 CLI 速查（在群晖执行）

| 场景 | 命令 |
|---|---|
| 查看双账号进度、5 GB 池子轮次、Pixel 1 温度电量与空间 | `docker exec pixel-photo-sync pixel-sync status` |
| 探测手机多用户 ID 与 MediaStore 权限 | `docker exec pixel-photo-sync pixel-sync inspect-profiles` |
| 立即触发增量扫描 / 全库重扫 EXIF | `docker exec pixel-photo-sync pixel-sync scan [--account alice] [--force]` |
| 实时查看调度与 API 日志 | `docker logs -f --tail 100 pixel-photo-sync` |
| 查看失败或源缺失条目 | `docker exec pixel-photo-sync pixel-sync failed [--account alice] [--limit 50]` |
| 重试非活跃批次的失败条目 | `docker exec pixel-photo-sync pixel-sync retry-failed [--account alice]` |
| 暂停 / 恢复单账号或全局调度 | `docker exec pixel-photo-sync pixel-sync pause [--account bob]` / `resume [--account bob]` |
| 安全中止卡死批次并将未备份项归还 `pending` | `docker exec pixel-photo-sync pixel-sync abandon-batch --batch-id <BATCH_ID> [--reason ...]` |
| 手动触发一次原生释放空间联调 | `docker exec pixel-photo-sync pixel-sync freeup-now --account alice [--force]` |
| 非破坏性抽样验证封装与元数据保留 | `docker exec pixel-photo-sync pixel-sync test-mux --account alice --limit 3` |
| 撤销云端跳过标记（`skipped_cloud → pending`） | `docker exec pixel-photo-sync pixel-sync unskip-cloud [--account alice]` |
| 运行全部 49 项回归测试 | `docker exec pixel-photo-sync python3 -m unittest discover -s /app/tests -q` |
| 检查局域网 API 健康状态 | `curl -s http://192.0.2.10:8765/api/v1/health` |
| 检查宿主机直通 USB 与容器 ADB | `lsusb \| grep -i google` / `docker exec pixel-photo-sync adb devices -l` |

---

## 2. 核心参数调优（`.env`）

修改 `/volume1/docker/pixel-photo-sync/.env` 后执行 `docker compose up -d` 即生效（无需重建镜像）：

| 参数 | 默认值 | 作用 |
|---|---|---|
| `BATCH_MAX_BYTES` | `5368709120` (5 GB) | 手机在机动态池子目标体积（自动受 `手机剩余空间 - MIN_DEVICE_FREE_MB` 约束） |
| `BATCH_MAX_FILES` | `3000` | 单池子最大文件数上限 |
| `POOL_REFILL_MIN_BYTES` | `1073741824` (1 GB) | 滑窗补池水位：池子腾出 ≥ 1 GB 时立即原地补齐到 5 GB；设 `0` 则等清空到 0 再推下一批 |
| `ACCOUNT_TURN_HOURS` | `12` | 单账号粘滞轮次小时数；设 **`0`** 表示当前账号全部传完后再切换下一账号 |
| `MIN_DEVICE_FREE_MB` | `4096` (4 GB) | Pixel 1 最低剩余空间保留底线 |
| `PERIODIC_FREEUP_SEC` | `1200` (20 分钟) | 定时触发原生释放空间的间隔 |
| `FREEUP_SETTLE_TIMEOUT_SEC` | `600` (10 分钟) | 确认释放后等待 MediaStore 完成尾部删文件的硬上限 |
| `FREEUP_SETTLE_QUIET_SEC` | `45` (45 秒) | 连续 45 秒无新文件减少即刻结束结算并进入补池 |
| `MAX_STUCK_FREEUP_ATTEMPTS` | `12` | 上传空闲态下连续多少次未释放才标记 `stuck`（活跃上传期间的 `nothing_to_free_up` 不计次） |
| `API_ENABLED` / `API_PORT` / `API_LAN_ONLY` | `true` / `8765` / `true` | 油猴脚本直连 API 的开关、端口与私网 IP 限制（共享 `API_TOKEN` 放在 `.secrets.env`） |

---

## 3. 常见告警与故障处理

| 现象 / 告警 | 常见原因 | 处理方式 |
|---|---|---|
| `PIN 熔断暂停` | 连续 2 次锁屏 PIN 校验失败，已自动暂停防触发系统锁定 | 核对 `.secrets.env` 中对应 `PIN_*`，修正后 `docker compose restart pixel-photo-sync` 再 `pixel-sync resume --account <acc>` |
| `ADB unauthorized` | 手机未授权或清除了 USB 调试授权 | 解锁手机勾选「一律允许使用这台计算机进行调试」并确认 |
| `异常清空拦截` (`wipe_guard`) | 在授权释放窗口外检测到文件消失（手动删文件或删尾超长） | 核对手机与云端状态；确认无误后执行 `pixel-sync abandon-batch --batch-id <ID>` |
| `批次滞留提醒` (`stuck`) | 空闲态多次尝试清理仍有文件未清 | 查看 `data/logs/ui_dump_<account>.xml` 定位卡点，核对 `相机` 备份开关与网络连接 |
| `电池温度达到 42.0°C` | 触发滞回温控，已停止 Photos 并物理熄屏降温 | 降至 `≤ 36.0°C` 后自动恢复，建议改善散热或降低充电功率 |
| 油猴脚本连不上 `:8765` | 非内网环境、插件未放行 `@connect` 或 Token 不一致 | 检查 `curl -s http://192.0.2.10:8765/api/v1/health`，并在油猴面板 `⚙️` 核对地址与 `.secrets.env` 中的 `API_TOKEN` |
| Pixel 1 显示 `not_found` | USB 线缆松动、透传端口变动或容器内 `adb` 卡死 | 检查群晖 `lsusb \| grep -i google` 与 [USB 透传指南](USB_PASSTHROUGH.md)，必要时执行 `docker exec pixel-photo-sync adb kill-server` |

---

## 4. 灾备重建

1. 在群晖安装 **Container Manager** 并按 [USB 透传指南](USB_PASSTHROUGH.md) 透传 Pixel 1 USB 口。
2. 克隆仓库至 `/volume1/docker/pixel-photo-sync`，由模板复制并补齐 `.env`、`.secrets.env`（`chmod 600`）与 `profiles.json`。
3. 执行 `docker compose up -d --build` 即可恢复运行。
