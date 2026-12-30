from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _env_bool(key: str, default: bool) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class AccountProfile:
    name: str
    enabled: bool
    source_root: Path
    source_subdirs: tuple[str, ...]
    staging_dir: Path
    android_user_id: int
    profile_kind: str  # primary | secondary | work
    profile_label: str
    pin_env: str
    transport: str  # adb | staging_only
    device_sync_dir: str
    google_email: str = ""

    def get_pin(self) -> str:
        if not self.pin_env:
            return ""
        return os.getenv(self.pin_env, "").strip()


@dataclass(frozen=True)
class Config:
    profiles_path: Path
    accounts: tuple[AccountProfile, ...]
    staging_root: Path
    work_dir: Path
    data_dir: Path
    db_path: Path
    logs_dir: Path
    stability_seconds: int
    batch_max_bytes: int
    batch_max_files: int
    pool_refill_min_bytes: int
    account_turn_hours: float
    min_device_free_mb: int
    max_battery_temp_c: float
    resume_battery_temp_c: float
    test_limit: int
    adb_server_socket: str
    adb_device_serial: str
    pixel_model_filter: str
    scan_interval_sec: int
    loop_interval_sec: int
    min_wait_after_push_sec: int
    upload_sample_interval_sec: int
    upload_idle_windows: int
    upload_idle_threshold_bytes: int
    periodic_freeup_sec: int
    max_stuck_freeup_attempts: int
    tg_relay_url: str
    tg_thread_id: int
    tg_enabled: bool
    api_enabled: bool = False
    api_host: str = "0.0.0.0"
    api_port: int = 8765
    api_token: str = ""
    api_lan_only: bool = True
    stage_workers: int = 3
    push_chunk_files: int = 25
    delete_sync_window_days: int = 30

    def get_account(self, name: str) -> AccountProfile:
        for acc in self.accounts:
            if acc.name == name:
                return acc
        raise KeyError(f"Unknown account: {name}")

    def enabled_accounts(self) -> list[AccountProfile]:
        return [a for a in self.accounts if a.enabled]

    @classmethod
    def from_env(cls) -> "Config":
        data_dir = Path(os.getenv("DATA_DIR", "/data"))
        staging_root = Path(os.getenv("STAGING_DIR", "/staging"))
        profiles_path = Path(os.getenv("PROFILES_PATH", "/config/profiles.json"))
        thread_id = int(os.getenv("TG_THREAD_ID", "7"))
        if thread_id <= 0:
            raise ValueError("TG_THREAD_ID must be a positive Forum Topic ID (e.g. 7)")
        max_temp = float(os.getenv("MAX_BATTERY_TEMP_C", "42.0"))
        resume_temp = float(os.getenv("RESUME_BATTERY_TEMP_C", "36.0"))
        if resume_temp >= max_temp:
            raise ValueError(f"RESUME_BATTERY_TEMP_C ({resume_temp}) must be < MAX_BATTERY_TEMP_C ({max_temp})")

        if not profiles_path.exists():
            raise FileNotFoundError(
                f"Required PROFILES_PATH not found: {profiles_path} (fail-fast to prevent misconfigured sync scope)"
            )

        raw = json.loads(profiles_path.read_text(encoding="utf-8"))
        accounts: list[AccountProfile] = []
        seen_names: set[str] = set()
        seen_staging: set[Path] = set()
        seen_enabled_uids: set[int] = set()
        seen_enabled_device_dirs: set[tuple[int, str]] = set()
        valid_transports = {"adb", "staging_only"}
        valid_profile_kinds = {"primary", "secondary", "work"}

        for item in raw.get("accounts", []):
            name = str(item["name"]).strip()
            if not name or not ACCOUNT_NAME_RE.fullmatch(name) or name in seen_names:
                raise ValueError(f"Invalid or duplicate account name in {profiles_path}: {name!r}")
            seen_names.add(name)

            source_root = Path(item["source_root"])
            resolved_src_root = source_root.resolve()
            subdirs = tuple(str(s).strip().strip("/") for s in item.get("source_subdirs", []) if str(s).strip())
            for sd in subdirs:
                if Path(sd).is_absolute() or ".." in Path(sd).parts:
                    raise ValueError(f"Invalid source_subdir for account {name!r}: {sd!r}")
                if not (source_root / sd).resolve().is_relative_to(resolved_src_root):
                    raise ValueError(f"source_subdir escapes source_root for account {name!r}: {sd!r}")

            sub_stage = str(item.get("staging_subdir", name)).strip().strip("/")
            if not sub_stage or ".." in Path(sub_stage).parts:
                raise ValueError(f"Invalid staging_subdir for account {name!r}: {sub_stage!r}")
            stage_path = (staging_root / sub_stage).resolve()
            if not stage_path.is_relative_to(staging_root.resolve()):
                raise ValueError(f"staging_subdir escapes staging_root for account {name!r}: {stage_path}")
            if stage_path in seen_staging:
                raise ValueError(f"Duplicate staging_subdir across accounts: {stage_path}")
            if stage_path == resolved_src_root or stage_path.is_relative_to(resolved_src_root) or resolved_src_root.is_relative_to(stage_path):
                raise ValueError(f"staging_dir overlaps read-only source_root for account {name!r}: {stage_path} vs {resolved_src_root}")
            seen_staging.add(stage_path)

            raw_enabled = item.get("enabled", True)
            if not isinstance(raw_enabled, bool):
                raise ValueError(f"Invalid non-boolean 'enabled' for account {name!r}: {raw_enabled!r}")
            enabled = raw_enabled
            android_user_id = int(item.get("android_user_id", 0))
            profile_kind = str(item.get("profile_kind", "primary")).strip().lower()
            if profile_kind not in valid_profile_kinds:
                raise ValueError(f"Invalid profile_kind for account {name!r}: {profile_kind!r}")
            transport = str(item.get("transport", "adb")).strip().lower()
            if transport not in valid_transports:
                raise ValueError(f"Invalid transport for account {name!r}: {transport!r}")
            default_dev_dir = (
                f"/sdcard/DCIM/PixelSync_{name}"
                if android_user_id == 0
                else f"/storage/emulated/{android_user_id}/DCIM/PixelSync_{name}"
            )
            device_sync_dir = str(item.get("device_sync_dir", default_dev_dir)).rstrip("/")
            if not device_sync_dir.startswith("/") or ".." in Path(device_sync_dir).parts:
                raise ValueError(f"Invalid device_sync_dir for account {name!r}: {device_sync_dir!r}")
            if transport == "adb" and android_user_id != 0 and device_sync_dir.startswith("/sdcard"):
                raise ValueError(
                    f"Account {name!r} uses transport='adb' with uid={android_user_id} and /sdcard path {device_sync_dir!r}; use /storage/emulated/{android_user_id}/... instead"
                )

            if enabled:
                if android_user_id in seen_enabled_uids:
                    raise ValueError(f"Duplicate android_user_id {android_user_id} across enabled accounts")
                seen_enabled_uids.add(android_user_id)
                if transport == "adb":
                    dev_key = (android_user_id, device_sync_dir)
                    if dev_key in seen_enabled_device_dirs:
                        raise ValueError(f"Duplicate device_sync_dir {device_sync_dir!r} for uid {android_user_id}")
                    seen_enabled_device_dirs.add(dev_key)

            accounts.append(
                AccountProfile(
                    name=name,
                    enabled=enabled,
                    source_root=source_root,
                    source_subdirs=subdirs,
                    staging_dir=staging_root / sub_stage,
                    android_user_id=android_user_id,
                    profile_kind=profile_kind,
                    profile_label=str(item.get("profile_label", "")).strip(),
                    pin_env=str(item.get("pin_env", "")).strip(),
                    transport=transport,
                    device_sync_dir=device_sync_dir,
                    google_email=str(item.get("google_email", "")).strip(),
                )
            )
        if not accounts:
            raise ValueError(f"No accounts configured in {profiles_path}")

        return cls(
            profiles_path=profiles_path,
            accounts=tuple(accounts),
            staging_root=staging_root,
            work_dir=Path(os.getenv("WORK_DIR", "/work")),
            data_dir=data_dir,
            db_path=Path(os.getenv("DB_PATH", str(data_dir / "progress.db"))),
            logs_dir=data_dir / "logs",
            stability_seconds=int(os.getenv("STABILITY_SECONDS", "120")),
            batch_max_bytes=int(os.getenv("BATCH_MAX_BYTES", str(5368709120))),
            batch_max_files=int(os.getenv("BATCH_MAX_FILES", "3000")),
            pool_refill_min_bytes=int(os.getenv("POOL_REFILL_MIN_BYTES", str(1073741824))),
            account_turn_hours=float(os.getenv("ACCOUNT_TURN_HOURS", "12")),
            min_device_free_mb=int(os.getenv("MIN_DEVICE_FREE_MB", "4096")),
            max_battery_temp_c=max_temp,
            resume_battery_temp_c=resume_temp,
            test_limit=int(os.getenv("TEST_LIMIT", "5")),
            adb_server_socket=os.getenv("ADB_SERVER_SOCKET", "").strip(),
            adb_device_serial=os.getenv("ADB_DEVICE_SERIAL", "").strip(),
            pixel_model_filter=os.getenv("PIXEL_MODEL_FILTER", "pixel|sailfish|marlin").strip(),
            scan_interval_sec=int(os.getenv("SCAN_INTERVAL_SEC", "300")),
            loop_interval_sec=int(os.getenv("LOOP_INTERVAL_SEC", "30")),
            min_wait_after_push_sec=int(os.getenv("MIN_WAIT_AFTER_PUSH_SEC", "90")),
            upload_sample_interval_sec=int(os.getenv("UPLOAD_SAMPLE_INTERVAL_SEC", "60")),
            upload_idle_windows=int(os.getenv("UPLOAD_IDLE_WINDOWS", "3")),
            upload_idle_threshold_bytes=int(os.getenv("UPLOAD_IDLE_THRESHOLD_BYTES", "262144")),
            periodic_freeup_sec=int(os.getenv("PERIODIC_FREEUP_SEC", "1200")),
            max_stuck_freeup_attempts=int(os.getenv("MAX_STUCK_FREEUP_ATTEMPTS", "12")),
            tg_relay_url=os.getenv("TG_RELAY_URL", "").strip(),
            tg_thread_id=thread_id,
            tg_enabled=_env_bool("TG_ENABLED", False),
            api_enabled=_env_bool("API_ENABLED", False),
            api_host=os.getenv("API_HOST", "0.0.0.0").strip() or "0.0.0.0",
            api_port=int(os.getenv("API_PORT", "8765")),
            api_token=os.getenv("API_TOKEN", "").strip(),
            api_lan_only=_env_bool("API_LAN_ONLY", True),
            stage_workers=max(1, min(6, int(os.getenv("STAGE_WORKERS", "3")))),
            push_chunk_files=max(1, min(100, int(os.getenv("PUSH_CHUNK_FILES", "25")))),
            delete_sync_window_days=max(0, min(365, int(os.getenv("DELETE_SYNC_WINDOW_DAYS", "30")))),
        )
