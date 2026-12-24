from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import AccountProfile, Config

log = logging.getLogger("adb")

PHOTOS_PKG = "com.google.android.apps.photos"
SYNCTHING_PKGS = (
    "com.github.catfriend1.syncthingandroid",
    "com.nutomic.syncthingandroid",
)
BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
USER_INFO_RE = re.compile(r"UserInfo\{(\d+):([^:]+):([0-9a-fA-F]+)\}(.*)")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class DeviceInfo:
    serial: str
    state: str
    model: str = ""
    device: str = ""
    android_release: str = ""
    free_mb: int = -1
    battery_level: int = -1
    battery_temp_c: float = -1.0
    plugged: bool = False
    wifi_connected: bool = False
    current_user_id: int = 0


class AdbController:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for noisy in ("ADB_TRACE", "ANDROID_VERBOSE"):
            env.pop(noisy, None)
        # Never expose configured PIN environment variables to adb child processes (/proc/<pid>/environ)!
        for acc in self.cfg.accounts:
            if acc.pin_env:
                env.pop(acc.pin_env, None)
        if self.cfg.adb_server_socket:
            env["ADB_SERVER_SOCKET"] = self.cfg.adb_server_socket
        else:
            env.pop("ADB_SERVER_SOCKET", None)
        return env

    def _run(
        self,
        args: list[str],
        timeout: int = 30,
        serial: str | None = None,
        redact_on_error: bool = False,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["adb"]
        if serial:
            cmd.extend(["-s", serial])
        cmd.extend(args)
        try:
            return subprocess.run(
                cmd,
                env=self._base_env(),
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            # Never leak command arguments or stdin payloads (such as PINs) into logs or Telegram alerts!
            subcmd = args[0] if args else "unknown"
            tag = "[REDACTED]" if redact_on_error else subcmd
            raise RuntimeError(f"adb {tag} timed out after {timeout}s") from None

    def _shell(
        self,
        serial: str,
        shell_cmd: str,
        timeout: int = 30,
        redact_on_error: bool = False,
    ) -> tuple[int, str, str]:
        res = self._run(["shell", shell_cmd], timeout=timeout, serial=serial, redact_on_error=redact_on_error)
        return res.returncode, res.stdout.strip(), res.stderr.strip()

    def _shell_stdin(
        self,
        serial: str,
        shell_script: str,
        timeout: int = 30,
        redact_on_error: bool = True,
    ) -> tuple[int, str, str]:
        """Execute a sensitive command via `adb shell -T` (no PTY echo) stdin so secrets NEVER appear in argv or stdout."""
        res = self._run(
            ["shell", "-T"],
            timeout=timeout,
            serial=serial,
            redact_on_error=redact_on_error,
            stdin_text=f"{shell_script}\nexit\n",
        )
        out = "" if redact_on_error else res.stdout.strip()
        err = "" if redact_on_error else res.stderr.strip()
        return res.returncode, out, err

    def ensure_wireless_if_configured(self) -> None:
        if self.cfg.adb_device_serial and ":" in self.cfg.adb_device_serial:
            self._run(["connect", self.cfg.adb_device_serial], timeout=10)

    def list_devices(self) -> list[tuple[str, str, str]]:
        self.ensure_wireless_if_configured()
        res = self._run(["devices", "-l"], timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"adb devices failed (rc={res.returncode}): {res.stderr.strip()}")
        devices: list[tuple[str, str, str]] = []
        for line in res.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 2)
            if len(parts) >= 2:
                devices.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
        return devices

    def find_target_device(self) -> tuple[str | None, str, str]:
        try:
            devices = self.list_devices()
        except Exception as exc:
            return None, "server_error", str(exc)

        if not devices:
            return None, "not_found", "No USB/ADB devices attached (check USB passthrough to Synology VM)"

        if self.cfg.adb_device_serial:
            for serial, state, desc in devices:
                if serial == self.cfg.adb_device_serial:
                    if state == "device":
                        return serial, "ready", desc
                    return serial, state, desc
            return None, "not_found", f"Configured serial {self.cfg.adb_device_serial} not connected"

        pattern = re.compile(self.cfg.pixel_model_filter, re.IGNORECASE) if self.cfg.pixel_model_filter else None
        unauthorized: list[str] = []
        mismatched: list[str] = []

        for serial, state, desc in devices:
            if state == "unauthorized":
                unauthorized.append(serial)
                continue
            if state != "device":
                continue
            _, model, _ = self._shell(serial, "getprop ro.product.model")
            _, dev, _ = self._shell(serial, "getprop ro.product.device")
            combined = f"{model} {dev} {desc}"
            if pattern is None or pattern.search(combined):
                return serial, "ready", f"{model} ({dev})"
            mismatched.append(f"{serial}:{model}/{dev}")

        if unauthorized:
            return (
                unauthorized[0],
                "unauthorized",
                f"Device {unauthorized[0]} connected but waiting for USB debugging approval on phone screen",
            )
        if mismatched:
            return (
                None,
                "model_mismatch",
                f"Connected devices did not match PIXEL_MODEL_FILTER ({self.cfg.pixel_model_filter}): {', '.join(mismatched)}",
            )
        return None, "offline", f"Devices not ready: {devices}"

    def list_android_users(self, serial: str) -> list[dict[str, Any]]:
        _, out, _ = self._shell(serial, "pm list users")
        users: list[dict[str, Any]] = []
        for line in out.splitlines():
            m = USER_INFO_RE.search(line)
            if not m:
                continue
            uid = int(m.group(1))
            name = m.group(2).strip()
            flags_int = int(m.group(3), 16)
            rest = m.group(4).lower()
            users.append(
                {
                    "id": uid,
                    "name": name,
                    "flags_hex": m.group(3),
                    "is_primary": bool(flags_int & 0x01) or uid == 0,
                    "is_work_profile": bool(flags_int & 0x20),
                    "running": "running" in rest,
                }
            )
        return users

    def get_current_user(self, serial: str) -> int | None:
        rc, out, _ = self._shell(serial, "am get-current-user")
        if rc == 0 and out.strip().isdigit():
            return int(out.strip())
        _, out2, _ = self._shell(serial, "dumpsys activity | grep -m1 -E 'mCurrentUser(Id)?='")
        m = re.search(r"mCurrentUser(?:Id)?=(\d+)", out2)
        return int(m.group(1)) if m else None

    def inspect_profiles(self, serial: str) -> dict[str, Any]:
        users = self.list_android_users(serial)
        cur_uid = self.get_current_user(serial)
        for u in users:
            uid = u["id"]
            _, p_out, _ = self._shell(serial, f"pm list packages --user {uid} {PHOTOS_PKG}")
            u["has_google_photos"] = PHOTOS_PKG in p_out
            st_found = []
            for pkg in SYNCTHING_PKGS:
                _, s_out, _ = self._shell(serial, f"pm list packages --user {uid} {pkg}")
                if pkg in s_out:
                    st_found.append(pkg)
            u["syncthing_pkgs"] = st_found
            rc_ls, _, err_ls = self._shell(serial, f"ls -d /storage/emulated/{uid}/DCIM 2>&1")
            u["adb_storage_readable"] = rc_ls == 0
            if rc_ls != 0:
                u["adb_storage_err"] = err_ls or "permission_denied"
        return {"current_user_id": cur_uid, "users": users}

    def get_device_info(self, serial: str) -> DeviceInfo:
        _, model, _ = self._shell(serial, "getprop ro.product.model")
        _, dev, _ = self._shell(serial, "getprop ro.product.device")
        _, rel, _ = self._shell(serial, "getprop ro.build.version.release")

        free_mb = -1
        _, df_out, _ = self._shell(serial, "df -k /data | tail -n 1")
        parts = df_out.split()
        if len(parts) >= 4:
            try:
                free_mb = int(parts[3]) // 1024
            except ValueError:
                pass

        level = -1
        temp_c = -1.0
        plugged = False
        _, bat_out, _ = self._shell(serial, "dumpsys battery")
        for line in bat_out.splitlines():
            s = line.strip()
            if s.startswith("level:"):
                try:
                    level = int(s.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif s.startswith("temperature:"):
                try:
                    temp_c = int(s.split(":", 1)[1].strip()) / 10.0
                except ValueError:
                    pass
            elif s.startswith(("AC powered:", "USB powered:", "Wireless powered:")):
                if s.split(":", 1)[1].strip().lower() == "true":
                    plugged = True

        _, route_out, _ = self._shell(
            serial, "ip route get 8.8.8.8 2>/dev/null || dumpsys wifi | grep -m1 'mNetworkInfo'"
        )
        wifi_ok = ("dev wlan" in route_out) or ("CONNECTED/CONNECTED" in route_out)
        cur_uid = self.get_current_user(serial)

        return DeviceInfo(
            serial=serial,
            state="device",
            model=model,
            device=dev,
            android_release=rel,
            free_mb=free_mb,
            battery_level=level,
            battery_temp_c=temp_c,
            plugged=plugged,
            wifi_connected=wifi_ok,
            current_user_id=-1 if cur_uid is None else cur_uid,
        )

    def _assert_storage_mounted(self, serial: str, sync_dir: str) -> None:
        parent = str(Path(sync_dir).parent)
        rc, _, err = self._shell(serial, f"test -d {shlex.quote(parent)}")
        if rc != 0:
            raise RuntimeError(f"Storage parent directory not mounted/accessible: {parent} ({err})")

    def ensure_sync_dir(self, serial: str, sync_dir: str) -> None:
        self._assert_storage_mounted(serial, sync_dir)
        rc, _, err = self._shell(serial, f"mkdir -p {shlex.quote(sync_dir)}")
        if rc != 0:
            raise RuntimeError(f"mkdir {sync_dir} failed: {err}")

    def list_device_sync_files(self, serial: str, sync_dir: str, create_if_missing: bool = False) -> set[str] | None:
        """
        Fail-closed directory listing:
        - Verifies parent storage (e.g. /sdcard/DCIM) is mounted first.
        - When create_if_missing=False (monitoring phase), returns None if sync_dir itself vanished
          instead of creating an empty dir and falsely reporting all files as backed_up!
        """
        self._assert_storage_mounted(serial, sync_dir)
        if create_if_missing:
            self.ensure_sync_dir(serial, sync_dir)
        else:
            rc_chk, _, _ = self._shell(serial, f"test -d {shlex.quote(sync_dir)}")
            if rc_chk != 0:
                log.warning("Sync directory missing during monitor (refusing fail-open): %s", sync_dir)
                return None

        rc, out, err = self._shell(
            serial,
            f"find {shlex.quote(sync_dir)} -maxdepth 1 -type f ! -name '.*' ! -name '*.tmp_sync' -exec basename {{}} \\;",
        )
        if rc != 0:
            raise RuntimeError(f"list device files in {sync_dir} failed: {err}")
        return {line.strip() for line in out.splitlines() if line.strip()}

    def push_file(self, serial: str, sync_dir: str, local_path: Path, remote_name: str) -> None:
        self.ensure_sync_dir(serial, sync_dir)
        remote_tmp = f"{sync_dir}/.{remote_name}.tmp_sync"
        remote_final = f"{sync_dir}/{remote_name}"
        local_size = local_path.stat().st_size
        local_mtime = int(local_path.stat().st_mtime)

        self._shell(serial, f"rm -f {shlex.quote(remote_tmp)}", timeout=15)
        try:
            res = self._run(["push", str(local_path), remote_tmp], timeout=600, serial=serial)
        except RuntimeError:
            try:
                self._shell(serial, f"rm -f {shlex.quote(remote_tmp)}", timeout=15)
            except Exception:
                pass
            raise
        if res.returncode != 0:
            self._shell(serial, f"rm -f {shlex.quote(remote_tmp)}")
            raise RuntimeError(f"adb push {remote_name} failed: {res.stderr.strip() or res.stdout.strip()}")

        # Verify remote_tmp byte size BEFORE moving into remote_final so corrupt files NEVER enter sync_dir!
        rc_s, out_s, err_s = self._shell(serial, f"stat -c %s {shlex.quote(remote_tmp)}")
        first_line = out_s.splitlines()[0].strip() if out_s else ""
        if rc_s != 0 or not first_line.isdigit() or int(first_line) != local_size:
            self._shell(serial, f"rm -f {shlex.quote(remote_tmp)}")
            raise RuntimeError(
                f"Size mismatch after push {remote_name}: local={local_size} remote={first_line!r} err={err_s}"
            )

        rc_m, _, err_m = self._shell(
            serial,
            f"mv {shlex.quote(remote_tmp)} {shlex.quote(remote_final)} && "
            f"(touch -d @{local_mtime} {shlex.quote(remote_final)} 2>/dev/null || true)",
        )
        if rc_m != 0:
            # Never rm remote_final (could be a finalized photo on device); clean only our temp file
            self._shell(serial, f"rm -f {shlex.quote(remote_tmp)}")
            raise RuntimeError(f"mv {remote_name} into place failed: {err_m}")

    def verify_pushed_hashes(self, serial: str, sync_dir: str, expected_hashes: dict[str, str]) -> list[str] | None:
        """
        Verify SHA-256 of pushed files on device.
        Fail-closed: returns None if expected_hashes is empty or sha256sum is unavailable/fails.
        """
        if not expected_hashes:
            return None
        mismatched: list[str] = []
        names = list(expected_hashes.keys())
        for i in range(0, len(names), 50):
            chunk = names[i : i + 50]
            remote_paths = " ".join(shlex.quote(f"{sync_dir}/{n}") for n in chunk)
            rc, out, err = self._shell(serial, f"sha256sum {remote_paths}", timeout=180)
            if rc != 0 and not out:
                log.error("sha256sum unavailable or failed on device (%s); refusing fail-open pass", err)
                return None
            got: dict[str, str] = {}
            for line in out.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    digest, path_str = parts[0].lower(), parts[1].strip()
                    got[Path(path_str).name] = digest
            if not got:
                log.error("sha256sum returned unparseable output; refusing fail-open pass")
                return None
            for n in chunk:
                if got.get(n) != expected_hashes[n].lower():
                    mismatched.append(n)
        return mismatched

    def register_media_batch(self, serial: str, sync_dir: str, remote_names: list[str], android_user_id: int = 0) -> None:
        user_flag = f"--user {android_user_id} "
        for i in range(0, len(remote_names), 20):
            chunk = remote_names[i : i + 20]
            # Use ';' instead of '&&' so a single broadcast error never short-circuits remaining files
            cmds = [
                f"am broadcast {user_flag}-a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {shlex.quote('file://' + sync_dir + '/' + n)} >/dev/null"
                for n in chunk
            ]
            self._shell(serial, "; ".join(cmds), timeout=120)

        self._shell(
            serial,
            f"content call {user_flag}--method scan_volume --uri content://media --arg external_primary >/dev/null 2>&1 || true",
            timeout=60,
        )

    def _launch_app(self, serial: str, pkg: str, android_user_id: int = 0) -> bool:
        """
        Launch an app strictly for `android_user_id`:
        1) Resolve exact launcher component via `cmd package resolve-activity --brief --user <uid> <pkg>`
           and invoke `am start --user <uid> -n <component>`.
        2) Fall back to `monkey` ONLY after verifying current foreground user == android_user_id.
        """
        rc_r, out_r, _ = self._shell(
            serial,
            f"cmd package resolve-activity --brief --user {android_user_id} {shlex.quote(pkg)} | tail -n 1",
        )
        comp = out_r.strip()
        if rc_r == 0 and "/" in comp and "No activity" not in comp:
            rc_s, out_s, _ = self._shell(serial, f"am start --user {android_user_id} -n {shlex.quote(comp)}")
            if rc_s == 0 and "Error" not in out_s and "SecurityException" not in out_s:
                return True

        cur_uid = self.get_current_user(serial)
        if cur_uid != android_user_id:
            log.error(
                "Refusing monkey fallback for %s: current foreground user=%d != target user=%d",
                pkg,
                cur_uid,
                android_user_id,
            )
            return False
        rc_m, _, _ = self._shell(serial, f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
        return rc_m == 0

    def nudge_syncthing_foreground(self, serial: str, android_user_id: int = 0) -> None:
        for pkg in SYNCTHING_PKGS:
            _, out, _ = self._shell(serial, f"pm list packages --user {android_user_id} {pkg}")
            if pkg in out:
                self._launch_app(serial, pkg, android_user_id=android_user_id)
                return

    def stop_syncthing_app(self, serial: str, android_user_id: int = 0) -> None:
        for pkg in SYNCTHING_PKGS:
            self._shell(serial, f"am force-stop --user {android_user_id} {pkg} 2>/dev/null || true")

    def nudge_photos_foreground(self, serial: str, acc: AccountProfile) -> None:
        self._shell(serial, "settings put system screen_brightness 1 2>/dev/null || true")
        self._shell(serial, "input keyevent KEYCODE_WAKEUP")
        time.sleep(0.8)
        self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id)

    def pause_photos_for_cooling(self, serial: str, android_user_id: int = 0) -> None:
        self._shell(serial, f"am force-stop --user {android_user_id} {PHOTOS_PKG} 2>/dev/null || true")
        self._shell(serial, "settings put system screen_brightness 1 2>/dev/null || true")
        self._shell(serial, "input keyevent KEYCODE_SLEEP")

    def get_photos_uid(self, serial: str, android_user_id: int = 0) -> int | None:
        _, out, _ = self._shell(serial, f"dumpsys package {PHOTOS_PKG} | grep -m1 'userId='")
        m = re.search(r"userId=(\d+)", out)
        if not m:
            return None
        app_id = int(m.group(1)) % 100000
        return android_user_id * 100000 + app_id

    def get_photos_tx_bytes(self, serial: str, android_user_id: int = 0) -> int | None:
        uid = self.get_photos_uid(serial, android_user_id=android_user_id)
        if uid is None:
            return None
        rc, out, _ = self._shell(
            serial,
            f"awk '$4=={uid} {{sum+=$8}} END {{print sum+0}}' /proc/net/xt_qtaguid/stats 2>/dev/null",
        )
        if rc == 0 and out.strip().isdigit():
            val = int(out.strip())
            if val > 0:
                return val
        rc, out, _ = self._shell(
            serial,
            f"dumpsys netstats detail | awk '/uid={uid} / {{found=1; next}} found && /tb=/ {{for(i=1;i<=NF;i++) if($i~/^tb=/){{sub(/^tb=/,\"\",$i); sum+=$i}}}} found && /^  ident=/ {{found=0}} END {{print sum+0}}'",
            timeout=20,
        )
        if rc == 0 and out.strip().isdigit():
            val = int(out.strip())
            return val if val > 0 else None
        return None

    def _dump_ui_xml(
        self, serial: str, save_to: Path | None = None, allow_sdcard_fallback: bool = False
    ) -> ET.Element | None:
        """
        Fail-closed, PIN-safe UI hierarchy capture:
        1) Strictly dumps to private /data/local/tmp (NEVER shared /sdcard) with unique PID filename.
        2) Always removes temp dump file before AND after capture (finally cleanup on device).
        3) Checks explicit uiautomator dump success ("dumped to") before reading the exact dumped path.
        4) Scrubs text/content-desc of all password="true" or keyguard PIN nodes BEFORE any disk write!
        """
        tmp_path = f"/data/local/tmp/pixel_sync_ui_{os.getpid()}.xml"
        legacy_sd = "/sdcard/pixel_sync_ui.xml"
        try:
            self._shell(serial, f"rm -f {tmp_path} {legacy_sd}", timeout=10)
            rc, out, err = self._shell(serial, f"uiautomator dump {tmp_path}", timeout=20)
            combined = f"{out} {err}".lower()
            if rc != 0 or "dumped to" not in combined:
                return None
            res = self._run(["exec-out", "cat", tmp_path], timeout=15, serial=serial)
        except RuntimeError as exc:
            log.warning("UI dump timed out/failed: %s", exc)
            return None
        finally:
            try:
                self._shell(serial, f"rm -f {tmp_path} {legacy_sd}", timeout=8)
            except Exception:
                pass
        if res.returncode != 0 or not res.stdout.strip().startswith("<"):
            return None
        try:
            root = ET.fromstring(res.stdout)
        except ET.ParseError:
            return None

        pin_rid_re = re.compile(r"pinEntry|keyguard_pin_view|passwordEntry|lockPattern", re.IGNORECASE)
        for node in root.iter("node"):
            if node.attrib.get("password") == "true" or pin_rid_re.search(node.attrib.get("resource-id", "")):
                node.attrib["text"] = ""
                node.attrib["content-desc"] = ""

        if save_to is not None:
            save_to.parent.mkdir(parents=True, exist_ok=True)
            save_to.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8", errors="replace")
        return root

    @staticmethod
    def _is_photos_anr(root: ET.Element) -> bool:
        for node in root.iter("node"):
            if (
                node.attrib.get("package") == "android"
                and node.attrib.get("resource-id") == "android:id/alertTitle"
                and re.search(r"isn't responding|无响应|没有响应", node.attrib.get("text", ""), re.IGNORECASE)
            ):
                return True
        return False

    @staticmethod
    def _has_node(root: ET.Element, res_id_pattern: str) -> bool:
        r_re = re.compile(res_id_pattern, re.IGNORECASE)
        return any(r_re.search(n.attrib.get("resource-id", "")) for n in root.iter("node"))

    @staticmethod
    def _node_center(node: ET.Element) -> tuple[int, int] | None:
        bounds = node.attrib.get("bounds", "")
        m = BOUNDS_RE.match(bounds)
        if not m:
            return None
        x1, y1, x2, y2 = map(int, m.groups())
        if x2 <= x1 or y2 <= y1:
            return None
        return (x1 + x2) // 2, (y1 + y2) // 2

    def _find_and_tap(
        self,
        serial: str,
        root: ET.Element,
        text_pattern: str | None = None,
        desc_pattern: str | None = None,
        res_id_pattern: str | None = None,
        clickable_only: bool = False,
        allowed_packages: tuple[str, ...] | None = None,
    ) -> tuple[bool, str]:
        t_re = re.compile(text_pattern, re.IGNORECASE) if text_pattern else None
        d_re = re.compile(desc_pattern, re.IGNORECASE) if desc_pattern else None
        r_re = re.compile(res_id_pattern, re.IGNORECASE) if res_id_pattern else None

        for pass_idx in (0, 1):
            for node in root.iter("node"):
                if clickable_only and node.attrib.get("clickable") != "true":
                    continue
                if allowed_packages and node.attrib.get("package", "") not in allowed_packages:
                    continue
                txt = node.attrib.get("text", "")
                desc = node.attrib.get("content-desc", "")
                rid = node.attrib.get("resource-id", "")
                matched = False
                if pass_idx == 0:
                    if r_re and rid and r_re.search(rid):
                        matched = True
                else:
                    if t_re and txt and t_re.search(txt):
                        matched = True
                    elif d_re and desc and d_re.search(desc):
                        matched = True
                if matched:
                    pt = self._node_center(node)
                    if pt:
                        self._shell(serial, f"input tap {pt[0]} {pt[1]}", timeout=10)
                        return True, f"text={txt!r} desc={desc!r} id={rid!r} @{pt}"
        return False, ""

    def _is_keyguard_locked(self, serial: str) -> bool:
        _, out1, _ = self._shell(
            serial, "dumpsys window policy | grep -E 'mIsShowing=|isStatusBarKeyguard|mShowingLockscreen'"
        )
        if ("mIsShowing=true" in out1) or ("isStatusBarKeyguard=true" in out1) or ("mShowingLockscreen=true" in out1):
            return True
        _, out2, _ = self._shell(serial, "dumpsys window | grep -E 'mDreamingLockscreen=|mShowingLockscreen='")
        if ("mDreamingLockscreen=true" in out2) or ("mShowingLockscreen=true" in out2):
            return True
        _, out3, _ = self._shell(serial, "dumpsys trust | grep -m1 'deviceLocked='")
        if ("deviceLocked=1" in out3) or ("deviceLocked=true" in out3.lower()):
            return True
        # Fail-closed: require explicit positive unlocked evidence (never assume unlocked on unexpected output format!)
        has_unlocked_evidence = (
            ("mIsShowing=false" in out1)
            or ("isStatusBarKeyguard=false" in out1)
            or ("mShowingLockscreen=false" in out1)
            or ("mShowingLockscreen=false" in out2)
            or ("deviceLocked=0" in out3)
            or ("deviceLocked=false" in out3.lower())
        )
        if not has_unlocked_evidence:
            log.warning("Keyguard dumpsys probes returned no positive unlocked evidence; failing closed (assuming locked).")
            return True
        return False

    def unlock_screen(self, serial: str, pin: str = "") -> tuple[bool, str]:
        """Wake display and unlock swipe or PIN lockscreen. Strictly redacts PIN and NEVER persists PIN-stage UI dumps."""
        self._shell(serial, "settings put system screen_brightness 5 2>/dev/null || true")
        self._shell(serial, "input keyevent KEYCODE_WAKEUP")
        time.sleep(1.0)
        if not self._is_keyguard_locked(serial):
            return True, "already_unlocked"

        self._shell(serial, "wm dismiss-keyguard")
        time.sleep(1.0)
        if not self._is_keyguard_locked(serial):
            return True, "dismissed_keyguard"

        self._shell(serial, "input swipe 540 1650 540 400 350")
        time.sleep(1.2)
        if not self._is_keyguard_locked(serial):
            return True, "swipe_unlocked"

        if not pin:
            return False, "pin_missing"

        if not re.fullmatch(r"[0-9A-Za-z]+", pin):
            return False, "pin_invalid_chars"

        # Verify keyguard PIN screen is ACTUALLY focused before typing PIN (in-memory dump only, /data/local/tmp only!)
        pre_root = self._dump_ui_xml(serial, save_to=None, allow_sdcard_fallback=False)
        if pre_root is None:
            # Secure keyguard on Android 10 may block uiautomator dump; require positive WindowManager focus + policy evidence!
            _, focus_out, _ = self._shell(serial, "dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'")
            _, pol_out, _ = self._shell(
                serial, "dumpsys window policy | grep -E 'mIsShowing=true|isStatusBarKeyguard=true|mShowingLockscreen=true'"
            )
            if not focus_out or not re.search(r"(NotificationShade|StatusBar|Keyguard|Bouncer)", focus_out) or "true" not in pol_out:
                log.warning("Keyguard state unverified while uiautomator unavailable; refusing to type PIN.")
                return False, "keyguard_state_unverified"
        else:
            has_keyguard_pkg = any(n.attrib.get("package") == "com.android.systemui" for n in pre_root.iter("node"))
            has_pin_ui = self._has_node(pre_root, r"pinEntry|keyguard_pin_view|passwordEntry|lockPattern|key0|key1")
            if not (has_keyguard_pkg and has_pin_ui):
                if not self._is_keyguard_locked(serial):
                    return True, "unlocked_before_pin"
                return False, "keyguard_pin_ui_not_visible"

        # Final guard immediately before typing PIN (closes Smart Lock / dismiss-keyguard race window)
        if not self._is_keyguard_locked(serial):
            return True, "unlocked_before_pin"

        # Pass PIN via `adb shell` stdin (NEVER argv / /proc/cmdline) and redact on timeout/error
        self._shell_stdin(serial, f"input text {shlex.quote(pin)}", redact_on_error=True)
        time.sleep(0.5)
        self._shell(serial, "input keyevent KEYCODE_ENTER")
        time.sleep(1.5)

        if self._is_keyguard_locked(serial):
            root = self._dump_ui_xml(serial, save_to=None, allow_sdcard_fallback=False)
            if root is not None:
                self._find_and_tap(
                    serial,
                    root,
                    res_id_pattern=r"key_enter|confirm|ok",
                    clickable_only=True,
                    allowed_packages=("com.android.systemui",),
                )
                time.sleep(1.5)

        if not self._is_keyguard_locked(serial):
            return True, "pin_unlocked"
        return False, "pin_rejected"

    def _find_pin_for_uid(self, uid: int) -> str:
        for acc in self.cfg.enabled_accounts():
            if acc.android_user_id == uid:
                return acc.get_pin()
        return ""

    def _switch_multi_user_via_ui(self, serial: str, target_uid: int, target_label: str) -> bool:
        """Rootless multi-user switch via Quick Settings user switcher (never persists UI dumps while locked)."""
        dump_path = self.cfg.logs_dir / "ui_dump_last.xml"
        users = self.list_android_users(serial)
        inferred_name = target_label
        if not inferred_name:
            for u in users:
                if u["id"] == target_uid:
                    inferred_name = u["name"]
                    break

        def _try_open_switcher() -> ET.Element | None:
            self._shell(serial, "input keyevent KEYCODE_WAKEUP")
            time.sleep(0.8)
            self._shell(serial, "cmd statusbar expand-settings")
            time.sleep(1.8)
            safe_save = None if self._is_keyguard_locked(serial) else dump_path
            root = self._dump_ui_xml(serial, safe_save)
            if root is None:
                return None
            ok, info = self._find_and_tap(
                serial,
                root,
                res_id_pattern=r"multi_user_switch|user_switcher|multi_user_avatar",
                desc_pattern=r"Switch user|切换用户|Signed in as|当前用户|用户切换",
            )
            if not ok:
                self._shell(serial, "cmd statusbar collapse")
                return None
            log.info("Opened Android multi-user switcher: %s", info)
            time.sleep(2.0)
            safe_save2 = None if self._is_keyguard_locked(serial) else dump_path
            return self._dump_ui_xml(serial, safe_save2)

        switcher_root = _try_open_switcher()
        if switcher_root is None and self._is_keyguard_locked(serial):
            # Secure keyguard may hide multi-user QS icon; unlock current user first then retry
            cur_uid = self.get_current_user(serial)
            cur_pin = self._find_pin_for_uid(cur_uid) if cur_uid is not None else ""
            if cur_pin:
                ok_u, _ = self.unlock_screen(serial, pin=cur_pin)
                if ok_u:
                    switcher_root = _try_open_switcher()

        if switcher_root is None:
            log.warning("Could not locate multi_user_switch icon in Quick Settings; see ui_dump_last.xml")
            return False

        if inferred_name:
            ok2, info2 = self._find_and_tap(serial, switcher_root, text_pattern=re.escape(inferred_name))
            if ok2:
                log.info("Tapped target user profile %r: %s", inferred_name, info2)
            else:
                self._shell(serial, "cmd statusbar collapse")
                log.warning("Target profile name %r not found in user switcher; see ui_dump_last.xml", inferred_name)
                return False
        else:
            self._shell(serial, "cmd statusbar collapse")
            return False

        for _ in range(10):
            time.sleep(1.0)
            if self.get_current_user(serial) == target_uid:
                time.sleep(2.0)
                return True
        return self.get_current_user(serial) == target_uid

    def ensure_profile_active(self, serial: str, acc: AccountProfile) -> tuple[bool, str]:
        if acc.profile_kind == "work":
            cur_uid = self.get_current_user(serial)
            if cur_uid is None:
                return False, "current_user_unknown"
            if cur_uid != 0:
                rc, out, _ = self._shell(serial, "am switch-user 0")
                switched = False
                if rc == 0 and "SecurityException" not in out and "Permission Denial" not in out:
                    for _ in range(8):
                        time.sleep(1.0)
                        if self.get_current_user(serial) == 0:
                            switched = True
                            break
                if not switched:
                    switched = self._switch_multi_user_via_ui(serial, 0, "")
                if not switched:
                    return False, f"switch_user_failed({cur_uid}->0)"
            primary_pin = self._find_pin_for_uid(0)
            ok_u, reason_u = self.unlock_screen(serial, pin=primary_pin)
            if not ok_u:
                return False, f"primary_unlock_failed:{reason_u}"
            if not self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id):
                return False, "work_photos_launch_failed"
            time.sleep(2.0)
            if self._is_keyguard_locked(serial) or self.get_current_user(serial) != 0:
                return False, "primary_relocked_before_work_challenge"
            root = self._dump_ui_xml(serial, save_to=None, allow_sdcard_fallback=False)
            if root is None:
                return False, "work_ui_dump_failed"
            if self._has_node(root, r"passwordEntry|pinEntry|keyguard_pin_view|lockPattern"):
                # Refuse to type work PIN if SystemUI primary lockscreen appeared instead of work challenge!
                if any(n.attrib.get("package") == "com.android.systemui" for n in root.iter("node")):
                    return False, "primary_keyguard_visible_not_work_challenge"
                work_pin = acc.get_pin()
                if not work_pin:
                    return False, "work_pin_missing"
                if not re.fullmatch(r"[0-9A-Za-z]+", work_pin):
                    return False, "pin_invalid_chars"
                self._shell_stdin(serial, f"input text {shlex.quote(work_pin)}", redact_on_error=True)
                time.sleep(0.5)
                self._shell(serial, "input keyevent KEYCODE_ENTER")
                time.sleep(2.0)
                post_root = self._dump_ui_xml(serial, save_to=None, allow_sdcard_fallback=False)
                if post_root is None or self._has_node(post_root, r"passwordEntry|pinEntry|keyguard_pin_view|lockPattern"):
                    return False, "work_pin_rejected"
            return True, "work_profile_ready"

        cur_uid = self.get_current_user(serial)
        if cur_uid is None:
            return False, "current_user_unknown"
        if cur_uid != acc.android_user_id:
            log.info("[%s] Switching Android user %d -> %d...", acc.name, cur_uid, acc.android_user_id)
            rc, out, _ = self._shell(serial, f"am switch-user {acc.android_user_id}")
            switched = False
            if rc == 0 and "SecurityException" not in out and "Permission Denial" not in out:
                for _ in range(8):
                    time.sleep(1.0)
                    if self.get_current_user(serial) == acc.android_user_id:
                        switched = True
                        break
            if not switched:
                switched = self._switch_multi_user_via_ui(serial, acc.android_user_id, acc.profile_label)
            if not switched:
                return False, f"switch_user_failed({cur_uid}->{acc.android_user_id})"

        ok_unlock, reason = self.unlock_screen(serial, pin=acc.get_pin())
        if not ok_unlock:
            return False, reason
        return True, f"user_{acc.android_user_id}_ready"

    def _ensure_photos_ready(self, serial: str, acc: AccountProfile, dump_path: Path) -> ET.Element | None:
        if not self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id):
            return None
        for attempt in range(3):
            time.sleep(4.0)
            root = self._dump_ui_xml(serial, dump_path)
            if root is None:
                continue
            if self._is_photos_anr(root):
                log.warning("[%s] Google Photos ANR detected (attempt %d/3); restarting Photos...", acc.name, attempt + 1)
                self._shell(serial, f"am force-stop --user {acc.android_user_id} {PHOTOS_PKG} 2>/dev/null || true")
                time.sleep(1.0)
                self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id)
                continue
            if any(n.attrib.get("package") == PHOTOS_PKG for n in root.iter("node")):
                return root
        return None

    def trigger_native_free_up_space(self, serial: str, acc: AccountProfile) -> dict[str, str]:
        """
        Switch to target profile, unlock with PIN if needed, and safely invoke Google Photos native 'Free up space'.
        NEVER executes rm on photos — Google Photos itself guarantees only 100% cloud-verified items are removed.
        """
        dump_path = self.cfg.logs_dir / f"ui_dump_{acc.name}.xml"
        result: dict[str, str] = {"outcome": "unknown", "detail": ""}

        try:
            ok_prof, prof_reason = self.ensure_profile_active(serial, acc)
            if not ok_prof:
                result["outcome"] = prof_reason
                result["detail"] = f"Failed to activate/unlock profile {acc.name}: {prof_reason}"
                return result

            root = self._ensure_photos_ready(serial, acc, dump_path)
            if root is None:
                result["outcome"] = "ui_dump_failed"
                result["detail"] = "Google Photos unavailable or failed UI dump"
                return result

            for _ in range(2):
                if self._has_node(root, r"account_particle_disc|selected_account_disc|og_apd_internal_image_view"):
                    break
                self._shell(serial, "input keyevent KEYCODE_BACK")
                time.sleep(1.5)
                new_root = self._dump_ui_xml(serial, dump_path)
                if new_root is None:
                    result["outcome"] = "ui_dump_failed"
                    result["detail"] = "Failed to refresh UI dump after KEYCODE_BACK (refusing stale tap)"
                    return result
                root = new_root

            ok, info = self._find_and_tap(
                serial,
                root,
                res_id_pattern=r"account_particle_disc|selected_account_disc|og_apd_internal_image_view",
                desc_pattern=r"已登录|Signed in|Account|账号|个人资料|Google Account",
            )
            if not ok:
                result["outcome"] = "avatar_not_found"
                result["detail"] = f"Could not locate Google Photos profile icon; see {dump_path.name}"
                return result
            log.info("[%s] Tapped Photos account icon: %s", acc.name, info)
            time.sleep(2.5)

            root = self._dump_ui_xml(serial, dump_path)
            if root is None:
                result["outcome"] = "ui_dump_failed"
                result["detail"] = "Failed to dump account menu UI"
                return result

            # Verify active Google Photos account email matches acc.google_email (when configured) BEFORE tapping Free up space!
            if acc.google_email:
                menu_strings = " | ".join(
                    f"{n.attrib.get('text', '')} {n.attrib.get('content-desc', '')}"
                    for n in root.iter("node")
                ).lower()
                if acc.google_email.lower() not in menu_strings:
                    result["outcome"] = "account_mismatch"
                    result["detail"] = f"Configured google_email {acc.google_email!r} not visible in Google Photos account menu; refusing Free up space"
                    return result

            ok, info = self._find_and_tap(
                serial,
                root,
                text_pattern=r"释放空间|释放此设备|Free up space",
                desc_pattern=r"释放空间|Free up space",
            )
            if not ok:
                result["outcome"] = "menu_item_not_found"
                result["detail"] = f"Could not find 'Free up space' in Photos menu; see {dump_path.name}"
                return result
            log.info("[%s] Tapped Free up space menu item: %s", acc.name, info)

            expected_fg_uid = 0 if acc.profile_kind == "work" else acc.android_user_id
            confirmed = False
            for _ in range(15):
                time.sleep(3.0)
                cur_uid = self.get_current_user(serial)
                if cur_uid != expected_fg_uid:
                    result["outcome"] = "user_changed_mid_freeup"
                    result["detail"] = f"Android user changed mid-freeup ({cur_uid} != {expected_fg_uid}); aborting before confirm"
                    return result
                root = self._dump_ui_xml(serial, dump_path)
                if root is None:
                    continue
                if self._is_photos_anr(root):
                    result["outcome"] = "photos_anr"
                    result["detail"] = "Google Photos ANR on Free up space screen"
                    return result

                all_texts = " | ".join(
                    n.attrib.get("text", "") for n in root.iter("node") if n.attrib.get("text")
                )
                if re.search(
                    r"没有可释放|无可释放|无需释放|Nothing to free up|No items to remove|all set",
                    all_texts,
                    re.IGNORECASE,
                ):
                    result["outcome"] = "nothing_to_free_up"
                    result["detail"] = f"Google Photos reports nothing ready to free up ({all_texts[:160]})"
                    return result

                ok, info = self._find_and_tap(
                    serial,
                    root,
                    res_id_pattern=r"free_up_button",
                    text_pattern=r"^(释放|Free up)\s+[\d.,]+\s*[KMGT]?B|^从.*移除|^Remove\s+\d+",
                    clickable_only=True,
                )
                if ok:
                    log.info("[%s] Tapped native Free up confirmation: %s", acc.name, info)
                    confirmed = True
                    break

            if not confirmed:
                result["outcome"] = "confirm_button_not_found"
                result["detail"] = f"Timed out waiting for Free up confirmation button; see {dump_path.name}"
                return result

            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                time.sleep(4.0)
                cur_uid = self.get_current_user(serial)
                if cur_uid != expected_fg_uid:
                    result["outcome"] = "user_changed_mid_freeup"
                    result["detail"] = f"Android user changed during cleanup ({cur_uid} != {expected_fg_uid}); aborting"
                    return result
                root = self._dump_ui_xml(serial, dump_path)
                if root is None:
                    continue
                if self._is_photos_anr(root):
                    result["outcome"] = "photos_anr"
                    result["detail"] = "Google Photos ANR during local cleanup"
                    return result

                ok_allow, info_allow = self._find_and_tap(
                    serial,
                    root,
                    text_pattern=r"^(允许|Allow|继续|Continue)$",
                    clickable_only=True,
                    allowed_packages=(
                        PHOTOS_PKG,
                        "com.android.permissioncontroller",
                        "com.google.android.permissioncontroller",
                        "com.android.packageinstaller",
                        "com.android.documentsui",
                    ),
                )
                if ok_allow:
                    log.info("[%s] Tapped permission confirmation: %s", acc.name, info_allow)
                    continue

                completed_title = self._has_node(root, r"free_up_space_completed_title")
                all_texts = " | ".join(
                    n.attrib.get("text", "") for n in root.iter("node") if n.attrib.get("text")
                )
                has_freed_text = bool(re.search(r"已释放|Space freed|freed up", all_texts, re.IGNORECASE))
                if completed_title or has_freed_text:
                    ok_done, info_done = self._find_and_tap(
                        serial,
                        root,
                        res_id_pattern=r"done_button",
                        text_pattern=r"^(完成|Done|知道了|Got it|关闭|Close)$",
                        clickable_only=True,
                        allowed_packages=(PHOTOS_PKG,),
                    )
                    log.info("[%s] Native Free up space completed (%s)", acc.name, info_done or "completed_marker")
                    result["outcome"] = "freed_ok"
                    result["detail"] = f"Native Free up space completed ({info_done or all_texts[:120]})"
                    return result

            result["outcome"] = "freed_timeout"
            result["detail"] = "Confirmed Free up space, waited 300s without seeing completion marker"
            return result
        finally:
            try:
                self._shell(serial, "input keyevent KEYCODE_HOME")
                time.sleep(0.5)
                self._shell(serial, "settings put system screen_brightness 1 2>/dev/null || true")
                self._shell(serial, "input keyevent KEYCODE_SLEEP")
            except Exception:
                pass
