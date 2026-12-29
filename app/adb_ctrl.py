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
BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
USER_INFO_RE = re.compile(r"UserInfo\{(\d+):([^:]+):([0-9a-fA-F]+)\}(.*)")
MEDIASTORE_IMAGE_URI = "content://media/external/images/media"
MEDIASTORE_VIDEO_URI = "content://media/external/video/media"
MEDIASTORE_HELPER_LOCAL = Path(__file__).resolve().parent / "assets" / "mediastore_io.jar"
MEDIASTORE_HELPER_REMOTE = "/data/local/tmp/mediastore_io.jar"
SAFE_MEDIASTORE_VAL_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_VIDEO_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".3gp": "video/3gpp",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".webm": "video/webm",
    ".mts": "video/mp2t",
}
_IMAGE_MIME_BY_EXT = {
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".dng": "image/x-adobe-dng",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _mediastore_relative_path(sync_dir: str) -> str:
    m = re.match(r"^(?:/sdcard|/storage/emulated/\d+)/(.+?)/?$", sync_dir.strip())
    if not m:
        raise ValueError(f"Cannot derive MediaStore relative_path from sync_dir: {sync_dir!r}")
    rel = m.group(1).strip("/") + "/"
    if not SAFE_MEDIASTORE_VAL_RE.fullmatch(rel):
        raise ValueError(f"Unsafe MediaStore relative_path: {rel!r}")
    return rel


def _mediastore_collection_and_mime(remote_name: str) -> tuple[str, str]:
    ext = Path(remote_name).suffix.lower()
    if ext in _VIDEO_MIME_BY_EXT:
        return MEDIASTORE_VIDEO_URI, _VIDEO_MIME_BY_EXT[ext]
    if ext in _IMAGE_MIME_BY_EXT:
        return MEDIASTORE_IMAGE_URI, _IMAGE_MIME_BY_EXT[ext]
    return MEDIASTORE_IMAGE_URI, "image/jpeg"


def _sql_quote_mediastore(val: str) -> str:
    if not SAFE_MEDIASTORE_VAL_RE.fullmatch(val):
        raise ValueError(f"Unsafe MediaStore value: {val!r}")
    return val.replace("'", "''")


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
        self._screen_sizes: dict[str, tuple[int, int]] = {}
        self._helper_ready: set[str] = set()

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

    def _shell_cmd_stdin(
        self,
        serial: str,
        shell_cmd: str,
        stdin_text: str,
        timeout: int = 120,
    ) -> tuple[int, str, str]:
        """Run a non-secret shell command with structured stdin payload via `adb shell -T <cmd>`."""
        res = self._run(
            ["shell", "-T", shell_cmd],
            timeout=timeout,
            serial=serial,
            redact_on_error=False,
            stdin_text=stdin_text,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()

    def self_heal_adb_connection(self, restart_server: bool = False) -> None:
        """Best-effort ADB transport self-healing (reconnect offline; optional local server restart)."""
        try:
            self._run(["reconnect", "offline"], timeout=15)
        except Exception as exc:
            log.debug("adb reconnect offline failed: %s", exc)
        if restart_server and not self.cfg.adb_server_socket:
            try:
                log.warning("Self-healing local ADB server (kill-server -> start-server)...")
                self._run(["kill-server"], timeout=15)
                time.sleep(1.0)
                self._run(["start-server"], timeout=20)
            except Exception as exc:
                log.warning("ADB server restart failed: %s", exc)

    def ensure_wifi_enabled(self, serial: str) -> None:
        """Best-effort self-healing when Pixel 1 Wi-Fi drops transiently."""
        try:
            self._shell(serial, "svc wifi enable", timeout=15)
        except Exception as exc:
            log.debug("svc wifi enable failed: %s", exc)

    def cleanup_device_temp_files(self, serial: str) -> None:
        """Remove orphaned /data/local/tmp and User-0 DCIM/PixelSync_*/.pps_tmp_* transfer leftovers when idle."""
        try:
            self._shell(
                serial,
                "rm -rf /data/local/tmp/.pixel_sync_* /data/local/tmp/pps_xfer_* /data/local/tmp/pps_u0_* /sdcard/DCIM/PixelSync_*/.pps_tmp_*",
                timeout=20,
            )
        except Exception as exc:
            log.debug("cleanup_device_temp_files failed: %s", exc)

    def restart_photos_and_rescan(
        self,
        serial: str,
        acc: AccountProfile,
        remaining_names: list[str] | None = None,
    ) -> None:
        """Self-heal a silently stalled Google Photos backup queue by restarting Photos and nudging MediaScanner."""
        try:
            self._shell(serial, f"am force-stop --user {acc.android_user_id} {PHOTOS_PKG}", timeout=15)
            if remaining_names:
                self.register_media_batch(
                    serial,
                    acc.device_sync_dir,
                    remaining_names[:50],
                    android_user_id=acc.android_user_id,
                )
            time.sleep(1.5)
            self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id, clear_task=True)
            log.info("[%s] Self-healed stalled Google Photos app (force-stop + rescan + relaunch).", acc.name)
        except Exception as exc:
            log.warning("[%s] restart_photos_and_rescan failed: %s", acc.name, exc)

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
            rc_ls, _, err_ls = self._shell(serial, f"ls -d /storage/emulated/{uid}/DCIM 2>&1")
            u["adb_storage_readable"] = rc_ls == 0
            if rc_ls != 0:
                u["adb_storage_err"] = err_ls or "permission_denied"
            ms_rows = self._mediastore_query(serial, uid, MEDIASTORE_IMAGE_URI, "_id=-1", projection="_id")
            u["adb_mediastore_accessible"] = ms_rows is not None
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
        for bat_try in range(2):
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
            if temp_c >= 0:
                break
            if bat_try == 0:
                time.sleep(0.8)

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

    def _mediastore_query(
        self,
        serial: str,
        android_user_id: int,
        collection_uri: str,
        where: str,
        projection: str = "_id:_display_name:_size:is_pending",
    ) -> list[dict[str, str]] | None:
        """Fail-closed MediaStore ContentProvider query for secondary/work users (unrooted Android 10+)."""
        cmd = (
            f"content query --user {android_user_id} --uri {shlex.quote(collection_uri)} "
            f"--projection {shlex.quote(projection)} --where {shlex.quote(where)}"
        )
        rc, out, err = self._shell(serial, cmd, timeout=45)
        combined = f"{out}\n{err}"
        error_markers = (
            "Error",
            "Exception",
            "Permission Denial",
            "Could not find provider",
            "Unknown authority",
            "No provider",
        )
        if rc != 0 or any(m in combined for m in error_markers):
            log.error(
                "MediaStore query failed (uid=%d uri=%s rc=%d): %s",
                android_user_id,
                collection_uri,
                rc,
                (err or out)[:200],
            )
            return None
        if not out or "No result found" in out:
            return []
        rows: list[dict[str, str]] = []
        for line in out.splitlines():
            s = line.strip()
            if not s.startswith("Row:"):
                continue
            m = re.match(r"^Row:\s+\d+\s+(.*)$", s)
            if not m:
                continue
            row: dict[str, str] = {}
            for k, v in re.findall(r"([A-Za-z0-9_]+)=([^,]*)", m.group(1)):
                row[k] = v.strip()
            if row:
                rows.append(row)
        if not rows:
            log.error("MediaStore query returned unparseable non-empty output (uid=%d): %s", android_user_id, out[:200])
            return None
        return rows

    def _mediastore_list_published_map(
        self, serial: str, sync_dir: str, android_user_id: int
    ) -> dict[str, tuple[str, str]] | None:
        rel_path = _mediastore_relative_path(sync_dir)
        where = f"relative_path='{_sql_quote_mediastore(rel_path)}' AND is_pending=0"
        mapping: dict[str, tuple[str, str]] = {}
        for uri in (MEDIASTORE_IMAGE_URI, MEDIASTORE_VIDEO_URI):
            rows = self._mediastore_query(serial, android_user_id, uri, where)
            if rows is None:
                return None
            for r in rows:
                name = r.get("_display_name", "")
                rid = r.get("_id", "")
                if name and rid.isdigit():
                    mapping[name] = (uri, rid)
        return mapping

    def list_device_sync_files(
        self,
        serial: str,
        sync_dir: str,
        create_if_missing: bool = False,
        android_user_id: int = 0,
    ) -> set[str] | None:
        """
        Fail-closed directory/MediaStore listing:
        - User 0: verifies /sdcard parent mounted and lists sync_dir directly.
        - User != 0 (secondary/work): queries Android 10 MediaStore ContentProvider for published files in relative_path.
        """
        if android_user_id != 0:
            mapping = self._mediastore_list_published_map(serial, sync_dir, android_user_id)
            return None if mapping is None else set(mapping.keys())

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
            f"ls -1p {shlex.quote(sync_dir)}",
        )
        if rc != 0:
            raise RuntimeError(f"list device files in {sync_dir} failed: {err}")
        files: set[str] = set()
        for raw_line in out.splitlines():
            name = raw_line.strip()
            if not name or name.endswith("/") or name.startswith(".") or name.endswith(".tmp_sync"):
                continue
            files.add(name)
        return files

    def delete_device_sync_files(
        self,
        serial: str,
        sync_dir: str,
        names: list[str],
        android_user_id: int = 0,
    ) -> tuple[list[str], list[str]]:
        """
        Safely delete ONLY explicitly named temporary copies inside our managed sync_dir (DCIM/PixelSync_*).
        Never touches NAS sources or other device folders. Used by non-blocking cleanup recovery.
        Returns (deleted_names, still_present_names).
        """
        clean_names: list[str] = []
        seen: set[str] = set()
        for raw in names:
            nm = str(raw or "").strip()
            if not nm or "/" in nm or "\\" in nm or nm in (".", "..") or nm in seen:
                continue
            seen.add(nm)
            clean_names.append(nm)
        if not clean_names:
            return [], []

        rel_path = _mediastore_relative_path(sync_dir)
        safe_rel = _sql_quote_mediastore(rel_path)

        if android_user_id != 0:
            for nm in clean_names:
                safe_nm = _sql_quote_mediastore(nm)
                where = f"relative_path='{safe_rel}' AND _display_name='{safe_nm}'"
                ext = Path(nm).suffix.lower()
                primary_uri = MEDIASTORE_VIDEO_URI if ext in (".mov", ".mp4", ".m4v", ".3gp") else MEDIASTORE_IMAGE_URI
                for uri in (primary_uri, "content://media/external/file"):
                    self._shell(
                        serial,
                        f"content delete --user {android_user_id} --uri {shlex.quote(uri)} --where {shlex.quote(where)}",
                        timeout=20,
                    )
        else:
            self._assert_storage_mounted(serial, sync_dir)
            base = sync_dir.rstrip("/")
            # Batch shell rm in chunks of 30 to avoid command-line length limits
            for i in range(0, len(clean_names), 30):
                chunk = clean_names[i : i + 30]
                paths_str = " ".join(shlex.quote(f"{base}/{nm}") for nm in chunk)
                self._shell(serial, f"rm -f {paths_str}", timeout=30)
            for nm in clean_names:
                safe_nm = _sql_quote_mediastore(nm)
                where = f"relative_path='{safe_rel}' AND _display_name='{safe_nm}'"
                self._shell(
                    serial,
                    f"content delete --user 0 --uri content://media/external/file --where {shlex.quote(where)}",
                    timeout=20,
                )

        try:
            remaining_set = self.list_device_sync_files(
                serial,
                sync_dir,
                create_if_missing=False,
                android_user_id=android_user_id,
            )
        except Exception as exc:
            log.warning("Post-delete device sync listing failed (uid=%d): %s", android_user_id, exc)
            return [], clean_names

        if remaining_set is None:
            return [], clean_names
        deleted = [nm for nm in clean_names if nm not in remaining_set]
        still_present = [nm for nm in clean_names if nm in remaining_set]
        return deleted, still_present

    def _ensure_mediastore_helper(self, serial: str) -> None:
        if serial in self._helper_ready:
            return
        if not MEDIASTORE_HELPER_LOCAL.is_file():
            raise RuntimeError(f"Missing MediaStoreIO helper jar: {MEDIASTORE_HELPER_LOCAL}")
        expected_sha = sha256_file(MEDIASTORE_HELPER_LOCAL)
        rc, out, _ = self._shell(serial, f"sha256sum {shlex.quote(MEDIASTORE_HELPER_REMOTE)} 2>/dev/null", timeout=15)
        got_sha = out.split()[0].lower() if rc == 0 and out.split() else ""
        if got_sha != expected_sha.lower():
            res = self._run(["push", str(MEDIASTORE_HELPER_LOCAL), MEDIASTORE_HELPER_REMOTE], timeout=30, serial=serial)
            if res.returncode != 0:
                raise RuntimeError(f"Failed pushing mediastore_io.jar: {res.stderr.strip() or res.stdout.strip()}")
            self._shell(serial, f"chmod 644 {shlex.quote(MEDIASTORE_HELPER_REMOTE)}", timeout=10)
        self._helper_ready.add(serial)

    def _push_file_mediastore(
        self,
        serial: str,
        sync_dir: str,
        local_path: Path,
        remote_name: str,
        android_user_id: int,
        replace_existing: bool = False,
    ) -> None:
        """
        Rootless Android 10+ multi-user media delivery via MediaStore ContentProvider:
        1) Bulk USB `adb push` into `/data/local/tmp/.pixel_sync_xfer_<pid>.tmp` + byte-size verify.
        2) `content insert --user <uid> ... is_pending=1` into target user's DCIM/PixelSync_<acc>/.
        3) Binary-clean on-device MediaStoreIO `write` via `IContentProvider.openFile("com.android.shell", ...)`
           (fixes AOSP Android 10 Content.java callingPackage=null bug).
        4) Atomic publish `content update --user <uid> --uri <uri>/<id> --bind is_pending:i:0`.
        """
        self._ensure_mediastore_helper(serial)
        rel_path = _mediastore_relative_path(sync_dir)
        collection_uri, mime_type = _mediastore_collection_and_mime(remote_name)
        pending_uri = f"{collection_uri}?includePending=1"
        safe_rel = _sql_quote_mediastore(rel_path)
        safe_name = _sql_quote_mediastore(remote_name)
        local_size = local_path.stat().st_size
        local_mtime = int(local_path.stat().st_mtime)
        tmp_remote = f"/data/local/tmp/.pixel_sync_xfer_{os.getpid()}.tmp"

        # Clean up any leftover pending row from an interrupted prior push
        where_pending = f"relative_path='{safe_rel}' AND _display_name='{safe_name}' AND is_pending=1"
        self._shell(
            serial,
            f"content delete --user {android_user_id} --uri {shlex.quote(pending_uri)} --where {shlex.quote(where_pending)}",
            timeout=20,
        )
        if replace_existing:
            where_pub = f"relative_path='{safe_rel}' AND _display_name='{safe_name}' AND is_pending=0"
            self._shell(
                serial,
                f"content delete --user {android_user_id} --uri {shlex.quote(collection_uri)} --where {shlex.quote(where_pub)}",
                timeout=20,
            )

        self._shell(serial, f"rm -f {shlex.quote(tmp_remote)}", timeout=15)
        item_uri = ""
        try:
            res = self._run(["push", str(local_path), tmp_remote], timeout=600, serial=serial)
            if res.returncode != 0:
                raise RuntimeError(f"adb push {remote_name} to tmp failed: {res.stderr.strip() or res.stdout.strip()}")

            rc_s, out_s, err_s = self._shell(serial, f"stat -c %s {shlex.quote(tmp_remote)}")
            first_line = out_s.splitlines()[0].strip() if out_s else ""
            if rc_s != 0 or not first_line.isdigit() or int(first_line) != local_size:
                raise RuntimeError(
                    f"Temp size mismatch after push {remote_name}: local={local_size} remote={first_line!r} err={err_s}"
                )

            local_mtime_ms = local_mtime * 1000
            insert_cmd = (
                f"content insert --user {android_user_id} --uri {shlex.quote(collection_uri)} "
                f"--bind _display_name:s:{shlex.quote(remote_name)} "
                f"--bind mime_type:s:{shlex.quote(mime_type)} "
                f"--bind relative_path:s:{shlex.quote(rel_path)} "
                f"--bind date_modified:l:{local_mtime} "
                f"--bind datetaken:l:{local_mtime_ms} "
                f"--bind is_pending:i:1"
            )
            rc_i, out_i, err_i = self._shell(serial, insert_cmd, timeout=30)
            if rc_i != 0 or "Error" in f"{out_i}\n{err_i}" or "Exception" in f"{out_i}\n{err_i}":
                raise RuntimeError(f"MediaStore insert failed for {remote_name} (uid={android_user_id}): {err_i or out_i}")

            rows = self._mediastore_query(
                serial,
                android_user_id,
                pending_uri,
                f"relative_path='{safe_rel}' AND _display_name='{safe_name}' AND is_pending=1",
                projection="_id",
            )
            row_ids = [int(r["_id"]) for r in (rows or []) if r.get("_id", "").isdigit()]
            if not row_ids:
                raise RuntimeError(f"MediaStore pending row not found after insert for {remote_name} (uid={android_user_id})")
            row_id = max(row_ids)
            item_uri = f"{collection_uri}/{row_id}"

            rc_w, out_w, err_w = self._shell(
                serial,
                f"CLASSPATH={shlex.quote(MEDIASTORE_HELPER_REMOTE)} app_process /system/bin MediaStoreIO "
                f"write {android_user_id} {shlex.quote(item_uri)} {shlex.quote(tmp_remote)}",
                timeout=300,
            )
            if rc_w != 0 or out_w.strip() != f"OK {local_size}":
                raise RuntimeError(
                    f"MediaStoreIO write failed for {remote_name} ({item_uri}): rc={rc_w} out={out_w!r} err={err_w!r}"
                )

            rc_u, out_u, err_u = self._shell(
                serial,
                f"content update --user {android_user_id} --uri {shlex.quote(item_uri)} "
                f"--bind is_pending:i:0 --bind _size:l:{local_size} "
                f"--bind date_modified:l:{local_mtime} --bind datetaken:l:{local_mtime_ms}",
                timeout=30,
            )
            if rc_u != 0 or "Error" in f"{out_u}\n{err_u}" or "Exception" in f"{out_u}\n{err_u}":
                raise RuntimeError(f"MediaStore publish (is_pending=0) failed for {remote_name} ({item_uri}): {err_u or out_u}")
            published_uri = item_uri
            item_uri = ""  # Published cleanly; do not delete in except handler

            # Populate native MediaStore dimensions/orientation/duration via MediaScanner, then restore exact original
            # date_modified (and fallback datetaken if EXIF lacked DateTimeOriginal) so non-EXIF media keeps exact dates.
            try:
                scan_uri = f"file://{sync_dir.rstrip('/')}/{remote_name}"
                self._shell(
                    serial,
                    f"am broadcast --user {android_user_id} -a android.intent.action.MEDIA_SCANNER_SCAN_FILE "
                    f"-d {shlex.quote(scan_uri)} >/dev/null",
                    timeout=20,
                )
                time.sleep(0.25)
                post_rows = self._mediastore_query(
                    serial,
                    android_user_id,
                    collection_uri,
                    f"_id={row_id}",
                    projection="datetaken",
                )
                has_dt = bool(post_rows and str(post_rows[0].get("datetaken", "")).isdigit())
                rebind = f"--bind date_modified:l:{local_mtime}"
                if not has_dt:
                    rebind += f" --bind datetaken:l:{local_mtime_ms}"
                self._shell(
                    serial,
                    f"content update --user {android_user_id} --uri {shlex.quote(published_uri)} {rebind}",
                    timeout=20,
                )
            except Exception as exc:
                log.debug("Post-publish MediaScanner/metadata restore skipped for %s (non-fatal): %s", remote_name, exc)
        except Exception:
            if item_uri:
                try:
                    self._shell(serial, f"content delete --user {android_user_id} --uri {shlex.quote(item_uri)}", timeout=15)
                except Exception:
                    pass
            raise
        finally:
            try:
                self._shell(serial, f"rm -f {shlex.quote(tmp_remote)}", timeout=15)
            except Exception:
                pass

    def push_file(
        self,
        serial: str,
        sync_dir: str,
        local_path: Path,
        remote_name: str,
        android_user_id: int = 0,
        replace_existing: bool = False,
    ) -> None:
        if android_user_id != 0:
            self._push_file_mediastore(
                serial,
                sync_dir,
                local_path,
                remote_name,
                android_user_id=android_user_id,
                replace_existing=replace_existing,
            )
            return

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

    def _chunk_file_pairs(
        self, file_pairs: list[tuple[Path, str]], max_files: int = 25, max_chunk_bytes: int = 150 * 1024 * 1024
    ) -> list[list[tuple[Path, str]]]:
        chunks: list[list[tuple[Path, str]]] = []
        cur: list[tuple[Path, str]] = []
        cur_bytes = 0
        for local_path, remote_name in file_pairs:
            sz = local_path.stat().st_size
            if cur and (len(cur) >= max_files or cur_bytes + sz > max_chunk_bytes):
                chunks.append(cur)
                cur = []
                cur_bytes = 0
            cur.append((local_path, remote_name))
            cur_bytes += sz
        if cur:
            chunks.append(cur)
        return chunks

    def push_files_batch(
        self,
        serial: str,
        sync_dir: str,
        file_pairs: list[tuple[Path, str]],
        android_user_id: int = 0,
        replace_existing: bool = False,
        chunk_files: int = 25,
        account_label: str = "",
    ) -> tuple[list[str], dict[str, str]]:
        """
        High-throughput chunked USB-ADB push preserving 100% of safety & metadata invariants:
        - User != 0 (Android 10 secondary/work): single USB `adb push` per chunk -> single-JVM
          `MediaStoreIO batch-write` -> batched `MEDIA_SCANNER_SCAN_FILE` shell loop -> single-JVM
          `MediaStoreIO batch-fix-dates` (15x-20x faster than per-file ART cold starts).
        - User 0: single USB `adb push` per chunk -> single-shell `stat` size verify + atomic `mv` + `touch -d`.
        Returns (succeeded_remote_names, {failed_remote_name: error_msg}).
        """
        if not file_pairs:
            return [], {}
        succeeded: list[str] = []
        failed: dict[str, str] = {}
        chunks = self._chunk_file_pairs(file_pairs, max_files=max(1, chunk_files))
        total_files = len(file_pairs)
        done_files = 0
        done_bytes = 0
        t_start = time.monotonic()
        tag = f"[{account_label}] " if account_label else ""

        if android_user_id != 0:
            self._ensure_mediastore_helper(serial)
            rel_path = _mediastore_relative_path(sync_dir)
            tmp_dir = f"/data/local/tmp/pps_xfer_{os.getpid()}"
            for chunk in chunks:
                live_chunk: list[tuple[Path, str]] = []
                for lp, rname in chunk:
                    if not lp.is_file():
                        failed[rname] = "staging_file_missing"
                    else:
                        live_chunk.append((lp, rname))
                if not live_chunk:
                    done_files += len(chunk)
                    continue
                self._shell(serial, f"rm -rf {shlex.quote(tmp_dir)} && mkdir -p {shlex.quote(tmp_dir)}", timeout=20)
                try:
                    # 1) Push entire chunk in one USB burst (filenames in staging are already flat unique output_names)
                    local_args = [str(lp) for lp, _ in live_chunk]
                    res_p = self._run(["push", *local_args, f"{tmp_dir}/"], timeout=600, serial=serial)
                    if res_p.returncode != 0:
                        raise RuntimeError(f"chunk adb push failed: {res_p.stderr.strip() or res_p.stdout.strip()}")

                    # 2) Build TSV manifest for single-JVM MediaStoreIO batch-write
                    manifest_lines: list[str] = []
                    meta_by_name: dict[str, tuple[int, int, int]] = {}
                    for lp, rname in live_chunk:
                        st = lp.stat()
                        sz = st.st_size
                        mtime_sec = int(st.st_mtime)
                        mtime_ms = mtime_sec * 1000
                        col_uri, mime_type = _mediastore_collection_and_mime(rname)
                        tmp_remote = f"{tmp_dir}/{lp.name}"
                        rep_flag = "1" if replace_existing else "0"
                        manifest_lines.append(
                            f"{rname}\t{col_uri}\t{rel_path}\t{mime_type}\t{sz}\t{mtime_sec}\t{mtime_ms}\t{tmp_remote}\t{rep_flag}"
                        )
                        meta_by_name[rname] = (sz, mtime_sec, mtime_ms)

                    rc_bw, out_bw, err_bw = self._shell_cmd_stdin(
                        serial,
                        f"CLASSPATH={shlex.quote(MEDIASTORE_HELPER_REMOTE)} app_process /system/bin MediaStoreIO batch-write {android_user_id}",
                        stdin_text="\n".join(manifest_lines) + "\n",
                        timeout=600,
                    )
                    if rc_bw != 0 and not out_bw.strip():
                        raise RuntimeError(f"MediaStoreIO batch-write rc={rc_bw} err={err_bw[:200]}")

                    chunk_ok_uris: list[tuple[str, str]] = []
                    seen_names: set[str] = set()
                    for line in out_bw.splitlines():
                        parts = line.strip().split("\t")
                        if len(parts) >= 4 and parts[0] == "OK":
                            rname, item_uri = parts[1], parts[3]
                            seen_names.add(rname)
                            succeeded.append(rname)
                            chunk_ok_uris.append((rname, item_uri))
                            done_bytes += meta_by_name.get(rname, (0, 0, 0))[0]
                        elif len(parts) >= 3 and parts[0] == "ERR":
                            rname = parts[1]
                            seen_names.add(rname)
                            failed[rname] = parts[2]
                    for _, rname in live_chunk:
                        if rname not in seen_names:
                            failed[rname] = f"missing batch-write status (rc={rc_bw})"

                    # 3) Batched MediaScanner broadcast + single-JVM date_modified/datetaken restore
                    if chunk_ok_uris:
                        try:
                            scan_cmds = [
                                f"am broadcast --user {android_user_id} -a android.intent.action.MEDIA_SCANNER_SCAN_FILE "
                                f"-d {shlex.quote('file://' + sync_dir.rstrip('/') + '/' + rn)} >/dev/null"
                                for rn, _ in chunk_ok_uris
                            ]
                            self._shell(serial, "; ".join(scan_cmds), timeout=max(60, len(chunk_ok_uris) * 3))
                            time.sleep(0.35)
                            fix_lines = [
                                f"{rn}\t{uri}\t{meta_by_name[rn][1]}\t{meta_by_name[rn][2]}"
                                for rn, uri in chunk_ok_uris
                                if rn in meta_by_name
                            ]
                            self._shell_cmd_stdin(
                                serial,
                                f"CLASSPATH={shlex.quote(MEDIASTORE_HELPER_REMOTE)} app_process /system/bin MediaStoreIO batch-fix-dates {android_user_id}",
                                stdin_text="\n".join(fix_lines) + "\n",
                                timeout=180,
                            )
                        except Exception as exc:
                            log.debug("Batched MediaScanner/date restore warning (non-fatal): %s", exc)
                except Exception as exc:
                    log.warning("%sChunked MediaStore push error (%s); falling back to per-file push for %d file(s).", tag, exc, len(chunk))
                    for lp, rname in chunk:
                        if rname in succeeded or rname in failed:
                            continue
                        try:
                            self.push_file(serial, sync_dir, lp, rname, android_user_id=android_user_id, replace_existing=replace_existing)
                            succeeded.append(rname)
                            done_bytes += lp.stat().st_size
                        except Exception as fexc:
                            failed[rname] = str(fexc)
                finally:
                    try:
                        self._shell(serial, f"rm -rf {shlex.quote(tmp_dir)}", timeout=20)
                    except Exception:
                        pass

                done_files += len(chunk)
                elapsed = max(0.1, time.monotonic() - t_start)
                if total_files > chunk_files or done_files == total_files:
                    log.info(
                        "%sPush progress (user %d): %d/%d (%.1f%%, %.2f MB/s)",
                        tag,
                        android_user_id,
                        done_files,
                        total_files,
                        (done_files * 100.0) / total_files,
                        (done_bytes / (1024 * 1024)) / elapsed,
                    )
            return succeeded, failed

        # User 0: chunked USB push into hidden temp dir + single-shell size verify + mv + touch
        self.ensure_sync_dir(serial, sync_dir)
        self._shell(serial, f"rm -rf {shlex.quote(sync_dir)}/.pps_tmp_*", timeout=20)
        tmp_dir = f"{sync_dir}/.pps_tmp_{os.getpid()}"
        for chunk in chunks:
            live_chunk_u0: list[tuple[Path, str]] = []
            for lp, rname in chunk:
                if not lp.is_file():
                    failed[rname] = "staging_file_missing"
                else:
                    live_chunk_u0.append((lp, rname))
            if not live_chunk_u0:
                done_files += len(chunk)
                continue
            self._shell(serial, f"rm -rf {shlex.quote(tmp_dir)} && mkdir -p {shlex.quote(tmp_dir)}", timeout=20)
            try:
                local_args = [str(lp) for lp, _ in live_chunk_u0]
                res_p = self._run(["push", *local_args, f"{tmp_dir}/"], timeout=600, serial=serial)
                if res_p.returncode != 0:
                    raise RuntimeError(f"chunk adb push failed: {res_p.stderr.strip() or res_p.stdout.strip()}")

                script_lines: list[str] = []
                size_by_name: dict[str, int] = {}
                for lp, rname in live_chunk_u0:
                    st = lp.stat()
                    sz = st.st_size
                    mtime_sec = int(st.st_mtime)
                    size_by_name[rname] = sz
                    src_q = shlex.quote(f"{tmp_dir}/{lp.name}")
                    dst_q = shlex.quote(f"{sync_dir}/{rname}")
                    rname_q = shlex.quote(rname)
                    script_lines.append(
                        f'if [ "$(stat -c %s {src_q} 2>/dev/null)" = "{sz}" ] && mv {src_q} {dst_q}; then '
                        f'(touch -d @{mtime_sec} {dst_q} 2>/dev/null || true); printf "OK\\t%s\\n" {rname_q}; '
                        f'else rm -f {src_q}; printf "ERR\\t%s\\tsize_or_mv_failed\\n" {rname_q}; fi'
                    )
                rc_mv, out_mv, _ = self._shell(serial, "\n".join(script_lines), timeout=180)
                seen_u0: set[str] = set()
                for line in out_mv.splitlines():
                    parts = line.strip().split("\t")
                    if len(parts) >= 2 and parts[0] == "OK":
                        seen_u0.add(parts[1])
                        succeeded.append(parts[1])
                        done_bytes += size_by_name.get(parts[1], 0)
                    elif len(parts) >= 3 and parts[0] == "ERR":
                        seen_u0.add(parts[1])
                        failed[parts[1]] = parts[2]
                for _, rname in live_chunk_u0:
                    if rname not in seen_u0:
                        failed[rname] = f"missing mv status (rc={rc_mv})"
            except Exception as exc:
                log.warning("%sChunked User-0 push error (%s); falling back to per-file push for %d file(s).", tag, exc, len(chunk))
                for lp, rname in chunk:
                    if rname in succeeded or rname in failed:
                        continue
                    try:
                        self.push_file(serial, sync_dir, lp, rname, android_user_id=0, replace_existing=replace_existing)
                        succeeded.append(rname)
                        done_bytes += lp.stat().st_size
                    except Exception as fexc:
                        failed[rname] = str(fexc)
            finally:
                try:
                    self._shell(serial, f"rm -rf {shlex.quote(tmp_dir)}", timeout=20)
                except Exception:
                    pass

            done_files += len(chunk)
            elapsed = max(0.1, time.monotonic() - t_start)
            if total_files > chunk_files or done_files == total_files:
                log.info(
                    "%sPush progress (user 0): %d/%d (%.1f%%, %.2f MB/s)",
                    tag,
                    done_files,
                    total_files,
                    (done_files * 100.0) / total_files,
                    (done_bytes / (1024 * 1024)) / elapsed,
                )
        return succeeded, failed

    def verify_pushed_hashes(
        self,
        serial: str,
        sync_dir: str,
        expected_hashes: dict[str, str],
        android_user_id: int = 0,
    ) -> list[str] | None:
        """
        Verify SHA-256 of pushed files on device.
        - User 0: batched `sha256sum` on sync_dir.
        - User != 0: on-device `content read --user <uid> --uri <uri>/<id> | sha256sum` (binary-clean, zero USB readback).
        Fail-closed: returns None if expected_hashes is empty or verification tool/MediaStore fails.
        """
        if not expected_hashes:
            return None
        if android_user_id != 0:
            try:
                self._ensure_mediastore_helper(serial)
            except Exception as exc:
                log.error("MediaStoreIO helper unavailable during SHA-256 verification (uid=%d): %s", android_user_id, exc)
                return None
            mapping = self._mediastore_list_published_map(serial, sync_dir, android_user_id)
            if mapping is None:
                log.error("MediaStore listing failed during SHA-256 verification (uid=%d); refusing fail-open pass", android_user_id)
                return None
            mismatched_ms: list[str] = []
            present_items: list[tuple[str, str, str]] = []
            for name, exp_sha in expected_hashes.items():
                entry = mapping.get(name)
                if entry is None:
                    mismatched_ms.append(name)
                    continue
                uri, rid = entry
                present_items.append((name, f"{uri}/{rid}", exp_sha.lower()))

            if len(present_items) > 1:
                for i in range(0, len(present_items), 200):
                    chunk = present_items[i : i + 200]
                    manifest = "\n".join(f"{nm}\t{u}" for nm, u, _ in chunk) + "\n"
                    rc, out, err = self._shell_cmd_stdin(
                        serial,
                        f"CLASSPATH={shlex.quote(MEDIASTORE_HELPER_REMOTE)} app_process /system/bin MediaStoreIO batch-sha256 {android_user_id}",
                        stdin_text=manifest,
                        timeout=max(180, len(chunk) * 3),
                    )
                    if rc != 0 and not out.strip():
                        log.error(
                            "MediaStoreIO batch-sha256 failed (uid=%d rc=%d err=%s); refusing fail-open pass",
                            android_user_id,
                            rc,
                            err[:160],
                        )
                        return None
                    got_map: dict[str, str] = {}
                    err_names: set[str] = set()
                    for line in out.splitlines():
                        parts = line.strip().split("\t")
                        if len(parts) >= 3 and parts[0] == "OK" and SHA256_HEX_RE.fullmatch(parts[2].lower()):
                            got_map[parts[1]] = parts[2].lower()
                        elif len(parts) >= 3 and parts[0] == "ERR":
                            log.warning("MediaStoreIO batch-sha256 item error for %s (%s); marking mismatched for targeted re-push.", parts[1], parts[2])
                            err_names.add(parts[1])
                    if len(got_map) + len(err_names) != len(chunk) or (len(err_names) == len(chunk) and len(chunk) > 1):
                        log.error(
                            "MediaStoreIO batch-sha256 incomplete/all-failed (ok=%d err=%d total=%d); refusing fail-open pass",
                            len(got_map),
                            len(err_names),
                            len(chunk),
                        )
                        return None
                    for nm, _, exp_sha in chunk:
                        if nm in err_names or got_map.get(nm) != exp_sha:
                            mismatched_ms.append(nm)
                return mismatched_ms

            for name, full_uri, exp_sha in present_items:
                rc, out, err = self._shell(
                    serial,
                    f"CLASSPATH={shlex.quote(MEDIASTORE_HELPER_REMOTE)} app_process /system/bin MediaStoreIO "
                    f"sha256 {android_user_id} {shlex.quote(full_uri)}",
                    timeout=180,
                )
                digest = out.strip().splitlines()[-1].strip().lower() if out.strip() else ""
                if rc != 0 or not SHA256_HEX_RE.fullmatch(digest):
                    log.error(
                        "MediaStoreIO sha256 failed for %s (uid=%d rc=%d err=%s); refusing fail-open pass",
                        name,
                        android_user_id,
                        rc,
                        err[:120],
                    )
                    return None
                if digest != exp_sha:
                    mismatched_ms.append(name)
            return mismatched_ms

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
        if android_user_id != 0 or not remote_names:
            # MediaStore is_pending=0 already publishes and indexes files for secondary/work users
            return
        for i in range(0, len(remote_names), 50):
            chunk = remote_names[i : i + 50]
            cmds = [
                f"am broadcast --user 0 -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {shlex.quote('file://' + sync_dir + '/' + name)} >/dev/null"
                for name in chunk
            ]
            try:
                self._shell(serial, "; ".join(cmds), timeout=max(60, len(chunk) * 3))
            except RuntimeError as exc:
                log.warning("Batched MEDIA_SCANNER_SCAN_FILE timed out (%d files, non-fatal): %s", len(chunk), exc)

    def _launch_app(self, serial: str, pkg: str, android_user_id: int = 0, clear_task: bool = False) -> bool:
        """
        Launch an app strictly for `android_user_id`:
        1) Resolve exact launcher component via `cmd package resolve-activity --brief --user <uid> <pkg>`
           and invoke `am start --user <uid> -n <component>` (optionally with `--activity-clear-task`).
        2) Fall back to `monkey` ONLY after verifying current foreground user == android_user_id.
        """
        rc_r, out_r, _ = self._shell(
            serial,
            f"cmd package resolve-activity --brief --user {android_user_id} {shlex.quote(pkg)} | tail -n 1",
        )
        comp = out_r.strip()
        if rc_r == 0 and "/" in comp and "No activity" not in comp:
            extra = " --activity-clear-task" if clear_task else ""
            rc_s, out_s, _ = self._shell(serial, f"am start --user {android_user_id} -n {shlex.quote(comp)}{extra}")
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

    def _get_screen_size(self, serial: str) -> tuple[int, int]:
        if serial in self._screen_sizes:
            return self._screen_sizes[serial]
        rc, out, _ = self._shell(serial, "wm size", timeout=10)
        m = re.search(r"(\d+)x(\d+)", out)
        if rc == 0 and m:
            sz = (int(m.group(1)), int(m.group(2)))
            self._screen_sizes[serial] = sz
            return sz
        return (1080, 1920)

    def set_display_power(self, serial: str, on: bool) -> bool:
        """
        scrcpy-style physical OLED display power control via SurfaceControl.setDisplayPowerMode:
        - on=False (mode 0, POWER_MODE_OFF): turns physical display completely OFF (zero heat) WITHOUT locking keyguard.
        - on=True  (mode 2, POWER_MODE_NORMAL): restores normal display power.
        """
        mode = 2 if on else 0
        try:
            self._ensure_mediastore_helper(serial)
            rc, out, _ = self._shell(
                serial,
                f"CLASSPATH={shlex.quote(MEDIASTORE_HELPER_REMOTE)} app_process /system/bin MediaStoreIO display {mode}",
                timeout=15,
            )
            return rc == 0 and f"DISPLAY_MODE {mode}" in out
        except Exception as exc:
            log.debug("set_display_power(%s) unavailable: %s", on, exc)
            return False

    def _apply_low_heat_display(self, serial: str, android_user_id: int | None = None, power_off: bool = True) -> None:
        """Disable auto-lock/timeout while plugged in and physically power off OLED panel (scrcpy mode) for zero display heat."""
        uflag = f"--user {android_user_id} " if android_user_id is not None else ""
        self._shell(
            serial,
            f"settings put global stay_on_while_plugged_in 7 2>/dev/null; "
            f"settings {uflag}put system screen_brightness_mode 0 2>/dev/null; "
            f"settings {uflag}put system screen_brightness 1 2>/dev/null; "
            f"settings {uflag}put system screen_off_timeout 2147483647 2>/dev/null; "
            f"settings {uflag}put secure lock_screen_lock_after_timeout 2147483647 2>/dev/null; "
            f"settings {uflag}put secure doze_always_on 0 2>/dev/null; "
            f"settings {uflag}put secure wake_gesture_enabled 0 2>/dev/null || true",
            timeout=15,
        )
        if power_off:
            self.set_display_power(serial, on=False)

    def nudge_photos_foreground(self, serial: str, acc: AccountProfile) -> None:
        self._apply_low_heat_display(serial, android_user_id=acc.android_user_id, power_off=False)
        self._shell(serial, "input keyevent KEYCODE_WAKEUP")
        time.sleep(0.5)
        self.set_display_power(serial, on=False)
        self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id)
        time.sleep(2.0)
        if not self.set_display_power(serial, on=False):
            self._shell(serial, "input keyevent KEYCODE_SLEEP")

    def pause_photos_for_cooling(self, serial: str, android_user_id: int = 0) -> None:
        self._shell(serial, f"am force-stop --user {android_user_id} {PHOTOS_PKG} 2>/dev/null || true")
        self._apply_low_heat_display(serial, android_user_id=android_user_id, power_off=True)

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

    def _dump_ui_xml_with_retry(
        self,
        serial: str,
        save_to: Path | None = None,
        retries: int = 3,
        delay_sec: float = 1.5,
    ) -> ET.Element | None:
        """Retry transient uiautomator dump misses; clears wedged uiautomator processes between retries."""
        for attempt in range(max(1, retries)):
            root = self._dump_ui_xml(serial, save_to)
            if root is not None:
                return root
            if attempt + 1 < retries:
                try:
                    self._shell(serial, "pkill -f uiautomator 2>/dev/null || true", timeout=10)
                except Exception:
                    pass
                time.sleep(delay_sec)
        return None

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
        _, out3, _ = self._shell(serial, "dumpsys trust | grep -E '\\(current\\).*deviceLocked=' | head -n 1")
        if not out3:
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
        """Unlock swipe or PIN lockscreen with OLED physically powered off (scrcpy mode) to prevent display heat."""
        self._apply_low_heat_display(serial, power_off=False)
        self._shell(serial, "input keyevent KEYCODE_WAKEUP")
        time.sleep(0.8)
        self.set_display_power(serial, on=False)
        if not self._is_keyguard_locked(serial):
            return True, "already_unlocked"

        self._shell(serial, "wm dismiss-keyguard")
        time.sleep(1.0)
        if not self._is_keyguard_locked(serial):
            return True, "dismissed_keyguard"

        w, h = self._get_screen_size(serial)
        swipe_cmd = f"input swipe {w // 2} {int(h * 0.85)} {w // 2} {int(h * 0.22)} 300"
        self._shell(serial, swipe_cmd)
        time.sleep(1.2)
        if not self._is_keyguard_locked(serial):
            return True, "swipe_unlocked"

        if not pin:
            return False, "pin_missing"

        if not re.fullmatch(r"[0-9A-Za-z]+", pin):
            return False, "pin_invalid_chars"

        # Verify keyguard PIN screen is ACTUALLY focused before typing PIN (in-memory dump only, /data/local/tmp only!)
        pre_root = self._dump_ui_xml(serial, save_to=None, allow_sdcard_fallback=False)
        if pre_root is not None:
            has_keyguard_pkg = any(n.attrib.get("package") == "com.android.systemui" for n in pre_root.iter("node"))
            has_pin_ui = self._has_node(pre_root, r"pinEntry|keyguard_pin_view|passwordEntry|lockPattern|key0|key1")
            if not (has_keyguard_pkg and has_pin_ui):
                # Retry swipe once in case keyguard bouncer animated slowly after user switch
                self._shell(serial, swipe_cmd)
                time.sleep(1.2)
                if not self._is_keyguard_locked(serial):
                    return True, "unlocked_before_pin"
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

        # Poll up to 8s to absorb Android 10 FBE credential decryption on first secondary-user unlock
        for _ in range(8):
            time.sleep(1.0)
            if not self._is_keyguard_locked(serial):
                return True, "pin_unlocked"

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
                for _ in range(5):
                    time.sleep(1.0)
                    if not self._is_keyguard_locked(serial):
                        return True, "pin_unlocked"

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
        if not self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id, clear_task=True):
            return None
        for attempt in range(3):
            time.sleep(4.0)
            root = self._dump_ui_xml(serial, dump_path)
            if root is None:
                try:
                    self._shell(serial, "pkill -f uiautomator 2>/dev/null || true", timeout=10)
                except Exception:
                    pass
                continue
            if self._is_photos_anr(root):
                log.warning("[%s] Google Photos ANR detected (attempt %d/3); restarting Photos...", acc.name, attempt + 1)
                self._shell(serial, f"am force-stop --user {acc.android_user_id} {PHOTOS_PKG} 2>/dev/null || true")
                time.sleep(1.0)
                self._launch_app(serial, PHOTOS_PKG, android_user_id=acc.android_user_id, clear_task=True)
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

            for _ in range(3):
                if self._has_node(root, r"account_particle_disc|selected_account_disc|og_apd_internal_image_view"):
                    break
                ok_neg, info_neg = self._find_and_tap(
                    serial,
                    root,
                    res_id_pattern=r"negative_button|dismiss_button|skip_button|close_button",
                    text_pattern=r"^(以后再说|暂不|不了|跳过|Not now|No thanks|Skip|Dismiss)$",
                    clickable_only=True,
                    allowed_packages=(PHOTOS_PKG,),
                )
                if ok_neg:
                    log.info("[%s] Dismissed Google Photos dialog/subscreen: %s", acc.name, info_neg)
                    time.sleep(2.0)
                else:
                    self._shell(serial, "input keyevent KEYCODE_BACK")
                    time.sleep(1.5)
                new_root = self._dump_ui_xml_with_retry(serial, dump_path, retries=3, delay_sec=1.5)
                if new_root is None:
                    result["outcome"] = "ui_dump_failed"
                    result["detail"] = "Failed to refresh UI dump after dismissing dialog/back (refusing stale tap)"
                    return result
                if not any(n.attrib.get("package") == PHOTOS_PKG for n in new_root.iter("node")):
                    relaunched = self._ensure_photos_ready(serial, acc, dump_path)
                    if relaunched is None:
                        result["outcome"] = "ui_dump_failed"
                        result["detail"] = "Google Photos exited after back press and failed to relaunch"
                        return result
                    new_root = relaunched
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

            root = self._dump_ui_xml_with_retry(serial, dump_path, retries=3, delay_sec=1.5)
            if root is None:
                result["outcome"] = "ui_dump_failed"
                result["detail"] = "Failed to dump account menu UI"
                return result

            # Verify active Google Photos account email matches acc.google_email (when configured) BEFORE tapping Free up space!
            menu_strings = " | ".join(
                f"{n.attrib.get('text', '')} {n.attrib.get('content-desc', '')}"
                for n in root.iter("node")
            )
            if acc.google_email:
                if acc.google_email.lower() not in menu_strings.lower():
                    result["outcome"] = "account_mismatch"
                    result["detail"] = f"Configured google_email {acc.google_email!r} not visible in Google Photos account menu; refusing Free up space"
                    return result

            backup_complete_verified = bool(
                re.search(r"备份已完成|已完成备份|Backup complete", menu_strings, re.IGNORECASE)
            ) and not bool(
                re.search(
                    r"正在备份|准备备份|等待.*备份|已暂停|备份已关闭|Backing up|Preparing backup|Waiting for|Backup paused|Backup is off",
                    menu_strings,
                    re.IGNORECASE,
                )
            )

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
            saw_progress = False
            last_progress_text = ""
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

                # Handle Google Photos already running Free up space directly (skips confirm button!)
                has_progress_node = self._has_node(root, r"free_up_space_progress_text")
                if has_progress_node or re.search(
                    r"正在释放此设备的空间|正在释放空间|Freeing up space|Freeing up\s+[\d.,]+",
                    all_texts,
                    re.IGNORECASE,
                ):
                    log.info("[%s] Native Free up space is already in progress (%s)", acc.name, all_texts[:120])
                    confirmed = True
                    saw_progress = True
                    last_progress_text = all_texts
                    break

                # Handle already-completed screen (e.g., background free-up just finished)
                if self._has_node(root, r"free_up_space_completed_title") or re.search(
                    r"已释放|Space freed|freed up",
                    all_texts,
                    re.IGNORECASE,
                ):
                    ok_done, info_done = self._find_and_tap(
                        serial,
                        root,
                        res_id_pattern=r"done_button",
                        text_pattern=r"^(完成|Done|知道了|Got it|关闭|Close)$",
                        clickable_only=True,
                        allowed_packages=(PHOTOS_PKG,),
                    )
                    log.info("[%s] Native Free up space already completed (%s)", acc.name, info_done or "completed_marker")
                    result["outcome"] = "freed_ok"
                    result["detail"] = f"Native Free up space completed ({info_done or all_texts[:120]})"
                    return result

                if re.search(
                    r"没有可释放|无可释放|无需释放|Nothing to free up|No items to remove|all set",
                    all_texts,
                    re.IGNORECASE,
                ):
                    if backup_complete_verified:
                        log.info(
                            "[%s] Free up space reported nothing ready despite 'Backup complete'; "
                            "falling back to Google Photos native Camera -> Delete from device...",
                            acc.name,
                        )
                        fb_res = self._native_delete_from_device_in_camera(
                            serial,
                            acc,
                            dump_path,
                            expected_fg_uid=expected_fg_uid,
                        )
                        if fb_res["outcome"] == "freed_ok":
                            return fb_res
                        if fb_res["outcome"] in ("user_changed_mid_freeup", "photos_anr"):
                            return fb_res
                        log.info("[%s] Native Delete-from-device fallback did not delete items: %s", acc.name, fb_res)
                    result["outcome"] = "nothing_to_free_up"
                    result["detail"] = f"Google Photos reports nothing ready to free up ({all_texts[:160]})"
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
                    log.info("[%s] Tapped pre-confirm permission dialog: %s", acc.name, info_allow)
                    continue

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

            # Adaptive progress-aware completion wait: base 300s idle window, extended up to 900s hard cap
            # whenever Google Photos' progress indicator visibly advances on large multi-GB deletions.
            start_wait = time.monotonic()
            hard_deadline = start_wait + 900
            idle_deadline = start_wait + 300
            while time.monotonic() < min(hard_deadline, idle_deadline):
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
                    idle_deadline = max(idle_deadline, time.monotonic() + 300)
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

                in_progress_now = self._has_node(root, r"free_up_space_progress_text") or bool(
                    re.search(r"正在释放此设备的空间|正在释放空间|Freeing up space", all_texts, re.IGNORECASE)
                )
                if in_progress_now:
                    saw_progress = True
                    if all_texts != last_progress_text:
                        last_progress_text = all_texts
                        idle_deadline = max(idle_deadline, time.monotonic() + 300)
                        log.info("[%s] Native Free up progress update: %s", acc.name, all_texts[:120])
                    continue

                # If we previously observed Google Photos' authentic Free up progress screen and it has now
                # cleanly dismissed back to the Photos main tabs, hand off to bounded post-freeup settlement.
                if saw_progress and (self._has_node(root, r"tab_photos") or self._has_node(root, r"tab_collections")):
                    log.info("[%s] Native Free up progress screen returned cleanly to Photos home; entering post-freeup settle.", acc.name)
                    result["outcome"] = "freed_ok"
                    result["detail"] = "Native Free up space completed/background-handed-off back to Photos home"
                    return result

            result["outcome"] = "freed_timeout"
            result["detail"] = "Confirmed Free up space, waited without seeing completion marker"
            return result
        finally:
            try:
                self._shell(serial, "input keyevent KEYCODE_HOME")
                time.sleep(0.5)
                if not self.set_display_power(serial, on=False):
                    self._shell(serial, "input keyevent KEYCODE_SLEEP")
            except Exception:
                pass

    def _native_delete_from_device_in_camera(
        self,
        serial: str,
        acc: AccountProfile,
        dump_path: Path,
        expected_fg_uid: int,
        max_rounds: int = 60,
        timeout_sec: float = 300.0,
    ) -> dict[str, str]:
        """
        Fail-closed Google Photos native fallback when 'Free up space' skips recently added (<30d) photos
        even though Account Menu already confirmed 'Backup complete':
        Navigates to Collections -> Camera (verified auto-backup ON), selects visible day groups via
        [end_checkmark], opens [actionbar_overflow] (NEVER [move_to_trash]), and taps exact
        '从设备中删除' / 'Delete from device'. Google Photos itself hides 'Delete from device' whenever
        any selected item is not 100% cloud-backed-up, preserving zero-data-loss guarantees.
        """
        self._shell(
            serial,
            f"am start --user {acc.android_user_id} -n {PHOTOS_PKG}/.home.HomeActivity --activity-clear-task",
            timeout=20,
        )
        time.sleep(2.5)

        if self.get_current_user(serial) != expected_fg_uid:
            return {"outcome": "user_changed_mid_freeup", "detail": "Android user changed before Camera fallback"}

        root = self._dump_ui_xml_with_retry(serial, dump_path, retries=3, delay_sec=1.5)
        if root is None:
            return {"outcome": "ui_dump_failed", "detail": "Failed to dump Google Photos Home for Camera fallback"}
        if self._is_photos_anr(root):
            return {"outcome": "photos_anr", "detail": "Google Photos ANR on Home before Camera fallback"}

        home_texts = " | ".join(n.attrib.get("text", "") for n in root.iter("node") if n.attrib.get("text"))
        if re.search(r"正在备份|准备备份|Backing up|Preparing backup", home_texts, re.IGNORECASE):
            return {"outcome": "nothing_to_free_up", "detail": f"Home shows active backup ({home_texts[:120]})"}

        ok_col, info_col = self._find_and_tap(
            serial,
            root,
            res_id_pattern=r"tab_collections",
            text_pattern=r"^(合集|Collections|媒体库|Library)$",
            allowed_packages=(PHOTOS_PKG,),
        )
        if not ok_col:
            return {"outcome": "nothing_to_free_up", "detail": "Could not locate Collections tab for Camera fallback"}
        log.info("[%s] Camera fallback tapped Collections tab: %s", acc.name, info_col)
        time.sleep(2.0)

        root = self._dump_ui_xml_with_retry(serial, dump_path, retries=3, delay_sec=1.5)
        if root is None:
            return {"outcome": "ui_dump_failed", "detail": "Failed to dump Collections tab"}

        ok_cam, info_cam = self._find_and_tap(
            serial,
            root,
            text_pattern=r"^(相机|Camera)$",
            allowed_packages=(PHOTOS_PKG,),
        )
        if not ok_cam:
            w, h = self._get_screen_size(serial)
            self._shell(serial, f"input swipe {w // 2} {int(h * 0.72)} {w // 2} {int(h * 0.30)} 300", timeout=10)
            time.sleep(1.5)
            root = self._dump_ui_xml(serial, dump_path)
            if root is not None:
                ok_cam, info_cam = self._find_and_tap(
                    serial,
                    root,
                    text_pattern=r"^(相机|Camera)$",
                    allowed_packages=(PHOTOS_PKG,),
                )
        if not ok_cam:
            return {"outcome": "nothing_to_free_up", "detail": "Could not locate Camera folder in Collections"}
        log.info("[%s] Camera fallback entered Camera folder: %s", acc.name, info_cam)
        time.sleep(2.5)

        root = self._dump_ui_xml_with_retry(serial, dump_path, retries=3, delay_sec=1.5)
        if root is None:
            return {"outcome": "ui_dump_failed", "detail": "Failed to dump Camera folder UI"}
        if self._is_photos_anr(root):
            return {"outcome": "photos_anr", "detail": "Google Photos ANR inside Camera folder"}

        in_camera = any(
            re.search(r"local_folders_standard_title", n.attrib.get("resource-id", ""), re.IGNORECASE)
            and re.fullmatch(r"相机|Camera", n.attrib.get("text", "").strip(), re.IGNORECASE)
            for n in root.iter("node")
        )
        if not in_camera:
            return {"outcome": "nothing_to_free_up", "detail": "Camera folder title not verified; aborting fail-closed"}

        for n in root.iter("node"):
            if re.search(r"autobackup_folder_switch_icon", n.attrib.get("resource-id", ""), re.IGNORECASE):
                if n.attrib.get("checked") != "true":
                    return {"outcome": "nothing_to_free_up", "detail": "Camera auto-backup switch is OFF; refusing Delete from device"}

        screen_w, screen_h = self._get_screen_size(serial)
        deadline = time.monotonic() + timeout_sec
        deleted_rounds = 0
        single_probe_mode = False
        skipped_on_viewport: set[tuple[int, int]] = set()
        scroll_attempts = 0
        max_scroll_attempts = 6

        def _clear_action_mode() -> None:
            close_root = self._dump_ui_xml(serial, dump_path)
            if close_root is not None and self._has_node(close_root, r"action_mode_close_button"):
                self._find_and_tap(
                    serial,
                    close_root,
                    res_id_pattern=r"action_mode_close_button",
                    allowed_packages=(PHOTOS_PKG,),
                )
                time.sleep(0.6)

        for _round in range(max_rounds):
            if time.monotonic() >= deadline:
                break
            if self.get_current_user(serial) != expected_fg_uid:
                return {"outcome": "user_changed_mid_freeup", "detail": "Android user changed during Camera Delete-from-device"}

            root = self._dump_ui_xml(serial, dump_path)
            if root is None:
                time.sleep(1.0)
                root = self._dump_ui_xml(serial, dump_path)
                if root is None:
                    break
            if self._is_photos_anr(root):
                return {"outcome": "photos_anr", "detail": "Google Photos ANR during Camera Delete-from-device"}

            if self._has_node(root, r"action_mode_close_button"):
                self._find_and_tap(
                    serial,
                    root,
                    res_id_pattern=r"action_mode_close_button",
                    allowed_packages=(PHOTOS_PKG,),
                )
                time.sleep(0.8)
                continue

            still_camera = any(
                re.search(r"local_folders_standard_title", n.attrib.get("resource-id", ""), re.IGNORECASE)
                and re.fullmatch(r"相机|Camera", n.attrib.get("text", "").strip(), re.IGNORECASE)
                for n in root.iter("node")
            )
            if not still_camera:
                break

            check_pts: list[tuple[int, int]] = []
            seen_pts: set[tuple[int, int]] = set()
            for n in root.iter("node"):
                if n.attrib.get("package") != PHOTOS_PKG:
                    continue
                if not re.search(r"end_checkmark", n.attrib.get("resource-id", ""), re.IGNORECASE):
                    continue
                m_b = BOUNDS_RE.match(n.attrib.get("bounds", ""))
                if not m_b:
                    continue
                x1, y1, x2, y2 = map(int, m_b.groups())
                if x2 <= x1 or y2 <= y1 or y1 < 280 or y2 > screen_h - 100:
                    continue
                pt = ((x1 + x2) // 2, (y1 + y2) // 2)
                if pt not in seen_pts:
                    seen_pts.add(pt)
                    check_pts.append(pt)
            check_pts.sort(key=lambda p: p[1])
            all_visible_pts = check_pts[:6]
            check_pts = [pt for pt in all_visible_pts if pt not in skipped_on_viewport]

            if not check_pts:
                if all_visible_pts and skipped_on_viewport and scroll_attempts < max_scroll_attempts:
                    scroll_attempts += 1
                    skipped_on_viewport.clear()
                    single_probe_mode = False
                    log.info(
                        "[%s] Camera fallback scrolling past unbacked-up day group(s) (scroll %d/%d)...",
                        acc.name,
                        scroll_attempts,
                        max_scroll_attempts,
                    )
                    self._shell(
                        serial,
                        f"input swipe {screen_w // 2} {int(screen_h * 0.76)} {screen_w // 2} {int(screen_h * 0.24)} 400",
                        timeout=10,
                    )
                    time.sleep(1.5)
                    continue
                break

            target_pts = [check_pts[0]] if single_probe_mode else check_pts
            for cx, cy in target_pts:
                self._shell(serial, f"input tap {cx} {cy}", timeout=10)
                time.sleep(0.25)

            time.sleep(0.8)
            sel_root = self._dump_ui_xml(serial, dump_path)
            if sel_root is None:
                break

            ok_ov, info_ov = self._find_and_tap(
                serial,
                sel_root,
                res_id_pattern=r"actionbar_overflow",
                allowed_packages=(PHOTOS_PKG,),
            )
            if not ok_ov:
                self._find_and_tap(
                    serial,
                    sel_root,
                    res_id_pattern=r"action_mode_close_button",
                    allowed_packages=(PHOTOS_PKG,),
                )
                break
            time.sleep(1.2)

            ov_root = self._dump_ui_xml(serial, dump_path)
            if ov_root is None:
                self._shell(serial, "input keyevent KEYCODE_BACK", timeout=10)
                break

            ok_del, info_del = self._find_and_tap(
                serial,
                ov_root,
                text_pattern=r"^(从设备中删除|Delete from device)$",
                allowed_packages=(PHOTOS_PKG,),
            )
            if not ok_del:
                self._shell(serial, "input keyevent KEYCODE_BACK", timeout=10)
                time.sleep(0.6)
                _clear_action_mode()
                if len(target_pts) > 1:
                    log.info(
                        "[%s] 'Delete from device' not offered for %d combined day group(s); switching to single-group probe.",
                        acc.name,
                        len(target_pts),
                    )
                    single_probe_mode = True
                    continue
                if single_probe_mode:
                    skipped_on_viewport.add(target_pts[0])
                    continue
                log.info(
                    "[%s] 'Delete from device' not offered in Camera overflow (items likely still syncing); stopping fail-closed.",
                    acc.name,
                )
                break

            log.info("[%s] Tapped native Delete from device (round %d, %d day group(s)): %s", acc.name, deleted_rounds + 1, len(target_pts), info_del)
            time.sleep(1.5)

            dlg_root = self._dump_ui_xml(serial, dump_path)
            aborted_unbacked = False
            if dlg_root is not None:
                dlg_texts = " | ".join(
                    n.attrib.get("text", "") for n in dlg_root.iter("node") if n.attrib.get("text")
                )
                if re.search(
                    r"部分内容尚未备份|尚未备份|not backed up|haven't been backed up|移至回收站|Move to trash|Move to bin|永久删除|permanently delete",
                    dlg_texts,
                    re.IGNORECASE,
                ):
                    log.warning(
                        "[%s] Unbacked-up / permanent-delete dialog detected (%s); refusing confirm and isolating day group.",
                        acc.name,
                        dlg_texts[:160],
                    )
                    self._shell(serial, "input keyevent KEYCODE_BACK", timeout=10)
                    time.sleep(0.8)
                    _clear_action_mode()
                    aborted_unbacked = True
                elif re.search(
                    r"从设备中删除|保留在您的|Delete from device|stay in your Google Account|允许.*删除|Allow.*delete",
                    dlg_texts,
                    re.IGNORECASE,
                ):
                    ok_cf, info_cf = self._find_and_tap(
                        serial,
                        dlg_root,
                        res_id_pattern=r"delete_confirmation_button|android:id/button1",
                        text_pattern=r"^(删除|从设备中删除|Delete|Delete from device|允许|Allow|确定|OK)$",
                        clickable_only=True,
                        allowed_packages=(
                            PHOTOS_PKG,
                            "android",
                            "com.android.permissioncontroller",
                            "com.google.android.permissioncontroller",
                        ),
                    )
                    if ok_cf:
                        log.info("[%s] Confirmed native Delete from device dialog: %s", acc.name, info_cf)
                        time.sleep(2.0)

            if aborted_unbacked:
                if len(target_pts) > 1:
                    single_probe_mode = True
                else:
                    skipped_on_viewport.add(target_pts[0])
                continue

            for _ in range(8):
                chk_root = self._dump_ui_xml(serial, dump_path)
                if chk_root is None or not self._has_node(chk_root, r"action_mode_close_button"):
                    break
                time.sleep(1.0)

            deleted_rounds += 1
            min_deleted_y = min(p[1] for p in target_pts)
            # Keep skipped unbacked-up day groups strictly ABOVE the deleted group (their Y coordinate did not shift!)
            # so subsequent rounds immediately bulk-delete everything below without re-probing the top blocker!
            skipped_on_viewport = {p for p in skipped_on_viewport if p[1] < min_deleted_y}
            single_probe_mode = False

        if deleted_rounds > 0:
            return {
                "outcome": "freed_ok",
                "detail": f"Native Delete-from-device cleared {deleted_rounds} day-group batch(es) in Camera",
            }
        return {
            "outcome": "nothing_to_free_up",
            "detail": "No backed-up items eligible for native Delete-from-device in Camera",
        }
