# PVE 群晖虚拟机透传 Pixel 1 USB 端口指南

服务端全部运行在群晖本机容器 `pixel-photo-sync` 中，只需将连接 Pixel 1 的物理 USB 端口透传给群晖虚拟机即可。

## 推荐方式：按物理 USB 端口透传

相比按 Vendor/Product ID 绑定，按物理 USB 端口透传更稳定，Pixel 1 重启或切换 USB 模式时不会掉线。

1. 将 Pixel 1 插入 PVE 宿主机物理 USB 口。
2. 在 PVE WebUI 进入群晖虚拟机（如 **VM <VMID>**）→ **硬件（Hardware）** → **添加（Add）** → **USB 设备（USB Device）**。
3. 选择 **「使用 USB 端口（Use USB Port）」**，勾选对应的物理端口及 **USB3**（若支持）。
   - 也可直接在 PVE 命令行热添加（无需重启群晖 VM）：
     ```bash
     # 查看 Pixel 1 所在总线与端口号（例如 1-3 或 2-4）
     lsusb -t
     # 热添加到 VM <VMID>（假设 usb0 为引导盘，使用 usb1）
     qm set <VMID> -usb1 host=<bus>-<port>,usb3=1
     ```
4. 在群晖确认透传与容器识别成功：
   ```bash
   lsusb | grep -i google
   docker exec pixel-photo-sync adb devices -l
   ```
   容器通过 `device_cgroup_rules: ["c 189:* rwm"]` 与 `/dev/bus/usb:/dev/bus/usb` 自动感知热插拔，并将 ADB 授权密钥持久化在 `./data/adb-home/.android/adbkey`。
