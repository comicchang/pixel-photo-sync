from __future__ import annotations

import json
import logging
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from app.config import Config

log = logging.getLogger("syncthing")


class SyncthingClient:
    """Lightweight read-only Syncthing REST client for verifying per-account folder indexing & sync delivery."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        # Self-signed HTTPS support for local Syncthing TLS GUI on 127.0.0.1
        self._ssl_ctx = ssl._create_unverified_context()

    def _effective_url(self, path: str) -> str | None:
        base = self.cfg.syncthing_url
        xml_path: Path = self.cfg.syncthing_config_xml
        if base.startswith("http://") and xml_path.exists():
            try:
                gui = ET.parse(str(xml_path)).getroot().find("gui")
                if gui is not None and str(gui.attrib.get("tls", "")).lower() == "true":
                    base = "https://" + base[len("http://") :]
            except Exception as exc:
                # Fail-closed: never downgrade TLS to plaintext HTTP with X-API-Key if config.xml is unreadable
                log.warning("Failed parsing Syncthing config.xml for TLS check (%s); refusing plaintext fallback", exc)
                return None
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            log.error("Refusing plaintext HTTP X-API-Key request to non-loopback host: %s", parsed.hostname)
            return None
        return f"{base}{path}"

    def _urlopen(self, req: urllib.request.Request, timeout: int = 8) -> Any:
        if req.full_url.startswith("https://"):
            host = urllib.parse.urlparse(req.full_url).hostname
            if host in ("127.0.0.1", "localhost", "::1"):
                return urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx)
        return urllib.request.urlopen(req, timeout=timeout)

    def _get_api_key(self) -> str:
        xml_path: Path = self.cfg.syncthing_config_xml
        if not xml_path.exists():
            return ""
        try:
            root = ET.parse(str(xml_path)).getroot()
            gui = root.find("gui")
            if gui is not None:
                key_el = gui.find("apikey")
                if key_el is not None and key_el.text:
                    return key_el.text.strip()
        except Exception as exc:
            log.debug("Failed parsing Syncthing config.xml: %s", exc)
        return ""

    def _get_json(self, path: str) -> Any:
        api_key = self._get_api_key()
        if not api_key:
            return None
        url = self._effective_url(path)
        if not url:
            return None
        req = urllib.request.Request(url, headers={"X-API-Key": api_key})
        try:
            with self._urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            log.debug("Syncthing API %s error: %s", path, exc)
        return None

    def trigger_scan(self, folder_id: str) -> bool:
        api_key = self._get_api_key()
        if not api_key:
            return False
        qs = urllib.parse.urlencode({"folder": folder_id})
        url = self._effective_url(f"/rest/db/scan?{qs}")
        if not url:
            return False
        req = urllib.request.Request(
            url,
            headers={"X-API-Key": api_key},
            method="POST",
        )
        try:
            with self._urlopen(req, timeout=8) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    def verify_files_indexed(self, folder_id: str, filenames: list[str]) -> tuple[bool, bool]:
        """
        Verify via /rest/db/file that EVERY specific batch filename is indexed locally, non-deleted,
        non-invalid, non-empty, and matches the global version.
        Returns (api_ok, all_verified). Fail-closed on any API error.
        """
        if not filenames:
            return True, False
        for fname in filenames:
            qs = urllib.parse.urlencode({"folder": folder_id, "file": fname})
            finfo = self._get_json(f"/rest/db/file?{qs}")
            if not isinstance(finfo, dict):
                return False, False
            local = finfo.get("local")
            glob = finfo.get("global")
            if not isinstance(local, dict) or not isinstance(glob, dict):
                return True, False
            if local.get("name") != fname or local.get("deleted") or local.get("invalid"):
                return True, False
            if int(local.get("size") or 0) <= 0:
                return True, False
            if glob.get("deleted") or glob.get("invalid") or glob.get("version") != local.get("version"):
                return True, False
        return True, True

    def get_folder_completion(
        self,
        folder_id: str,
        expected_files: int = 0,
        expected_filenames: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Verify BOTH exact local indexing (per-file /rest/db/file when expected_filenames provided + /rest/db/status)
        AND remote peer completion (via /rest/db/completion).
        Prevents false-positive 100% completion from stale counts or unscanned files.
        """
        empty = {
            "api_ok": False,
            "configured": False,
            "has_peers": False,
            "connected": False,
            "local_indexed": False,
            "files_verified": False,
            "local_files": 0,
            "completion": 0.0,
            "need_items": -1,
            "need_bytes": -1,
            "delivered": False,
        }
        cfg_data = self._get_json("/rest/config/folders")
        if not isinstance(cfg_data, list):
            return empty

        folder = next((f for f in cfg_data if f.get("id") == folder_id), None)
        if folder is None:
            return {**empty, "api_ok": True, "configured": False}

        # Verify local folder has finished indexing the expected staged files
        qs_f = urllib.parse.urlencode({"folder": folder_id})
        db_status = self._get_json(f"/rest/db/status?{qs_f}")
        if not isinstance(db_status, dict):
            return {**empty, "api_ok": False, "configured": True}
        local_files = int(db_status.get("localFiles", 0))
        local_state = str(db_status.get("state", ""))
        need_count = len(expected_filenames) if expected_filenames is not None else expected_files
        files_verified = False
        if expected_filenames is not None:
            f_api_ok, files_verified = self.verify_files_indexed(folder_id, expected_filenames)
            if not f_api_ok:
                return {**empty, "api_ok": False, "configured": True, "local_files": local_files}
        local_indexed = (local_state == "idle") and (local_files >= need_count) and (files_verified if expected_filenames is not None else True)

        status = self._get_json("/rest/system/status")
        if not isinstance(status, dict):
            return {**empty, "api_ok": False, "configured": True, "local_indexed": local_indexed, "files_verified": files_verified, "local_files": local_files}
        my_id = status.get("myID", "")
        peers = [d.get("deviceID") for d in folder.get("devices", []) if d.get("deviceID") and d.get("deviceID") != my_id]
        if not peers:
            return {**empty, "api_ok": True, "configured": True, "local_indexed": local_indexed, "files_verified": files_verified, "local_files": local_files}

        conns = (self._get_json("/rest/system/connections") or {}).get("connections", {})
        all_connected = True
        min_pct = 100.0
        max_need_items = 0
        max_need_bytes = 0
        min_remote_global_items: int | None = None
        valid_peers = 0

        for peer_id in peers:
            is_conn = bool(conns.get(peer_id, {}).get("connected", False))
            if not is_conn:
                all_connected = False
            qs = urllib.parse.urlencode({"folder": folder_id, "device": peer_id})
            comp = self._get_json(f"/rest/db/completion?{qs}")
            if isinstance(comp, dict):
                valid_peers += 1
                pct = float(comp.get("completion", 0.0))
                need_items = int(comp.get("needItems", 0))
                need_bytes = int(comp.get("needBytes", 0))
                g_items = int(comp.get("globalItems", 0))
                min_pct = min(min_pct, pct)
                max_need_items = max(max_need_items, need_items)
                max_need_bytes = max(max_need_bytes, need_bytes)
                min_remote_global_items = g_items if min_remote_global_items is None else min(min_remote_global_items, g_items)
            else:
                all_connected = False

        if valid_peers != len(peers):
            return {
                "api_ok": False,
                "configured": True,
                "has_peers": True,
                "connected": all_connected,
                "local_indexed": local_indexed,
                "files_verified": files_verified,
                "local_files": local_files,
                "completion": 0.0,
                "need_items": -1,
                "need_bytes": -1,
                "delivered": False,
            }

        remote_g = min_remote_global_items or 0
        delivered = (
            all_connected
            and local_indexed
            and files_verified
            and need_count > 0
            and remote_g >= need_count
            and min_pct >= 99.9
            and max_need_items == 0
            and max_need_bytes == 0
        )
        return {
            "api_ok": True,
            "configured": True,
            "has_peers": True,
            "connected": all_connected,
            "local_indexed": local_indexed,
            "files_verified": files_verified,
            "local_files": local_files,
            "completion": min_pct,
            "need_items": max_need_items,
            "need_bytes": max_need_bytes,
            "delivered": delivered,
        }
