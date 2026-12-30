from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.adb_ctrl import AdbController
from app.cloud_sync import (
    _load_cloud_inventory,
    ack_nas_deleted_items,
    find_recent_nas_deleted_items,
    import_cloud_inventory,
    plan_cloud_cleanup,
    plan_nas_deletions,
    plan_quota_reclaim,
    requeue_quota_reclaim_items,
    restore_nas_deleted_items,
)
from app.config import AccountProfile, Config
from app.db import ProgressDB

log = logging.getLogger("api")

MAX_INVENTORY_BODY_BYTES = 256 * 1024 * 1024  # 256 MB (handles 200k+ item libraries)
DEVICE_CACHE_TTL_SEC = 15.0


def _is_lan_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _find_latest_inventory(data_dir: Path, account: str) -> Path | None:
    latest = data_dir / f"cloud_inventory_{account}_latest.json"
    if latest.is_file():
        return latest
    candidates = sorted(
        data_dir.glob(f"cloud_inventory_{account}_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _read_inventory_exported_at(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        # Read small prefix first to avoid parsing 30 MB JSON on every status poll
        head = path.read_bytes()[:4096].decode("utf-8", errors="ignore")
        marker = '"exported_at"'
        idx = head.find(marker)
        if idx != -1:
            rest = head[idx + len(marker) :].lstrip(" \t\r\n:")
            if rest.startswith('"'):
                end = rest.find('"', 1)
                if end > 1:
                    return rest[1:end]
    except OSError:
        pass
    return ""


class _ApiState:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.adb = AdbController(cfg)
        self._dev_lock = threading.Lock()
        self._dev_cache_ts = 0.0
        self._dev_cache: dict[str, Any] = {"state": "unknown", "detail": ""}

    def get_device_summary(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._dev_lock:
            if not force and (now - self._dev_cache_ts) < DEVICE_CACHE_TTL_SEC:
                return dict(self._dev_cache)
        try:
            serial, state, detail = self.adb.find_target_device()
            summary: dict[str, Any] = {"state": state, "detail": detail}
            if state == "ready" and serial:
                di = self.adb.get_device_info(serial)
                summary.update(
                    {
                        "serial": serial,
                        "model": di.model,
                        "device": di.device,
                        "android_release": di.android_release,
                        "current_user_id": di.current_user_id,
                        "free_mb": di.free_mb,
                        "battery_level": di.battery_level,
                        "battery_temp_c": di.battery_temp_c,
                        "wifi_connected": di.wifi_connected,
                    }
                )
        except Exception as exc:
            summary = {"state": "error", "detail": str(exc)[:160]}
        with self._dev_lock:
            self._dev_cache = summary
            self._dev_cache_ts = time.monotonic()
            return dict(summary)

    def resolve_and_verify_account(self, account_name: str, google_email: str) -> AccountProfile:
        acc_name = str(account_name or "").strip()
        email = str(google_email or "").strip()
        if not acc_name:
            raise ValueError("Missing required 'account'")
        acc = self.cfg.get_account(acc_name)
        if not acc.google_email or "@" not in acc.google_email:
            raise ValueError(f"Account {acc.name!r} has no configured google_email in profiles.json")
        if not email or email.lower() != acc.google_email.lower():
            raise ValueError(
                f"Google email mismatch: request email={email!r} != configured {acc.google_email!r} for account={acc.name!r}"
            )
        return acc


def create_api_server(cfg: Config) -> ThreadingHTTPServer:
    if not cfg.api_token and not cfg.api_lan_only:
        raise ValueError("Refusing to start unauthenticated API server with API_LAN_ONLY=false")

    state = _ApiState(cfg)

    class PixelSyncApiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            log.info("%s - %s", self.client_address[0], fmt % args)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_access(self) -> bool:
            client_ip = self.client_address[0] if self.client_address else ""
            if cfg.api_lan_only and not _is_lan_ip(client_ip):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"LAN-only API rejected IP {client_ip}"})
                return False
            if cfg.api_token:
                auth = self.headers.get("Authorization", "").strip()
                token = ""
                if auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
                if not token:
                    token = self.headers.get("X-API-Token", "").strip()
                if not token or not hmac.compare_digest(token, cfg.api_token):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid or missing API token"})
                    return False
            return True

        def _read_json_body(self, max_bytes: int = 1024 * 1024) -> Any:
            raw_len = self.headers.get("Content-Length", "").strip()
            if not raw_len.isdigit():
                raise ValueError("Missing or invalid Content-Length header")
            length = int(raw_len)
            if length <= 0 or length > max_bytes:
                raise OverflowError(f"Request body size {length} out of allowed bounds (1..{max_bytes})")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body received")
            return json.loads(body.decode("utf-8"))

        def do_OPTIONS(self) -> None:
            if not self._check_access():
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/v1/health":
                if cfg.api_lan_only and not _is_lan_ip(self.client_address[0]):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "LAN-only API"})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "pixel-photo-sync",
                        "auth_required": bool(cfg.api_token),
                    },
                )
                return

            if not self._check_access():
                return

            if parsed.path == "/api/v1/status":
                qs = parse_qs(parsed.query)
                with_device = qs.get("with_device", ["1"])[0].lower() not in ("0", "false", "no")
                db = ProgressDB(cfg.db_path)
                try:
                    now = time.time()
                    turn_acc = db.get_kv("turn_account", "")
                    turn_start = float(db.get_kv("turn_started_at", "0") or 0.0)
                    accounts_out = []
                    for acc in cfg.accounts:
                        s = db.get_account_summary(acc.name)
                        by_st = s["by_status"]
                        inv_path = _find_latest_inventory(cfg.data_dir, acc.name)
                        nas_del = find_recent_nas_deleted_items(cfg, db, acc)
                        accounts_out.append(
                            {
                                "name": acc.name,
                                "enabled": acc.enabled,
                                "google_email": acc.google_email,
                                "android_user_id": acc.android_user_id,
                                "profile_kind": acc.profile_kind,
                                "paused": s["paused"],
                                "has_motion_count": s["has_motion_count"],
                                "pending_count": by_st.get("pending", {}).get("count", 0),
                                "pending_bytes": by_st.get("pending", {}).get("src_bytes", 0),
                                "on_device_count": by_st.get("on_device", {}).get("count", 0),
                                "on_device_bytes": by_st.get("on_device", {}).get("src_bytes", 0),
                                "backed_up_count": by_st.get("backed_up", {}).get("count", 0),
                                "backed_up_bytes": by_st.get("backed_up", {}).get("src_bytes", 0),
                                "skipped_cloud_count": by_st.get("skipped_cloud", {}).get("count", 0),
                                "skipped_cloud_bytes": by_st.get("skipped_cloud", {}).get("src_bytes", 0),
                                "failed_count": by_st.get("failed", {}).get("count", 0),
                                "latest_inventory_exported_at": _read_inventory_exported_at(inv_path),
                                "nas_deleted_window_days": int(nas_del.get("window_days") or 0),
                                "nas_deleted_pending_count": len(nas_del.get("candidates") or []) if nas_del.get("ok") else 0,
                                "nas_deleted_pending_bytes": int(nas_del.get("total_bytes") or 0) if nas_del.get("ok") else 0,
                                "nas_deleted_error": "" if nas_del.get("ok") else str(nas_del.get("error") or ""),
                            }
                        )
                    active = db.get_active_batch()
                    active_out = (
                        {
                            "batch_id": active["batch_id"],
                            "account": active["account"],
                            "status": active["status"],
                            "item_count": int(active["item_count"] or 0),
                            "total_bytes": int(active["total_bytes"] or 0),
                            "freeup_attempts": int(active["freeup_attempts"] or 0),
                            "note": active["note"] or "",
                        }
                        if active
                        else None
                    )
                    payload: dict[str, Any] = {
                        "ok": True,
                        "paused": db.is_paused(),
                        "test_limit": cfg.test_limit,
                        "pool": {
                            "target_bytes": cfg.batch_max_bytes,
                            "refill_min_bytes": cfg.pool_refill_min_bytes,
                            "account_turn_hours": cfg.account_turn_hours,
                            "turn_account": turn_acc,
                            "turn_elapsed_sec": max(0.0, now - turn_start) if (turn_acc and turn_start > 0) else 0.0,
                            "last_served_account": db.get_kv("last_served_account", ""),
                        },
                        "accounts": accounts_out,
                        "active_batch": active_out,
                    }
                finally:
                    db.close()
                if with_device:
                    payload["device"] = state.get_device_summary()
                self._send_json(HTTPStatus.OK, payload)
                return

            if parsed.path == "/api/v1/nas-deletions-candidates":
                try:
                    body = self._read_json_body()
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    db = ProgressDB(cfg.db_path)
                    try:
                        det = find_recent_nas_deleted_items(cfg, db, acc)
                    finally:
                        db.close()
                    if not det["ok"]:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {
                                "ok": False,
                                "account": acc.name,
                                "error": det["error"],
                                "window_days": det["window_days"],
                            },
                        )
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **det,
                        },
                    )
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/nas-deletions-candidates failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/plan-nas-deletions":
                try:
                    body = self._read_json_body(max_bytes=64 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    items_raw = body.get("items")
                    if not isinstance(items_raw, list):
                        raise ValueError("items must be a JSON array")
                    slice_until = body.get("slice_complete_until_ms")
                    slice_until_f = float(slice_until) if isinstance(slice_until, (int, float)) and not isinstance(slice_until, bool) else None
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = plan_nas_deletions(
                            cfg=cfg,
                            db=db,
                            acc=acc,
                            cloud_slice_items=items_raw,
                            out_dir=cfg.data_dir / "cleanup",
                            slice_complete_until_ms=slice_until_f,
                        )
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            "summary": res["summary"],
                            "plan_path": res["plan_path"],
                            "plan": res["plan"],
                        },
                    )
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/plan-nas-deletions failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/nas-deletions-ack":
                try:
                    body = self._read_json_body(max_bytes=4 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    raw_ids = body.get("item_ids")
                    if not isinstance(raw_ids, list):
                        raise ValueError("item_ids must be a JSON array of integers")
                    item_ids = [int(x) for x in raw_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0]
                    reason = str(body.get("reason") or "nas_deleted_cloud_trashed").strip() or "nas_deleted_cloud_trashed"
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = ack_nas_deleted_items(db, acc, item_ids, reason=reason)
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **res,
                        },
                    )
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/nas-deletions-ack failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/nas-deletions-restore":
                try:
                    body = self._read_json_body(max_bytes=4 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    raw_ids = body.get("item_ids")
                    if not isinstance(raw_ids, list):
                        raise ValueError("item_ids must be a JSON array of integers")
                    item_ids = [int(x) for x in raw_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0]
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = restore_nas_deleted_items(db, acc, item_ids)
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **res,
                        },
                    )
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/nas-deletions-restore failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {parsed.path}"})

        def do_POST(self) -> None:
            if not self._check_access():
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/api/v1/inventory":
                try:
                    raw_len = self.headers.get("Content-Length", "").strip()
                    if not raw_len.isdigit():
                        raise ValueError("Missing or invalid Content-Length")
                    length = int(raw_len)
                    if length <= 0 or length > MAX_INVENTORY_BODY_BYTES:
                        raise OverflowError(f"Inventory payload too large ({length} bytes)")
                    raw_bytes = self.rfile.read(length)
                    if len(raw_bytes) != length:
                        raise ValueError("Incomplete upload received")
                    data = json.loads(raw_bytes.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("Inventory payload must be a JSON object")
                    acc = state.resolve_and_verify_account(
                        str(data.get("account") or ""),
                        str(data.get("google_email") or ""),
                    )
                    cfg.data_dir.mkdir(parents=True, exist_ok=True)
                    tmp_path = cfg.data_dir / f".cloud_inventory_{acc.name}.{os.getpid()}.{time.time_ns()}.tmp"
                    try:
                        tmp_path.write_bytes(raw_bytes)
                        # Strict fail-closed validation BEFORE publishing to _latest.json!
                        _load_cloud_inventory(tmp_path, expected_account=acc.name, expected_email=acc.google_email)
                        latest_path = cfg.data_dir / f"cloud_inventory_{acc.name}_latest.json"
                        os.replace(tmp_path, latest_path)
                    except Exception:
                        tmp_path.unlink(missing_ok=True)
                        raise

                    dated_name = f"cloud_inventory_{acc.name}_{time.strftime('%Y-%m-%d')}.json"
                    dated_tmp = cfg.data_dir / f".{dated_name}.{os.getpid()}.tmp"
                    try:
                        dated_tmp.write_bytes(raw_bytes)
                        os.replace(dated_tmp, cfg.data_dir / dated_name)
                    except OSError:
                        dated_tmp.unlink(missing_ok=True)

                    apply_flag = qs.get("apply", ["0"])[0].lower() in ("1", "true", "yes")
                    skip_quota = qs.get("skip_quota_consuming", ["0"])[0].lower() in ("1", "true", "yes")
                    with_plan = qs.get("with_plan", ["0"])[0].lower() in ("1", "true", "yes")
                    db = ProgressDB(cfg.db_path)
                    try:
                        imp_res = import_cloud_inventory(
                            cfg=cfg,
                            db=db,
                            acc=acc,
                            inventory_path=latest_path,
                            skip_quota_consuming=skip_quota,
                            apply=apply_flag,
                        )
                    finally:
                        db.close()

                    resp_payload: dict[str, Any] = {
                        "ok": True,
                        "account": acc.name,
                        "google_email": acc.google_email,
                        "saved_file": latest_path.name,
                        "import_result": imp_res,
                    }
                    if with_plan:
                        plan_res = plan_cloud_cleanup(
                            account_name=acc.name,
                            inventory_path=latest_path,
                            out_dir=cfg.data_dir / "cleanup",
                            expected_email=acc.google_email,
                        )
                        resp_payload["cleanup_summary"] = plan_res["summary"]
                        resp_payload["plan"] = json.loads(Path(plan_res["plan_path"]).read_text(encoding="utf-8"))
                        db_qr = ProgressDB(cfg.db_path)
                        try:
                            qr_res = plan_quota_reclaim(
                                cfg=cfg,
                                db=db_qr,
                                acc=acc,
                                inventory_path=latest_path,
                                out_dir=cfg.data_dir / "cleanup",
                            )
                            resp_payload["reclaim_summary"] = qr_res["summary"]
                            resp_payload["reclaim_plan"] = qr_res["plan"]
                        finally:
                            db_qr.close()

                    self._send_json(HTTPStatus.OK, resp_payload)
                except OverflowError as exc:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/inventory failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/import-apply":
                try:
                    body = self._read_json_body()
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    skip_quota = bool(body.get("skip_quota_consuming", False))
                    inv_path = _find_latest_inventory(cfg.data_dir, acc.name)
                    if inv_path is None:
                        raise FileNotFoundError(f"No uploaded cloud inventory found for account {acc.name!r}")
                    db = ProgressDB(cfg.db_path)
                    try:
                        imp_res = import_cloud_inventory(
                            cfg=cfg,
                            db=db,
                            acc=acc,
                            inventory_path=inv_path,
                            skip_quota_consuming=skip_quota,
                            apply=True,
                        )
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            "inventory_file": inv_path.name,
                            "import_result": imp_res,
                        },
                    )
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/import-apply failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/plan-cleanup":
                try:
                    body = self._read_json_body()
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    inv_path = _find_latest_inventory(cfg.data_dir, acc.name)
                    if inv_path is None:
                        raise FileNotFoundError(f"No uploaded cloud inventory found for account {acc.name!r}")
                    out_dir = cfg.data_dir / "cleanup"
                    res = plan_cloud_cleanup(
                        account_name=acc.name,
                        inventory_path=inv_path,
                        out_dir=out_dir,
                        expected_email=acc.google_email,
                    )
                    plan_obj = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
                    db_qr = ProgressDB(cfg.db_path)
                    try:
                        qr_res = plan_quota_reclaim(
                            cfg=cfg,
                            db=db_qr,
                            acc=acc,
                            inventory_path=inv_path,
                            out_dir=out_dir,
                        )
                    finally:
                        db_qr.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            "inventory_file": inv_path.name,
                            "summary": res["summary"],
                            "plan_path": res["plan_path"],
                            "report_path": res["report_path"],
                            "plan": plan_obj,
                            "reclaim_summary": qr_res["summary"],
                            "reclaim_plan": qr_res["plan"],
                        },
                    )
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/plan-cleanup failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/plan-quota-reclaim":
                try:
                    body = self._read_json_body()
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    inv_path = _find_latest_inventory(cfg.data_dir, acc.name)
                    if inv_path is None:
                        raise FileNotFoundError(f"No uploaded cloud inventory found for account {acc.name!r}")
                    db = ProgressDB(cfg.db_path)
                    try:
                        qr_res = plan_quota_reclaim(
                            cfg=cfg,
                            db=db,
                            acc=acc,
                            inventory_path=inv_path,
                            out_dir=cfg.data_dir / "cleanup",
                        )
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            "inventory_file": inv_path.name,
                            "summary": qr_res["summary"],
                            "plan_path": qr_res["plan_path"],
                            "plan": qr_res["plan"],
                        },
                    )
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/plan-quota-reclaim failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/reclaim-requeue":
                try:
                    body = self._read_json_body(max_bytes=4 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    raw_ids = body.get("item_ids")
                    if raw_ids is None:
                        latest_plan = cfg.data_dir / "cleanup" / f"quota_reclaim_plan_{acc.name}_latest.json"
                        if not latest_plan.is_file():
                            raise FileNotFoundError(f"No quota reclaim plan found for account {acc.name!r}")
                        plan_obj = json.loads(latest_plan.read_text(encoding="utf-8"))
                        raw_ids = plan_obj.get("requeue_item_ids") or []
                    if not isinstance(raw_ids, list):
                        raise ValueError("item_ids must be a JSON array of integers")
                    item_ids = [int(x) for x in raw_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0]
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = requeue_quota_reclaim_items(db, acc, item_ids)
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **res,
                        },
                    )
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/reclaim-requeue failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/inventory-prune":
                try:
                    body = self._read_json_body(max_bytes=8 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    raw_keys = body.get("media_keys")
                    if not isinstance(raw_keys, list):
                        raise ValueError("media_keys must be a JSON array of strings")
                    prune_keys = {str(k).strip() for k in raw_keys if str(k).strip()}
                    inv_path = _find_latest_inventory(cfg.data_dir, acc.name)
                    if inv_path is None:
                        raise FileNotFoundError(f"No uploaded cloud inventory found for account {acc.name!r}")
                    raw_inv = json.loads(inv_path.read_text(encoding="utf-8"))
                    if not isinstance(raw_inv, dict) or not isinstance(raw_inv.get("items"), list):
                        raise ValueError("Invalid cached inventory format")
                    if str(raw_inv.get("account") or "") != acc.name:
                        raise ValueError("Cached inventory account mismatch")
                    orig_items = raw_inv["items"]
                    kept_items = [it for it in orig_items if not (isinstance(it, dict) and str(it.get("mediaKey") or "").strip() in prune_keys)]
                    pruned_count = len(orig_items) - len(kept_items)
                    if pruned_count > 0:
                        raw_inv["items"] = kept_items
                        raw_inv["total"] = len(kept_items)
                        if "enriched" in raw_inv and isinstance(raw_inv["enriched"], int):
                            raw_inv["enriched"] = min(raw_inv["enriched"], len(kept_items))
                        latest_path = cfg.data_dir / f"cloud_inventory_{acc.name}_latest.json"
                        tmp_p = cfg.data_dir / f".cloud_inventory_{acc.name}.{os.getpid()}.{time.time_ns()}.tmp"
                        try:
                            tmp_p.write_text(json.dumps(raw_inv, ensure_ascii=False), encoding="utf-8")
                            _load_cloud_inventory(tmp_p, expected_account=acc.name, expected_email=acc.google_email)
                            os.replace(tmp_p, latest_path)
                        except Exception:
                            tmp_p.unlink(missing_ok=True)
                            raise
                        inv_path = latest_path
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "pruned": pruned_count,
                            "remaining_total": len(kept_items),
                        },
                    )
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/inventory-prune failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/nas-deletions-candidates":
                try:
                    body = self._read_json_body()
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    db = ProgressDB(cfg.db_path)
                    try:
                        det = find_recent_nas_deleted_items(cfg, db, acc)
                    finally:
                        db.close()
                    if not det["ok"]:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {
                                "ok": False,
                                "account": acc.name,
                                "error": det["error"],
                                "window_days": det["window_days"],
                            },
                        )
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **det,
                        },
                    )
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/nas-deletions-candidates failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/plan-nas-deletions":
                try:
                    body = self._read_json_body(max_bytes=64 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    items_raw = body.get("items")
                    if not isinstance(items_raw, list):
                        raise ValueError("items must be a JSON array")
                    slice_until = body.get("slice_complete_until_ms")
                    slice_until_f = float(slice_until) if isinstance(slice_until, (int, float)) and not isinstance(slice_until, bool) else None
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = plan_nas_deletions(
                            cfg=cfg,
                            db=db,
                            acc=acc,
                            cloud_slice_items=items_raw,
                            out_dir=cfg.data_dir / "cleanup",
                            slice_complete_until_ms=slice_until_f,
                        )
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            "summary": res["summary"],
                            "plan_path": res["plan_path"],
                            "plan": res["plan"],
                        },
                    )
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/plan-nas-deletions failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/nas-deletions-ack":
                try:
                    body = self._read_json_body(max_bytes=4 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    raw_ids = body.get("item_ids")
                    if not isinstance(raw_ids, list):
                        raise ValueError("item_ids must be a JSON array of integers")
                    item_ids = [int(x) for x in raw_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0]
                    reason = str(body.get("reason") or "nas_deleted_cloud_trashed").strip() or "nas_deleted_cloud_trashed"
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = ack_nas_deleted_items(db, acc, item_ids, reason=reason)
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **res,
                        },
                    )
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/nas-deletions-ack failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            if parsed.path == "/api/v1/nas-deletions-restore":
                try:
                    body = self._read_json_body(max_bytes=4 * 1024 * 1024)
                    acc = state.resolve_and_verify_account(
                        str(body.get("account") or ""),
                        str(body.get("google_email") or ""),
                    )
                    raw_ids = body.get("item_ids")
                    if not isinstance(raw_ids, list):
                        raise ValueError("item_ids must be a JSON array of integers")
                    item_ids = [int(x) for x in raw_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0]
                    db = ProgressDB(cfg.db_path)
                    try:
                        res = restore_nas_deleted_items(db, acc, item_ids)
                    finally:
                        db.close()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "account": acc.name,
                            "google_email": acc.google_email,
                            **res,
                        },
                    )
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    log.exception("POST /api/v1/nas-deletions-restore failed")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)[:300]})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {parsed.path}"})

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = ReusableThreadingHTTPServer((cfg.api_host, cfg.api_port), PixelSyncApiHandler)
    return server


def start_api_server_background(cfg: Config) -> tuple[ThreadingHTTPServer, threading.Thread] | None:
    if not cfg.api_enabled:
        return None
    server = create_api_server(cfg)
    t = threading.Thread(target=server.serve_forever, name="pixel-sync-api", daemon=True)
    t.start()
    auth_mode = "shared-token" if cfg.api_token else "lan-only-no-token"
    log.info(
        "Started LAN HTTP API on http://%s:%d (auth=%s, lan_only=%s)",
        cfg.api_host,
        cfg.api_port,
        auth_mode,
        cfg.api_lan_only,
    )
    return server, t
