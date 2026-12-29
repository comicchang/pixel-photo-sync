from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import exiftool

from app.adb_ctrl import AdbController, DeviceInfo, sha256_file
from app.api_server import start_api_server_background
from app.config import AccountProfile, Config
from app.db import BatchNotActiveError, ProgressDB
from app.muxer_wrap import stage_item
from app.notifier import TelegramNotifier, esc
from app.scanner import SKIP_DIRS, SKIP_FILES, scan_all_accounts

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("dispatcher")

SYNC_META_IGNORE = {".DS_Store"}
FREEUP_AUTH_WINDOW_SEC = 300.0  # Bounded restart-recovery window after last confirmed freeup activity
FREEUP_SETTLE_TIMEOUT_SEC = max(15.0, float(os.getenv("FREEUP_SETTLE_TIMEOUT_SEC", "600")))
FREEUP_SETTLE_QUIET_SEC = max(10.0, float(os.getenv("FREEUP_SETTLE_QUIET_SEC", "45")))


def _staging_media_files_strict(staging_dir: Path) -> set[str] | None:
    """Fail-closed variant: returns None if staging_dir does not exist or cannot be read."""
    if not staging_dir.is_dir():
        return None
    try:
        files: set[str] = set()
        for p in staging_dir.iterdir():
            if p.name in SYNC_META_IGNORE or p.name.startswith("."):
                continue
            if p.is_file():
                files.add(p.name)
        return files
    except OSError:
        return None


def _remove_staging_files(staging_dir: Path, names: list[str]) -> None:
    for name in names:
        p = staging_dir / name
        if p.exists():
            p.unlink(missing_ok=True)


def _fmt_mb(num_bytes: int | None) -> str:
    return f"{int(num_bytes or 0) / (1024 * 1024):.1f} MB"


def _dir_has_non_hidden_entry(path: Path) -> bool:
    with os.scandir(path) as it:
        for entry in it:
            if entry.name.startswith(".") or entry.name in SKIP_DIRS or entry.name in SKIP_FILES:
                continue
            return True
    return False


def _is_source_mounted(acc: AccountProfile) -> bool:
    """Fail-closed NFS mount health check: verify source_root has real entries and configured subdirs exist."""
    try:
        if not acc.source_root.is_dir() or not _dir_has_non_hidden_entry(acc.source_root):
            return False
        for sd in acc.source_subdirs:
            if not (acc.source_root / sd).is_dir():
                return False
        return True
    except OSError:
        return False


def _scrub_pin_text(text: str, cfg: Config) -> str:
    out = text
    for acc in cfg.accounts:
        pin = acc.get_pin() or ""
        if len(pin) >= 4 and pin in out:
            out = out.replace(pin, "[REDACTED_PIN]")
    if cfg.api_token and len(cfg.api_token) >= 8 and cfg.api_token in out:
        out = out.replace(cfg.api_token, "[REDACTED_TOKEN]")
    return out


class _PinScrubFilter(logging.Filter):
    """Defense-in-depth: scrub configured PIN values from messages AND exception tracebacks."""

    def __init__(self, cfg: Config) -> None:
        super().__init__()
        self._cfg = cfg
        self._fmt = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        scrubbed_msg = _scrub_pin_text(msg, self._cfg)
        if scrubbed_msg != msg:
            record.msg = scrubbed_msg
            record.args = ()
        if record.exc_info:
            exc_text = self._fmt.formatException(record.exc_info)
            record.exc_text = _scrub_pin_text(exc_text, self._cfg)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = _scrub_pin_text(record.exc_text, self._cfg)
        if record.stack_info:
            record.stack_info = _scrub_pin_text(record.stack_info, self._cfg)
        return True


class _PinScrubFormatter(logging.Formatter):
    """Formatter wrapper ensuring final rendered output (including tracebacks) never contains PINs."""

    def __init__(self, base: logging.Formatter | None, cfg: Config) -> None:
        super().__init__()
        self._base = base or logging.Formatter("%(message)s")
        self._cfg = cfg

    def format(self, record: logging.LogRecord) -> str:
        return _scrub_pin_text(self._base.format(record), self._cfg)


class Dispatcher:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        pin_filter = _PinScrubFilter(cfg)
        # Attach filter to root HANDLERS (not just root logger) so propagated child logger records are scrubbed!
        root_logger = logging.getLogger()
        root_logger.addFilter(pin_filter)
        for h in root_logger.handlers:
            h.addFilter(pin_filter)
            if not isinstance(h.formatter, _PinScrubFormatter):
                h.setFormatter(_PinScrubFormatter(h.formatter, cfg))
        self.db = ProgressDB(cfg.db_path)
        self.notifier = TelegramNotifier(cfg, db=self.db)
        self.adb = AdbController(cfg)
        self.running = True
        self._last_scan = 0.0
        self._last_tx_sample_ts = 0.0
        self._last_tx_bytes: int | None = None
        self._idle_streak = 0
        self._tx_active_since_freeup = False
        self._cooling_active = False
        self._pin_fail_streak: dict[str, int] = {}
        self._residual_freeup_ts: dict[str, float] = {}
        self._push_fail_streak: dict[str, int] = {}
        self._item_push_fails: dict[int, int] = {}
        self._adb_unavail_streak = 0
        self._last_adb_heal_ts = 0.0
        self._wifi_down_streak = 0
        self._last_wifi_heal_ts = 0.0
        self._dir_unavail_streak: dict[str, int] = {}
        self._last_work_gc_ts = 0.0

    def stop(self, *_args: object) -> None:
        log.info("Received stop signal, shutting down cleanly...")
        self.running = False

    def _gc_stale_work_dirs(self, max_age_sec: float = 7200.0) -> None:
        """Self-healing GC: prune orphaned /work/mux_* temp dirs older than max_age_sec left by SIGKILL/OOM."""
        now = time.time()
        if not self.cfg.work_dir.is_dir():
            return
        removed = 0
        for p in self.cfg.work_dir.iterdir():
            if not p.name.startswith("mux_"):
                continue
            try:
                if (now - p.stat().st_mtime) >= max_age_sec:
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        if removed:
            log.info("Self-healing GC removed %d stale /work/mux_* temp dir(s).", removed)

    def _cleanup_hidden_staging_tmps(self, staging_dir: Path) -> None:
        """Remove hidden `.*.tmp` files left behind if killed before two-phase os.replace."""
        if not staging_dir.is_dir():
            return
        for p in staging_dir.iterdir():
            if p.is_file() and p.name.startswith(".") and p.name.endswith(".tmp"):
                p.unlink(missing_ok=True)

    def _recover_interrupted_preparing_batch(self) -> None:
        active = self.db.get_active_batch()
        if active is None:
            return
        batch_id = active["batch_id"]
        if active["status"] == "preparing":
            acc = self.cfg.get_account(active["account"])
            staged_items = self.db.get_batch_items(batch_id, statuses=("staged",))
            # Complete any interrupted two-phase publish BEFORE deleting orphan `.*.tmp` files!
            ready_items = []
            for row in staged_items:
                out_name = row["output_name"]
                if not out_name:
                    self.db.mark_item_failed(row["id"], "Interrupted preparing row missing output_name", batch_id=batch_id)
                    continue
                final_path = acc.staging_dir / out_name
                if not final_path.is_file() and acc.staging_dir.is_dir():
                    matches = sorted(acc.staging_dir.glob(f".{out_name}.*.tmp"))
                    if matches:
                        os.replace(matches[-1], final_path)
                        log.warning("[%s] Completed interrupted two-phase publish for %s during recovery.", acc.name, out_name)
                if final_path.is_file():
                    ready_items.append(row)
                else:
                    self.db.mark_item_failed(row["id"], f"Interrupted preparing file missing after recovery: {out_name}", batch_id=batch_id)
            self._cleanup_hidden_staging_tmps(acc.staging_dir)
            if ready_items:
                total_bytes = sum(int(r["output_size"] or 0) for r in ready_items)
                self.db.update_batch(
                    batch_id,
                    status="staged",
                    item_count=len(ready_items),
                    total_bytes=total_bytes,
                    note=f"recovered_from_preparing(staged={len(ready_items)})",
                )
                log.warning("[%s] Recovered interrupted batch %s -> staged (%d items)", active["account"], batch_id, len(ready_items))
            else:
                self.db.update_batch(batch_id, status="completed", completed_at=time.time(), note="recovered_empty_preparing")
                log.warning("[%s] Closed empty interrupted preparing batch %s", active["account"], batch_id)
        elif active["status"] in ("staged", "pushing"):
            # Crash recovery: if items already transitioned to on_device before update_batch(status='on_device') committed
            staged_items = self.db.get_batch_items(batch_id, statuses=("staged",))
            on_dev_items = self.db.get_batch_items(batch_id, statuses=("on_device",))
            if not staged_items and on_dev_items:
                self.db.update_batch(
                    batch_id,
                    status="on_device",
                    pushed_at=active["pushed_at"] or time.time(),
                    note=f"recovered_to_on_device({len(on_dev_items)})",
                )
                log.warning("[%s] Recovered crash-split batch %s -> on_device (%d items)", active["account"], batch_id, len(on_dev_items))

    def _has_other_pending_account(self, current_acc_name: str) -> bool:
        for acc in self.cfg.enabled_accounts():
            if acc.name == current_acc_name:
                continue
            if self.db.is_paused(acc.name):
                continue
            if self.cfg.test_limit > 0 and self.db.get_kv(f"{acc.name}:test_completed", "0") == "1":
                continue
            if self.db.count_pending(acc.name) > 0:
                return True
        return False

    def _clear_turn_if_account(self, acc_name: str) -> None:
        if self.db.get_kv("turn_account", "") == acc_name:
            self.db.set_kv("turn_account", "")
            self.db.set_kv("turn_started_at", "0")

    def _should_drain_pool(self, acc: AccountProfile, batch_row: object, now: float) -> tuple[bool, str]:
        if self.cfg.test_limit > 0 or self.cfg.pool_refill_min_bytes <= 0 or acc.transport != "adb":
            return True, "classic_batch_mode"
        if self.db.count_pending(acc.name) == 0:
            return True, "account_pending_empty"
        if self.cfg.account_turn_hours > 0:
            turn_acc = self.db.get_kv("turn_account", "")
            turn_start = float(self.db.get_kv("turn_started_at", "0") or 0.0)
            if turn_acc != acc.name or turn_start <= 0:
                turn_start = float(batch_row["created_at"] or now)
                self.db.set_kv("turn_account", acc.name)
                self.db.set_kv("turn_started_at", str(turn_start))
            elapsed = now - turn_start
            if elapsed >= self.cfg.account_turn_hours * 3600.0 and self._has_other_pending_account(acc.name):
                return True, f"turn_elapsed({elapsed / 3600.0:.1f}h)"
        return False, ""

    def _pick_next_account(self) -> AccountProfile | None:
        enabled = self.cfg.enabled_accounts()
        if not enabled:
            return None
        now = time.time()
        # Sticky account turn in production mode: stay with current account until all pending items finish
        # OR ACCOUNT_TURN_HOURS elapses (when another account also has pending work).
        if self.cfg.test_limit == 0:
            turn_acc_name = self.db.get_kv("turn_account", "")
            if turn_acc_name:
                turn_start = float(self.db.get_kv("turn_started_at", "0") or 0.0)
                turn_acc = next((a for a in enabled if a.name == turn_acc_name), None)
                if turn_acc is not None and not self.db.is_paused(turn_acc.name) and self.db.count_pending(turn_acc.name) > 0:
                    turn_expired = (
                        self.cfg.account_turn_hours > 0
                        and turn_start > 0
                        and (now - turn_start) >= self.cfg.account_turn_hours * 3600.0
                        and self._has_other_pending_account(turn_acc.name)
                    )
                    if not turn_expired:
                        if turn_start <= 0:
                            self.db.set_kv("turn_started_at", str(now))
                        return turn_acc

        last_acc = self.db.get_kv("last_served_account", "")
        names = [a.name for a in enabled]
        ordered = enabled
        if last_acc in names:
            idx = names.index(last_acc)
            ordered = enabled[idx + 1 :] + enabled[: idx + 1]

        for acc in ordered:
            if self.db.is_paused(acc.name):
                continue
            if self.cfg.test_limit > 0 and self.db.get_kv(f"{acc.name}:test_completed", "0") == "1":
                continue
            if self.db.count_pending(acc.name) > 0:
                if self.cfg.test_limit == 0:
                    self.db.set_kv("turn_account", acc.name)
                    self.db.set_kv("turn_started_at", str(now))
                return acc
        return None

    def prepare_batch(
        self,
        acc: AccountProfile,
        max_bytes: int,
        max_files: int,
        curated_test_limit: int = 0,
        hard_max_bytes: int | None = None,
    ) -> str | None:
        if not _is_source_mounted(acc):
            log.error("[%s] Source directory %s appears unmounted or empty; refusing prepare_batch (no items marked missing).", acc.name, acc.source_root)
            self.notifier.send(
                f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 源目录挂载异常</b>：<code>{esc(acc.source_root)}</code> 不可达或为空目录（疑似 NFS 断挂），已拒绝打包且未标缺失。",
                dedup_key=f"source_unmounted_{acc.name}",
                cooldown_sec=14400,
            )
            return None

        items = self.db.select_pending_items(
            account=acc.name,
            max_bytes=max_bytes,
            max_files=max_files,
            curated_test_limit=curated_test_limit,
            hard_max_bytes=hard_max_bytes,
        )
        if not items:
            if hard_max_bytes is not None and self.db.count_pending(acc.name) > 0:
                log.warning(
                    "[%s] Pending items exist but none fit within available device storage budget (%s).",
                    acc.name,
                    _fmt_mb(hard_max_bytes),
                )
                self.notifier.send(
                    f"💾 <b>Pixel Photo Sync [{esc(acc.name)}] 单文件超过设备可用空间</b>：待同步文件大于当前可用空间预算（{_fmt_mb(hard_max_bytes)}），已暂缓避免撑爆设备。",
                    dedup_key=f"oversized_item_{acc.name}",
                    cooldown_sec=14400,
                )
            return None

        batch_id = f"{acc.name}-{time.strftime('B%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
        self.db.create_batch(batch_id, acc.name)
        acc.staging_dir.mkdir(parents=True, exist_ok=True)
        log.info("[%s] Preparing batch %s with %d candidate item(s)...", acc.name, batch_id, len(items))

        staged_count, staged_bytes, failed_count, batch_closed = self._stage_rows_into_batch(
            acc=acc,
            batch_id=batch_id,
            items=items,
            max_bytes=max_bytes,
            is_refill=False,
        )
        if batch_closed:
            return None

        if staged_count == 0:
            try:
                self.db.update_batch(
                    batch_id,
                    status="completed",
                    completed_at=time.time(),
                    note=f"0 staged, {failed_count} failed",
                )
            except BatchNotActiveError:
                return None
            if failed_count:
                self.notifier.send(
                    f"⚠️ <b>Pixel Photo Sync [{esc(acc.name)}]</b> 批次 <code>{esc(batch_id)}</code> 封装全部失败 ({failed_count} 项)，请运行 <code>pixel-sync failed --account {esc(acc.name)}</code> 排查。",
                    dedup_key=f"batch_all_failed_{acc.name}",
                    cooldown_sec=7200,
                )
            return None

        try:
            self.db.update_batch(
                batch_id,
                status="staged",
                item_count=staged_count,
                total_bytes=staged_bytes,
                note=f"staged={staged_count}, failed={failed_count}",
            )
        except BatchNotActiveError as exc:
            log.warning("[%s] Batch %s was abandoned before final staged transition (%s).", acc.name, batch_id, exc)
            return None
        if failed_count > 0:
            self.notifier.send(
                f"⚠️ <b>Pixel Photo Sync [{esc(acc.name)}] 批次部分封装失败</b>：批次 <code>{esc(batch_id)}</code> 成功 {staged_count} 项、失败 {failed_count} 项，请运行 <code>pixel-sync failed --account {esc(acc.name)}</code> 排查。",
                dedup_key=f"batch_partial_failed_{acc.name}",
                cooldown_sec=7200,
            )
        log.info(
            "[%s] Batch %s staged into %s: %d file(s), %s (failed=%d)",
            acc.name,
            batch_id,
            acc.staging_dir,
            staged_count,
            _fmt_mb(staged_bytes),
            failed_count,
        )
        return batch_id if self.running else None

    def _stage_rows_into_batch(
        self,
        acc: AccountProfile,
        batch_id: str,
        items: list[object],
        max_bytes: int,
        is_refill: bool = False,
    ) -> tuple[int, int, int, bool]:
        """
        Stage candidate items into hidden `.*.tmp` files using bounded parallel workers (thread-local ExifToolHelper),
        then commit SQLite `mark_item_staged` + atomic `os.replace` strictly on the main thread in deterministic order.
        Returns (staged_count, staged_bytes, failed_count, batch_closed_externally).
        """
        staged_count = 0
        staged_bytes = 0
        failed_count = 0
        workers = max(1, min(int(getattr(self.cfg, "stage_workers", 1) or 1), len(items)))

        def _commit_one(row: object, res_tuple: tuple[str, int, dict] | None, exc_obj: Exception | None) -> str:
            """Returns 'ok' | 'stop_budget' | 'stop_unmounted' | 'closed'."""
            nonlocal staged_count, staged_bytes, failed_count
            tmp_path_str = ""
            if exc_obj is not None:
                if isinstance(exc_obj, FileNotFoundError):
                    if not _is_source_mounted(acc):
                        log.error("[%s] Source mount dropped mid-stage (%s); aborting remaining items!", acc.name, exc_obj)
                        if not is_refill:
                            self.notifier.send(
                                f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 源目录打包中途断挂</b>：<code>{esc(str(exc_obj)[:180])}</code>，已中止本批避免误标缺失。",
                                dedup_key=f"source_unmounted_{acc.name}",
                                cooldown_sec=1800,
                            )
                        return "stop_unmounted"
                    failed_count += 1
                    log.warning("[%s] Source missing for %s: %s", acc.name, row["rel_path"], exc_obj)
                    self.db.mark_item_failed(row["id"], _scrub_pin_text(str(exc_obj), self.cfg), missing=True, batch_id=batch_id)
                    return "ok"
                if isinstance(exc_obj, OSError) and not _is_source_mounted(acc):
                    log.error("[%s] Source I/O error while mount unhealthy (%s); aborting!", acc.name, exc_obj)
                    if not is_refill:
                        self.notifier.send(
                            f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 源目录读取异常</b>：<code>{esc(str(exc_obj)[:180])}</code>，已中止本批避免误标失败。",
                            dedup_key=f"source_unmounted_{acc.name}",
                            cooldown_sec=1800,
                        )
                    return "stop_unmounted"
                failed_count += 1
                log.error("[%s] Failed staging %s (%s): %s", acc.name, row["rel_path"], row["item_type"], exc_obj)
                self.db.mark_item_failed(row["id"], _scrub_pin_text(str(exc_obj), self.cfg), batch_id=batch_id)
                return "ok"

            assert res_tuple is not None
            out_name, out_size, stage_meta = res_tuple
            tmp_path_str = str(stage_meta.get("tmp_path") or "")
            try:
                self.db.mark_item_staged(row["id"], batch_id, out_name, out_size)
                if tmp_path_str:
                    os.replace(tmp_path_str, acc.staging_dir / out_name)
                    tmp_path_str = ""
                staged_count += 1
                staged_bytes += out_size
                if staged_bytes >= max_bytes:
                    return "stop_budget"
                return "ok"
            except BatchNotActiveError as exc:
                if tmp_path_str:
                    Path(tmp_path_str).unlink(missing_ok=True)
                log.warning("[%s] Batch %s abandoned/closed concurrently during stage (%s); stopping cleanly.", acc.name, batch_id, exc)
                return "closed"
            except Exception as exc:
                if tmp_path_str:
                    Path(tmp_path_str).unlink(missing_ok=True)
                failed_count += 1
                log.error("[%s] Failed committing staged %s: %s", acc.name, row["rel_path"], exc)
                self.db.mark_item_failed(row["id"], _scrub_pin_text(str(exc), self.cfg), batch_id=batch_id)
                return "ok"

        if workers <= 1:
            with exiftool.ExifToolHelper() as et:
                for row in items:
                    if not self.running:
                        break
                    res_t = None
                    exc_o = None
                    try:
                        res_t = stage_item(
                            et=et,
                            source_root=acc.source_root,
                            work_dir=self.cfg.work_dir,
                            staging_dir=acc.staging_dir,
                            item_type=row["item_type"],
                            rel_path=row["rel_path"],
                            paired_video_rel=row["paired_video_rel"],
                            defer_publish=True,
                        )
                    except Exception as exc:
                        exc_o = exc
                    action = _commit_one(row, res_t, exc_o)
                    if action == "closed":
                        return staged_count, staged_bytes, failed_count, True
                    if action in ("stop_budget", "stop_unmounted"):
                        break
            return staged_count, staged_bytes, failed_count, False

        tls = threading.local()
        et_pool: list[object] = []
        et_lock = threading.Lock()

        def _get_thread_et(force_new: bool = False):
            et = getattr(tls, "et", None)
            if force_new and et is not None:
                try:
                    if hasattr(et, "terminate"):
                        et.terminate()
                except Exception:
                    pass
                et = None
                tls.et = None
            if et is None or (hasattr(et, "running") and not et.running):
                et = exiftool.ExifToolHelper()
                if hasattr(et, "__enter__"):
                    et.__enter__()
                tls.et = et
                with et_lock:
                    et_pool.append(et)
            return et

        def _stage_one(row: object) -> tuple[object, tuple[str, int, dict] | None, Exception | None]:
            for attempt in range(2):
                try:
                    et = _get_thread_et(force_new=(attempt > 0))
                    res_t = stage_item(
                        et=et,
                        source_root=acc.source_root,
                        work_dir=self.cfg.work_dir,
                        staging_dir=acc.staging_dir,
                        item_type=row["item_type"],
                        rel_path=row["rel_path"],
                        paired_video_rel=row["paired_video_rel"],
                        defer_publish=True,
                    )
                    return row, res_t, None
                except Exception as exc:
                    if attempt == 0 and ("exiftool" in str(exc).lower() or "broken pipe" in str(exc).lower()):
                        log.warning("[%s] ExifTool worker hiccup on %s (%s); respawning worker and retrying once.", acc.name, row["rel_path"], exc)
                        continue
                    return row, None, exc
            return row, None, RuntimeError("stage_one exhausted retries")

        wave_size = max(workers * 4, 8)
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for idx in range(0, len(items), wave_size):
                    if not self.running:
                        break
                    wave = items[idx : idx + wave_size]
                    futures = [pool.submit(_stage_one, r) for r in wave]
                    stop_outer = False
                    for f_i, fut in enumerate(futures):
                        row, res_t, exc_o = fut.result()
                        if stop_outer:
                            if res_t is not None:
                                tp = str(res_t[2].get("tmp_path") or "")
                                if tp:
                                    Path(tp).unlink(missing_ok=True)
                            continue
                        action = _commit_one(row, res_t, exc_o)
                        if action == "closed":
                            # Drain & clean remaining temp files in this wave
                            for rem_fut in futures[f_i + 1 :]:
                                _, rem_res, _ = rem_fut.result()
                                if rem_res is not None:
                                    tp = str(rem_res[2].get("tmp_path") or "")
                                    if tp:
                                        Path(tp).unlink(missing_ok=True)
                            return staged_count, staged_bytes, failed_count, True
                        if action in ("stop_budget", "stop_unmounted"):
                            stop_outer = True
                    if stop_outer:
                        break
        finally:
            for et in et_pool:
                try:
                    if hasattr(et, "__exit__"):
                        et.__exit__(None, None, None)
                    elif hasattr(et, "terminate"):
                        et.terminate()
                except Exception:
                    pass
        return staged_count, staged_bytes, failed_count, False

    def _handle_profile_error(self, acc: AccountProfile, reason: str) -> None:
        if "pin_rejected" in reason:
            cnt = self._pin_fail_streak.get(acc.name, 0) + 1
            self._pin_fail_streak[acc.name] = cnt
            if cnt >= 2:
                self.db.set_paused(True, account=acc.name)
                log.error("[%s] PIN rejected %d times; auto-paused account to prevent Android lockout!", acc.name, cnt)
                self.notifier.send(
                    f"🛑 <b>Pixel Photo Sync [{esc(acc.name)}] PIN 熔断暂停</b>\n"
                    f"连续 {cnt} 次锁屏 PIN 校验失败（<code>{esc(reason)}</code>），已自动暂停账号 <code>{esc(acc.name)}</code> 防止触发系统锁定。请检查 <code>/volume1/docker/pixel-photo-sync/.secrets.env</code> 中 <code>{esc(acc.pin_env)}</code> 后执行 <code>pixel-sync resume --account {esc(acc.name)}</code>。",
                    dedup_key=f"pin_breaker_{acc.name}",
                    cooldown_sec=3600,
                )
        elif "pin_missing" in reason:
            self.notifier.send(
                f"🔒 <b>Pixel Photo Sync [{esc(acc.name)}] 缺少锁屏 PIN</b>\n"
                f"Pixel 1 的 <code>{esc(acc.name)}</code> Profile 处于 PIN 锁屏态，请在 <code>/volume1/docker/pixel-photo-sync/.secrets.env</code> 填写 <code>{esc(acc.pin_env)}</code> 并重启容器。",
                dedup_key=f"pin_missing_{acc.name}",
                cooldown_sec=3600,
            )
        else:
            self.notifier.send(
                f"⚠️ <b>Pixel Photo Sync [{esc(acc.name)}] Profile 切换/唤醒失败</b>\n原因：<code>{esc(reason)}</code>（请检查 <code>data/logs/ui_dump_last.xml</code>）。",
                dedup_key=f"profile_err_{acc.name}",
                cooldown_sec=3600,
            )

    def _handle_thermal_guard(self, serial: str, info: DeviceInfo) -> bool:
        if info.battery_temp_c < 0:
            log.warning("Battery temperature unreadable (%.1fC); failing closed and pausing dispatch until readable.", info.battery_temp_c)
            self.notifier.send(
                "🌡️ <b>Pixel Photo Sync 电池温度读取失败</b>：无法读取 Pixel 1 电池温度，已按 fail-closed 暂停派发等待恢复。",
                dedup_key="battery_temp_unreadable",
                cooldown_sec=3600,
            )
            return True

        if not self._cooling_active and info.battery_temp_c >= self.cfg.max_battery_temp_c:
            self._cooling_active = True
            log.warning(
                "Thermal guard triggered: %.1fC >= %.1fC. Stopping Photos & sleeping screen until <= %.1fC",
                info.battery_temp_c,
                self.cfg.max_battery_temp_c,
                self.cfg.resume_battery_temp_c,
            )
            for uid in sorted({a.android_user_id for a in self.cfg.enabled_accounts()} | {info.current_user_id}):
                if uid >= 0:
                    self.adb.pause_photos_for_cooling(serial, android_user_id=uid)
            self.notifier.send(
                f"🌡️ <b>Pixel Photo Sync 温控保护</b>：Pixel 1 电池温度达到 <b>{info.battery_temp_c:.1f}°C</b>（上限 {self.cfg.max_battery_temp_c:.1f}°C），已暂停 Google Photos 并熄屏降温，待降至 {self.cfg.resume_battery_temp_c:.1f}°C 自动恢复。",
                dedup_key="battery_overheat",
                cooldown_sec=1800,
            )
            return True

        if self._cooling_active:
            if info.battery_temp_c <= self.cfg.resume_battery_temp_c:
                self._cooling_active = False
                log.info("Thermal guard cleared: %.1fC <= %.1fC.", info.battery_temp_c, self.cfg.resume_battery_temp_c)
                active_b = self.db.get_active_batch()
                if active_b is not None:
                    self.adb.nudge_photos_foreground(serial, self.cfg.get_account(active_b["account"]))
                return False
            log.info("Cooling down Pixel 1: %.1fC (target <= %.1fC)", info.battery_temp_c, self.cfg.resume_battery_temp_c)
            return True

        return False

    def _handle_residual_gate(self, serial: str, acc: AccountProfile, count: int, where: str) -> bool:
        """
        Rate-limited residual gate:
        - In TEST_LIMIT > 0 or non-ADB mode: triggers rate-limited Free up space and rotates accounts.
        - In production ADB mode (TEST_LIMIT == 0): tries native Free up space once; if untracked
          residual copies STILL remain in DCIM/PixelSync_*, evicts them from Pixel's temporary folder
          (NAS :ro originals untouched) and returns True so cleanup failure NEVER blocks the next stage!
        """
        now = time.time()
        last_ts = self._residual_freeup_ts.get(acc.name, 0.0)
        if now - last_ts >= 1800:
            self._residual_freeup_ts[acc.name] = now
            log.info("[%s] Residual %d file(s) in %s; triggering rate-limited native Free up space.", acc.name, count, where)
            res = self.adb.trigger_native_free_up_space(serial, acc)
            if "pin_missing" in res["outcome"] or "pin_rejected" in res["outcome"] or "account_mismatch" in res["outcome"]:
                self._handle_profile_error(acc, res["outcome"])
                self._clear_turn_if_account(acc.name)
                self.db.set_kv("last_served_account", acc.name)
                return False

        if self.cfg.test_limit == 0 and acc.transport == "adb":
            rem = self.adb.list_device_sync_files(
                serial,
                acc.device_sync_dir,
                create_if_missing=False,
                android_user_id=acc.android_user_id,
            )
            if not rem:
                return True
            deleted, still_present = self.adb.delete_device_sync_files(
                serial,
                acc.device_sync_dir,
                sorted(rem),
                android_user_id=acc.android_user_id,
            )
            log.warning(
                "[%s] Non-blocking residual recovery in %s: evicted %d untracked temp file(s), %d still present; continuing to next stage without blocking.",
                acc.name,
                where,
                len(deleted),
                len(still_present),
            )
            self.notifier.send(
                f"ℹ️ <b>Pixel Photo Sync [{esc(acc.name)}] 非阻塞残留自愈</b>：<code>{esc(where)}</code> 原生释放未清净的 {len(rem)} 个临时副本已自动清理 {len(deleted)} 个（NAS 原片无损），继续下一阶段不阻塞。",
                dedup_key=f"residual_evict_{acc.name}",
                cooldown_sec=3600,
            )
            return True

        log.warning("[%s] Residual %d file(s) persist in %s (cooldown active); rotating to next account.", acc.name, count, where)
        self.notifier.send(
            f"⚠️ <b>Pixel Photo Sync [{esc(acc.name)}] 残留文件阻断</b>：<code>{esc(where)}</code> 存在 {count} 个未清理残留文件，已暂时跳过该账号优先轮转其他账号，请排查。",
            dedup_key=f"residual_{acc.name}",
            cooldown_sec=3600,
        )
        # Advance rotation cursor so a blocked account never starves the sibling account
        self._clear_turn_if_account(acc.name)
        self.db.set_kv("last_served_account", acc.name)
        return False

    def _step(self) -> None:
        self._recover_interrupted_preparing_batch()
        active = self.db.get_active_batch()

        enabled_accs = self.cfg.enabled_accounts()
        if not enabled_accs and active is None:
            log.info("No enabled accounts configured.")
            return
        all_staging_only = bool(enabled_accs) and all(a.transport == "staging_only" for a in enabled_accs)
        if all_staging_only:
            self._step_staging_only_all(active)
            return

        serial, state, detail = self.adb.find_target_device()
        if state != "ready" or not serial:
            if state == "unauthorized":
                log.warning("Pixel 1 unauthorized: %s", detail)
                self.notifier.send(
                    "📱 <b>Pixel Photo Sync</b>：检测到设备已接入 USB，请在 Pixel 1 屏幕上勾选「始终允许」并点确定授权 ADB 调试。",
                    dedup_key="adb_unauthorized",
                    cooldown_sec=3600,
                )
            elif state == "model_mismatch":
                log.warning("ADB device model mismatch: %s", detail)
            else:
                self._adb_unavail_streak += 1
                log.info("Waiting for Pixel 1 USB ADB (%s, streak=%d): %s", state, self._adb_unavail_streak, detail)
                now_h = time.time()
                if self._adb_unavail_streak >= 3 and (now_h - self._last_adb_heal_ts) >= 300:
                    self._last_adb_heal_ts = now_h
                    self.adb.self_heal_adb_connection(restart_server=(self._adb_unavail_streak >= 10))
            return
        self._adb_unavail_streak = 0

        now_gc = time.time()
        if (now_gc - self._last_work_gc_ts) >= 21600 and (active is None or active["status"] not in ("preparing", "pushing")):
            self._last_work_gc_ts = now_gc
            self._gc_stale_work_dirs()
            if active is None:
                self.adb.cleanup_device_temp_files(serial)

        info = self.adb.get_device_info(serial)
        log.info(
            "Pixel 1 ready: %s (%s) user=%d free=%dMB bat=%d%% temp=%.1fC wifi=%s",
            info.model,
            serial,
            info.current_user_id,
            info.free_mb,
            info.battery_level,
            info.battery_temp_c,
            info.wifi_connected,
        )

        if self._handle_thermal_guard(serial, info):
            return

        if active is not None:
            acc = self.cfg.get_account(active["account"])
            if self.db.is_paused(acc.name):
                # If the paused account's batch has 0 staged & 0 on_device items (crash right before finalize), close it!
                staged_left = self.db.get_batch_items(active["batch_id"], statuses=("staged",))
                on_dev_left = self.db.get_batch_items(active["batch_id"], statuses=("on_device",))
                if not staged_left and not on_dev_left:
                    backed_up_items = self.db.get_batch_items(active["batch_id"], statuses=("backed_up",))
                    if backed_up_items:
                        self._finalize_batch(acc, active["batch_id"], "paused_recovered_cleared", serial=serial)
                    else:
                        self.db.abandon_batch(active["batch_id"], reason="account_paused_empty_batch")
                        self.db.set_kv("last_served_account", acc.name)
                    return
                # If the paused account's batch is NOT yet on device, safely release the global slot
                if not on_dev_left and active["status"] in ("staged", "pushing", "stuck"):
                    if acc.transport == "adb":
                        staged_rows = self.db.get_batch_items(active["batch_id"], statuses=("staged",))
                        _remove_staging_files(acc.staging_dir, [r["output_name"] for r in staged_rows if r["output_name"]])
                        self.db.abandon_batch(active["batch_id"], reason="account_paused_release_slot")
                        self.db.set_kv("last_served_account", acc.name)
                        log.warning("[%s] ADB account paused; released non-on-device batch %s so sibling can proceed.", acc.name, active["batch_id"])
                    else:
                        st_files = _staging_media_files_strict(acc.staging_dir)
                        if st_files is not None and not st_files:
                            self.db.abandon_batch(active["batch_id"], reason="account_paused_empty_staging")
                            self.db.set_kv("last_served_account", acc.name)
                            log.warning("[%s] Staging-only account paused with empty staging; released batch %s.", acc.name, active["batch_id"])
                        else:
                            log.warning("[%s] Staging-only account paused with active/unreadable staging; leaving files intact.", acc.name)
                else:
                    log.info("[%s] Active on_device batch %s paused.", acc.name, active["batch_id"])
                    self.notifier.send(
                        f"⏸️ <b>Pixel Photo Sync [{esc(acc.name)}] 暂停账号持有在机批次</b>：批次 <code>{esc(active['batch_id'])}</code> 已在手机上但账号暂停，兄弟账号暂被阻塞，请执行 <code>pixel-sync resume --account {esc(acc.name)}</code>。",
                        dedup_key=f"paused_on_device_{acc.name}",
                        cooldown_sec=3600,
                    )
                return
            if acc.transport == "staging_only":
                self._advance_staging_only_batch(acc, active)
            elif active["status"] in ("staged", "pushing"):
                if acc.transport == "adb":
                    self._push_batch_via_adb(serial, acc, active)
            elif active["status"] == "stuck":
                # Route stuck batches by ACTUAL item state: NEVER route staged-only push-stuck batches
                # to _monitor_on_device_batch (which would see 0 on_device items and falsely complete!).
                staged_left = self.db.get_batch_items(active["batch_id"], statuses=("staged",))
                on_dev_left = self.db.get_batch_items(active["batch_id"], statuses=("on_device",))
                if staged_left and not on_dev_left:
                    last_upd = float(active["updated_at"] or 0.0)
                    if time.time() - last_upd >= 300:
                        log.info("[%s] Retrying push-stuck batch %s (%d staged items)...", acc.name, active["batch_id"], len(staged_left))
                        if acc.transport == "adb":
                            self._push_batch_via_adb(serial, acc, active)
                elif on_dev_left:
                    self._monitor_on_device_batch(serial, info, acc, active)
                elif self.cfg.test_limit == 0:
                    backed_up_items = self.db.get_batch_items(active["batch_id"], statuses=("backed_up",))
                    if backed_up_items:
                        log.warning("[%s] Self-healing empty stuck batch %s (%d backed_up) -> finalize.", acc.name, active["batch_id"], len(backed_up_items))
                        self._finalize_batch(acc, active["batch_id"], "self_healed_empty_stuck", serial=serial)
                    else:
                        log.warning("[%s] Self-healing empty stuck batch %s (0 items) -> abandon.", acc.name, active["batch_id"])
                        self.db.abandon_batch(active["batch_id"], reason="self_healed_empty_stuck_batch")
                        self._clear_turn_if_account(acc.name)
                        self.db.set_kv("last_served_account", acc.name)
                else:
                    log.error("[%s] Stuck batch %s has 0 staged and 0 on_device items; awaiting operator abandon-batch.", acc.name, active["batch_id"])
            elif active["status"] == "on_device":
                # Crash-recovery: if an interrupted sliding-window refill left staged items on an on_device pool, push them first!
                if acc.transport == "adb":
                    refill_staged = self.db.get_batch_items(active["batch_id"], statuses=("staged",))
                    if refill_staged:
                        for row in refill_staged:
                            out_name = row["output_name"]
                            if out_name and acc.staging_dir.is_dir():
                                final_path = acc.staging_dir / out_name
                                if not final_path.is_file():
                                    matches = sorted(acc.staging_dir.glob(f".{out_name}.*.tmp"))
                                    if matches:
                                        os.replace(matches[-1], final_path)
                        self._cleanup_hidden_staging_tmps(acc.staging_dir)
                        log.warning("[%s] Resuming interrupted pool refill on %s (%d staged item(s))...", acc.name, active["batch_id"], len(refill_staged))
                        self._push_batch_via_adb(serial, acc, active, is_refill=True)
                        return
                self._monitor_on_device_batch(serial, info, acc, active)
            return

        next_acc = self._pick_next_account()
        if next_acc is None:
            log.info("All enabled accounts idle (either completed, paused, or TEST_LIMIT batches finished).")
            return

        if next_acc.transport == "staging_only":
            st_only_files = _staging_media_files_strict(next_acc.staging_dir)
            if st_only_files is None:
                log.error("[%s] Staging dir %s unreadable before prepare; failing closed.", next_acc.name, next_acc.staging_dir)
                self.db.set_kv("last_served_account", next_acc.name)
                return
            if st_only_files:
                log.info("[%s] Staging gate active; waiting for external sync to clear %s", next_acc.name, next_acc.staging_dir)
                self.db.set_kv("last_served_account", next_acc.name)
                return
            self.prepare_batch(next_acc, self.cfg.batch_max_bytes, self.cfg.batch_max_files, self.cfg.test_limit)
            return

        ok_prof, prof_reason = self.adb.ensure_profile_active(serial, next_acc)
        if not ok_prof:
            log.warning("[%s] Cannot activate profile: %s", next_acc.name, prof_reason)
            self._handle_profile_error(next_acc, prof_reason)
            self._clear_turn_if_account(next_acc.name)
            self.db.set_kv("last_served_account", next_acc.name)
            return
        self._pin_fail_streak[next_acc.name] = 0

        if next_acc.transport == "adb":
            dev_files = self.adb.list_device_sync_files(
                serial,
                next_acc.device_sync_dir,
                create_if_missing=True,
                android_user_id=next_acc.android_user_id,
            )
            if dev_files is None:
                log.error("[%s] Device sync dir %s unreadable before prepare; failing closed.", next_acc.name, next_acc.device_sync_dir)
                self.db.set_kv("last_served_account", next_acc.name)
                return
            if dev_files:
                if not self._handle_residual_gate(serial, next_acc, len(dev_files), next_acc.device_sync_dir):
                    return
            next_acc.staging_dir.mkdir(parents=True, exist_ok=True)
            orphan = _staging_media_files_strict(next_acc.staging_dir)
            if orphan is None:
                log.error("[%s] ADB staging dir %s unreadable before prepare; failing closed.", next_acc.name, next_acc.staging_dir)
                self.db.set_kv("last_served_account", next_acc.name)
                return
            if orphan:
                _remove_staging_files(next_acc.staging_dir, list(orphan))

        if info.free_mb < 0:
            log.warning("[%s] Pixel 1 free space unreadable (free_mb=%d); failing closed and refusing new batch.", next_acc.name, info.free_mb)
            self.db.set_kv("last_served_account", next_acc.name)
            return

        avail_budget_mb = info.free_mb - self.cfg.min_device_free_mb
        if avail_budget_mb < 256:
            now_ls = time.time()
            last_ls = self._residual_freeup_ts.get(next_acc.name, 0.0)
            if now_ls - last_ls >= 1800:
                self._residual_freeup_ts[next_acc.name] = now_ls
                log.warning("[%s] Pixel 1 free space low (%d MB < reserve %d MB); triggering rate-limited Free up space", next_acc.name, info.free_mb, self.cfg.min_device_free_mb)
                res_ls = self.adb.trigger_native_free_up_space(serial, next_acc)
                if "pin_missing" in res_ls["outcome"] or "pin_rejected" in res_ls["outcome"] or "account_mismatch" in res_ls["outcome"]:
                    self._handle_profile_error(next_acc, res_ls["outcome"])
            else:
                log.warning("[%s] Pixel 1 free space still low (%d MB); rotating account while freeup cooldown active.", next_acc.name, info.free_mb)
            if self.cfg.test_limit == 0:
                # Self-heal low space: clean orphaned /data/local/tmp transfer leftovers & untracked PixelSync_* copies
                self.adb.cleanup_device_temp_files(serial)
                for candidate_acc in self.cfg.enabled_accounts():
                    if candidate_acc.transport != "adb":
                        continue
                    rem_tmp = self.adb.list_device_sync_files(
                        serial,
                        candidate_acc.device_sync_dir,
                        create_if_missing=False,
                        android_user_id=candidate_acc.android_user_id,
                    )
                    if rem_tmp:
                        self.adb.delete_device_sync_files(
                            serial,
                            candidate_acc.device_sync_dir,
                            sorted(rem_tmp),
                            android_user_id=candidate_acc.android_user_id,
                        )
                reprobe = self.adb.get_device_info(serial)
                if reprobe.free_mb - self.cfg.min_device_free_mb >= 256:
                    log.info("[%s] Self-healed low Pixel 1 storage (%d MB -> %d MB); continuing immediately.", next_acc.name, info.free_mb, reprobe.free_mb)
                    info = reprobe
                    avail_budget_mb = info.free_mb - self.cfg.min_device_free_mb
            if avail_budget_mb < 256:
                self.notifier.send(
                    f"💾 <b>Pixel Photo Sync [{esc(next_acc.name)}]</b>：Pixel 1 剩余空间不足（当前 {info.free_mb} MB，底线 {self.cfg.min_device_free_mb} MB），已触发原生释放空间，暂缓新批次。",
                    dedup_key="low_device_space",
                    cooldown_sec=3600,
                )
                self.db.set_kv("last_served_account", next_acc.name)
                return
        avail_budget_bytes = avail_budget_mb * 1024 * 1024
        dynamic_max_bytes = min(self.cfg.batch_max_bytes, avail_budget_bytes)

        batch_id = self.prepare_batch(
            next_acc,
            dynamic_max_bytes,
            self.cfg.batch_max_files,
            self.cfg.test_limit,
            hard_max_bytes=avail_budget_bytes,
        )
        if not batch_id:
            self.db.set_kv("last_served_account", next_acc.name)
            return
        new_batch = self.db.get_active_batch()
        if new_batch is not None and next_acc.transport == "adb":
            self._push_batch_via_adb(serial, next_acc, new_batch)

    def _step_staging_only_all(self, active: object | None) -> None:
        if active is not None:
            acc = self.cfg.get_account(active["account"])
            if acc.transport != "staging_only":
                log.warning("[%s] Active batch %s is not staging_only (transport=%s); skipping staging_only handler.", acc.name, active["batch_id"], acc.transport)
                return
            self._advance_staging_only_batch(acc, active)
            return
        next_acc = self._pick_next_account()
        if next_acc is None:
            return
        st_files = _staging_media_files_strict(next_acc.staging_dir)
        if st_files is None or st_files:
            self.db.set_kv("last_served_account", next_acc.name)
            return
        self.prepare_batch(next_acc, self.cfg.batch_max_bytes, self.cfg.batch_max_files, self.cfg.test_limit)

    def _advance_staging_only_batch(self, acc: AccountProfile, active: object) -> None:
        batch_id = active["batch_id"]
        remaining = _staging_media_files_strict(acc.staging_dir)
        if remaining is None:
            log.error("[%s] Staging dir %s unavailable during staging_only monitor; refusing fail-open backed_up!", acc.name, acc.staging_dir)
            return
        staged_rows = self.db.get_batch_items(batch_id, statuses=("staged",))
        cleared = [r["output_name"] for r in staged_rows if r["output_name"] and r["output_name"] not in remaining]
        if cleared:
            self.db.mark_items_backed_up_by_output(batch_id, cleared)
        if not self.db.get_batch_items(batch_id, statuses=("staged",)) and not remaining:
            self._finalize_batch(acc, batch_id, "staging_only_cleared")

    def _push_batch_via_adb(self, serial: str, acc: AccountProfile, batch_row: object, is_refill: bool = False) -> None:
        batch_id = batch_row["batch_id"]
        ok_prof, prof_reason = self.adb.ensure_profile_active(serial, acc)
        if not ok_prof:
            self._handle_profile_error(acc, prof_reason)
            return
        self._pin_fail_streak[acc.name] = 0

        if not is_refill:
            self.db.update_batch(batch_id, status="pushing")
        items = self.db.get_batch_items(batch_id, statuses=("staged",))
        existing_on_device = self.adb.list_device_sync_files(
            serial,
            acc.device_sync_dir,
            create_if_missing=True,
            android_user_id=acc.android_user_id,
        )
        if existing_on_device is None:
            log.error("[%s] Device sync directory %s unreadable before push; failing closed.", acc.name, acc.device_sync_dir)
            return
        pushed_names: list[str] = []
        expected_hashes: dict[str, str] = {}
        to_push: list[tuple[object, Path, str]] = []

        for row in items:
            if not self.running:
                return
            out_name = row["output_name"]
            if not out_name:
                continue
            local_file = acc.staging_dir / out_name
            if not local_file.exists():
                self.db.mark_item_failed(row["id"], f"Staged file missing before push: {out_name}", batch_id=batch_id)
                continue
            if out_name in existing_on_device:
                pushed_names.append(out_name)
                expected_hashes[out_name] = sha256_file(local_file)
            else:
                to_push.append((row, local_file, out_name))

        row_by_out = {r["output_name"]: r for r in items if r["output_name"]}
        use_batch_push = len(to_push) > 1 and ("push_file" not in self.adb.__dict__)
        if use_batch_push:
            try:
                ok_names, fail_map = self.adb.push_files_batch(
                    serial,
                    acc.device_sync_dir,
                    [(lp, nm) for _, lp, nm in to_push],
                    android_user_id=acc.android_user_id,
                    chunk_files=int(getattr(self.cfg, "push_chunk_files", 25) or 25),
                    account_label=acc.name,
                )
            except Exception as exc:
                ok_names, fail_map = [], {to_push[0][2]: str(exc)}
            if fail_map:
                # Immediate single-file fault isolation (production mode):
                # A single non-transport file failure MUST NEVER block the other files in the batch!
                # Transport/disk-wide errors (offline/not found/no space/protocol fault) still fall through
                # to batch-level retry so transient USB drops never falsely mark healthy files `failed`.
                isolated_any = False
                if self.cfg.test_limit == 0:
                    for fname, ferr in list(fail_map.items()):
                        low_err = ferr.lower()
                        if any(k in low_err for k in ("device offline", "not found", "closed", "no space left", "protocol fault", "timeout")):
                            continue
                        row_obj = row_by_out.get(fname)
                        if row_obj is None:
                            continue
                        rid = int(row_obj["id"])
                        self._item_push_fails.pop(rid, None)
                        self.db.mark_item_failed(rid, _scrub_pin_text(f"adb_push_item_isolated: {ferr[:140]}", self.cfg), batch_id=batch_id)
                        _remove_staging_files(acc.staging_dir, [fname])
                        fail_map.pop(fname, None)
                        isolated_any = True
                        log.warning("[%s] Isolated failed push item %s immediately (%s); continuing batch without blocking.", acc.name, fname, ferr[:120])
                if fail_map:
                    first_name, first_err = next(iter(fail_map.items()))
                    fails = self._push_fail_streak.get(batch_id, 0) + 1
                    self._push_fail_streak[batch_id] = fails
                    log.error(
                        "[%s] Batch push error (%d failed, first=%s, streak=%d): %s",
                        acc.name,
                        len(fail_map),
                        first_name,
                        fails,
                        first_err,
                    )
                    if fails >= 5:
                        if is_refill:
                            staged_names = [r["output_name"] for r in items if r["output_name"]]
                            requeued_r = self.db.requeue_batch_items_by_output(
                                batch_id, staged_names, reason=f"refill_push_failed_requeued({fails})"
                            )
                            _remove_staging_files(acc.staging_dir, staged_names)
                            log.warning(
                                "[%s] Refill push failed %d times on %s; requeued %d staged refill item(s) to pending so active on_device pool stays unblocked.",
                                acc.name,
                                fails,
                                batch_id,
                                requeued_r,
                            )
                            self._push_fail_streak.pop(batch_id, None)
                        elif self.cfg.test_limit == 0:
                            log.warning("[%s] Non-blocking push recovery: abandoning failed batch %s after %d attempts so next stage/sibling is never blocked.", acc.name, batch_id, fails)
                            self._push_fail_streak.pop(batch_id, None)
                            _remove_staging_files(acc.staging_dir, [r["output_name"] for r in items if r["output_name"]])
                            self.db.abandon_batch(batch_id, reason=_scrub_pin_text(f"adb_push_failed_nonblocking({fails}): {first_err[:120]}", self.cfg))
                            self._clear_turn_if_account(acc.name)
                            self.db.set_kv("last_served_account", acc.name)
                        else:
                            self.db.update_batch(batch_id, status="stuck", note=_scrub_pin_text(f"adb_push_failed({fails}): {first_err[:120]}", self.cfg))
                        self.notifier.send(
                            f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] ADB 推送连续失败</b>\n"
                            f"批次 <code>{esc(batch_id)}</code> 推送 <code>{esc(first_name)}</code> 连续失败 {fails} 次：<code>{esc(first_err[:180])}</code>。",
                            dedup_key=f"push_stuck_{batch_id}",
                            cooldown_sec=3600,
                        )
                    return
                if isolated_any:
                    self._push_fail_streak.pop(batch_id, None)
            ok_set = set(ok_names)
            for row_obj, local_file, out_name in to_push:
                if out_name in ok_set:
                    self._item_push_fails.pop(int(row_obj["id"]), None)
                    pushed_names.append(out_name)
                    expected_hashes[out_name] = sha256_file(local_file)
        else:
            for row_obj, local_file, out_name in to_push:
                if not self.running:
                    return
                try:
                    self.adb.push_file(
                        serial,
                        acc.device_sync_dir,
                        local_file,
                        out_name,
                        android_user_id=acc.android_user_id,
                    )
                except Exception as exc:
                    err_s = str(exc)
                    low_err = err_s.lower()
                    if self.cfg.test_limit == 0 and not any(k in low_err for k in ("device offline", "not found", "closed", "no space left", "protocol fault", "timeout")):
                        rid = int(row_obj["id"])
                        self._item_push_fails.pop(rid, None)
                        self.db.mark_item_failed(rid, _scrub_pin_text(f"adb_push_item_isolated: {err_s[:140]}", self.cfg), batch_id=batch_id)
                        _remove_staging_files(acc.staging_dir, [out_name])
                        log.warning("[%s] Isolated failed push item %s immediately (%s); continuing batch without blocking.", acc.name, out_name, err_s[:120])
                        continue
                    fails = self._push_fail_streak.get(batch_id, 0) + 1
                    self._push_fail_streak[batch_id] = fails
                    log.error("[%s] Push error for %s (streak=%d): %s", acc.name, out_name, fails, exc)
                    if fails >= 5:
                        if is_refill:
                            staged_names = [r["output_name"] for r in items if r["output_name"]]
                            requeued_r = self.db.requeue_batch_items_by_output(
                                batch_id, staged_names, reason=f"refill_push_failed_requeued({fails})"
                            )
                            _remove_staging_files(acc.staging_dir, staged_names)
                            log.warning(
                                "[%s] Refill push failed %d times on %s; requeued %d staged refill item(s) to pending so active on_device pool stays unblocked.",
                                acc.name,
                                fails,
                                batch_id,
                                requeued_r,
                            )
                            self._push_fail_streak.pop(batch_id, None)
                        elif self.cfg.test_limit == 0:
                            log.warning("[%s] Non-blocking push recovery: abandoning failed batch %s after %d attempts so next stage/sibling is never blocked.", acc.name, batch_id, fails)
                            self._push_fail_streak.pop(batch_id, None)
                            _remove_staging_files(acc.staging_dir, [r["output_name"] for r in items if r["output_name"]])
                            self.db.abandon_batch(batch_id, reason=_scrub_pin_text(f"adb_push_failed_nonblocking({fails}): {err_s[:120]}", self.cfg))
                            self._clear_turn_if_account(acc.name)
                            self.db.set_kv("last_served_account", acc.name)
                        else:
                            self.db.update_batch(batch_id, status="stuck", note=_scrub_pin_text(f"adb_push_failed({fails}): {err_s[:120]}", self.cfg))
                        self.notifier.send(
                            f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] ADB 推送连续失败</b>\n"
                            f"批次 <code>{esc(batch_id)}</code> 推送 <code>{esc(out_name)}</code> 连续失败 {fails} 次：<code>{esc(err_s[:180])}</code>。",
                            dedup_key=f"push_stuck_{batch_id}",
                            cooldown_sec=3600,
                        )
                    return
                self._item_push_fails.pop(int(row_obj["id"]), None)
                pushed_names.append(out_name)
                expected_hashes[out_name] = sha256_file(local_file)

        if not pushed_names:
            if is_refill:
                log.warning("[%s] Pool refill on %s had 0 pushable staged files; preserving active on_device pool.", acc.name, batch_id)
                return
            log.error("[%s] Batch %s had 0 pushable staged files; abandoning batch (refusing false on_device/test_completed).", acc.name, batch_id)
            self.db.abandon_batch(batch_id, reason="no_staged_files_available_to_push")
            self.notifier.send(
                f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 推送前中转文件丢失</b>：批次 <code>{esc(batch_id)}</code> 无可推送文件，已安全中止该批次（不会误判验收完成）。",
                dedup_key=f"push_empty_{batch_id}",
                cooldown_sec=3600,
            )
            return

        mismatched = self.adb.verify_pushed_hashes(
            serial,
            acc.device_sync_dir,
            expected_hashes,
            android_user_id=acc.android_user_id,
        )
        if mismatched is None:
            fails = self._push_fail_streak.get(batch_id, 0) + 1
            self._push_fail_streak[batch_id] = fails
            log.error("[%s] SHA-256 verification tool failed on device (streak=%d); refusing fail-open on_device.", acc.name, fails)
            if fails >= 5:
                self._push_fail_streak.pop(batch_id, None)
                if is_refill:
                    staged_names = [r["output_name"] for r in items if r["output_name"]]
                    self.db.requeue_batch_items_by_output(
                        batch_id, staged_names, reason=f"refill_sha256_verify_failed_requeued({fails})"
                    )
                    _remove_staging_files(acc.staging_dir, staged_names)
                    log.warning("[%s] Refill SHA-256 verify failed %d times on %s; requeued staged refill items to keep pool unblocked.", acc.name, fails, batch_id)
                else:
                    _remove_staging_files(acc.staging_dir, pushed_names)
                    self.db.abandon_batch(batch_id, reason=f"sha256_verify_failed_{fails}")
                    self._clear_turn_if_account(acc.name)
                    self.db.set_kv("last_served_account", acc.name)
            self.notifier.send(
                f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 设备端 SHA-256 校验失败</b>：批次 <code>{esc(batch_id)}</code> 无法校验文件完整性（连续 {fails} 次），已拒绝盲目放行。",
                dedup_key=f"hash_verify_err_{batch_id}",
                cooldown_sec=3600,
            )
            return
        if mismatched:
            log.warning("[%s] SHA-256 mismatch on %d file(s), re-pushing once", acc.name, len(mismatched))
            for name in mismatched:
                local_file = acc.staging_dir / name
                if local_file.exists():
                    try:
                        self.adb.push_file(
                            serial,
                            acc.device_sync_dir,
                            local_file,
                            name,
                            android_user_id=acc.android_user_id,
                            replace_existing=True,
                        )
                    except Exception as exc:
                        log.warning("[%s] SHA-256 mismatch re-push failed for %s: %s", acc.name, name, exc)
            retry_res = self.adb.verify_pushed_hashes(
                serial,
                acc.device_sync_dir,
                {n: expected_hashes[n] for n in mismatched},
                android_user_id=acc.android_user_id,
            )
            if (
                self.cfg.test_limit == 0
                and retry_res is not None
                and 0 < len(retry_res) < len(pushed_names)
            ):
                # Single/subset SHA-256 failure after retry MUST NOT block the verified good files!
                # Isolate ONLY the failing files (evict from Pixel, remove staging copy, mark `failed`)
                # and deliver all verified files in the same tick.
                bad_set = set(retry_res)
                self.adb.delete_device_sync_files(
                    serial,
                    acc.device_sync_dir,
                    sorted(bad_set),
                    android_user_id=acc.android_user_id,
                )
                _remove_staging_files(acc.staging_dir, sorted(bad_set))
                for bad_name in sorted(bad_set):
                    bad_row = row_by_out.get(bad_name)
                    if bad_row is not None:
                        self.db.mark_item_failed(bad_row["id"], "sha256_mismatch_isolated_after_retry", batch_id=batch_id)
                pushed_names = [nm for nm in pushed_names if nm not in bad_set]
                log.warning(
                    "[%s] Isolated %d SHA-256 mismatched file(s) after retry; continuing with %d verified file(s).",
                    acc.name,
                    len(bad_set),
                    len(pushed_names),
                )
            elif retry_res is None or len(retry_res) > 0:
                fails = self._push_fail_streak.get(batch_id, 0) + 1
                self._push_fail_streak[batch_id] = fails
                log.error("[%s] SHA-256 still mismatched or unavailable after retry (streak=%d)", acc.name, fails)
                if fails >= 5:
                    self._push_fail_streak.pop(batch_id, None)
                    if is_refill:
                        staged_names = [r["output_name"] for r in items if r["output_name"]]
                        self.db.requeue_batch_items_by_output(
                            batch_id, staged_names, reason=f"refill_sha256_mismatch_requeued({fails})"
                        )
                        _remove_staging_files(acc.staging_dir, staged_names)
                        log.warning("[%s] Refill SHA-256 mismatch failed %d times on %s; requeued staged refill items to keep pool unblocked.", acc.name, fails, batch_id)
                    else:
                        _remove_staging_files(acc.staging_dir, pushed_names)
                        self.db.abandon_batch(batch_id, reason=f"sha256_mismatch_{fails}")
                        self._clear_turn_if_account(acc.name)
                        self.db.set_kv("last_served_account", acc.name)
                    self.notifier.send(
                        f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 连续 SHA-256 校验不匹配</b>：批次 <code>{esc(batch_id)}</code> 已连续失败 {fails} 次，已暂停本轮放行待排查。",
                        dedup_key=f"hash_mismatch_{batch_id}",
                        cooldown_sec=3600,
                    )
                return

        self._push_fail_streak.pop(batch_id, None)
        self.adb.register_media_batch(serial, acc.device_sync_dir, pushed_names, android_user_id=acc.android_user_id)
        self.adb.nudge_photos_foreground(serial, acc)

        via_label = "USB-ADB + SHA-256" if acc.android_user_id == 0 else f"USB-ADB MediaStore (user {acc.android_user_id}) + SHA-256"
        self._mark_batch_on_device(serial, acc, batch_row, pushed_names, via_label, is_refill=is_refill)

    def _mark_batch_on_device(
        self,
        serial: str,
        acc: AccountProfile,
        batch_row: object,
        output_names: list[str],
        via: str,
        is_refill: bool = False,
    ) -> None:
        batch_id = batch_row["batch_id"]
        moved = self.db.mark_batch_items_on_device_by_output(batch_id, output_names)
        if moved == 0:
            if is_refill:
                return
            log.error("[%s] Batch %s had 0 items transitioned to on_device; abandoning instead of creating empty monitor.", acc.name, batch_id)
            self.db.abandon_batch(batch_id, reason="zero_items_marked_on_device")
            return
        # Defensive invariant: no staged rows may remain after a batch leaves push/delivery stage
        for stray in self.db.get_batch_items(batch_id, statuses=("staged",)):
            self.db.mark_item_failed(stray["id"], "Stray staged item not included in delivered output set", batch_id=batch_id)
        now = time.time()
        pool_items = self.db.get_batch_items(batch_id, statuses=("on_device",))
        pool_bytes = sum(int(r["output_size"] or 0) for r in pool_items)
        if is_refill:
            self.db.update_batch(
                batch_id,
                status="on_device",
                item_count=len(pool_items),
                total_bytes=pool_bytes,
                pushed_at=now,
                freeup_attempts=0,
                note=f"pool_refilled(+{moved}, active={len(pool_items)}/{_fmt_mb(pool_bytes)})",
            )
            self._last_tx_sample_ts = now
            self._last_tx_bytes = self.adb.get_photos_tx_bytes(serial, android_user_id=acc.android_user_id)
            self._idle_streak = 0
            log.info(
                "[%s] Pool %s refilled +%d file(s) via %s -> active pool=%d file(s), %s.",
                acc.name,
                batch_id,
                moved,
                via,
                len(pool_items),
                _fmt_mb(pool_bytes),
            )
            return

        self.db.update_batch(batch_id, status="on_device", pushed_at=now, freeup_attempts=0, freeup_executed_at=None, note=f"delivered_via:{via}")
        self._last_tx_sample_ts = now
        self._last_tx_bytes = self.adb.get_photos_tx_bytes(serial, android_user_id=acc.android_user_id)
        self._idle_streak = 0
        self._tx_active_since_freeup = False
        log.info("[%s] Batch %s delivered via %s (%d files, %s).", acc.name, batch_id, via, moved, _fmt_mb(batch_row["total_bytes"]))
        if self.cfg.test_limit > 0:
            self.notifier.send(
                f"🧪 <b>Pixel Photo Sync [{esc(acc.name)}] 试跑批次已送达（{esc(via)}）</b>\n"
                f"批次：<code>{esc(batch_id)}</code>（{moved} 个文件，{_fmt_mb(batch_row['total_bytes'])}）\n"
                f"<b>首次必查</b>：请在 Pixel 1 的 <code>{esc(acc.name)}</code> Profile 打开 Google Photos → 设备上的照片 → 确认 <code>PixelSync_{esc(acc.name)}</code> 已开启备份，并检查 Live Photo 动态有声与原画质不占空间。",
                dedup_key=f"test_pushed_{batch_id}",
                cooldown_sec=3600,
            )

    def _refill_on_device_pool(self, serial: str, info: DeviceInfo, acc: AccountProfile, batch_row: object) -> bool:
        """
        Dynamic sliding-window pool maintainer:
        When an active on_device pool drops below BATCH_MAX_BYTES by >= POOL_REFILL_MIN_BYTES
        (and the account's turn is still active with pending items), stage & push newest-first items
        directly into the active pool to top it back up to ~BATCH_MAX_BYTES without waiting for empty!
        """
        batch_id = batch_row["batch_id"]
        if batch_row["status"] != "on_device" or info.free_mb < 0:
            return False
        avail_budget_mb = info.free_mb - self.cfg.min_device_free_mb
        if avail_budget_mb < 256:
            return False
        avail_budget_bytes = avail_budget_mb * 1024 * 1024

        on_dev_items = self.db.get_batch_items(batch_id, statuses=("on_device",))
        cur_bytes = sum(int(r["output_size"] or 0) for r in on_dev_items)
        cur_count = len(on_dev_items)
        pool_deficit_bytes = min(self.cfg.batch_max_bytes - cur_bytes, avail_budget_bytes)
        pool_deficit_files = self.cfg.batch_max_files - cur_count
        if pool_deficit_bytes < self.cfg.pool_refill_min_bytes or pool_deficit_files <= 0:
            return False
        if not _is_source_mounted(acc):
            log.error("[%s] Source %s unmounted during pool refill; skipping refill fail-closed.", acc.name, acc.source_root)
            return False

        items = self.db.select_pending_items(
            account=acc.name,
            max_bytes=pool_deficit_bytes,
            max_files=pool_deficit_files,
            curated_test_limit=0,
            hard_max_bytes=avail_budget_bytes,
        )
        if not items:
            return False

        acc.staging_dir.mkdir(parents=True, exist_ok=True)
        log.info(
            "[%s] Sliding-window pool refill on %s: current=%d/%s, topping up +%d candidate(s) (deficit=%s, dev_free=%dMB)...",
            acc.name,
            batch_id,
            cur_count,
            _fmt_mb(cur_bytes),
            len(items),
            _fmt_mb(pool_deficit_bytes),
            info.free_mb,
        )

        staged_count, _, _, batch_closed = self._stage_rows_into_batch(
            acc=acc,
            batch_id=batch_id,
            items=items,
            max_bytes=pool_deficit_bytes,
            is_refill=True,
        )
        if batch_closed or staged_count == 0:
            return False

        self._push_batch_via_adb(serial, acc, batch_row, is_refill=True)
        return True

    def _get_remaining_output_names(self, serial: str, acc: AccountProfile) -> set[str] | None:
        if acc.transport == "adb":
            return self.adb.list_device_sync_files(
                serial,
                acc.device_sync_dir,
                create_if_missing=False,
                android_user_id=acc.android_user_id,
            )
        return _staging_media_files_strict(acc.staging_dir)

    def _finalize_batch(self, acc: AccountProfile, batch_id: str, note: str, serial: str | None = None) -> None:
        leftover_active = self.db.get_batch_items(batch_id, statuses=("staged", "on_device"))
        if leftover_active:
            log.error(
                "[%s] Refusing to finalize batch %s as completed: %d item(s) still staged/on_device!",
                acc.name,
                batch_id,
                len(leftover_active),
            )
            self.notifier.send(
                f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 批次结单异常</b>：批次 <code>{esc(batch_id)}</code> 仍有 {len(leftover_active)} 个未终态项，已拒绝静默结单，请检查 <code>pixel-sync status</code>。",
                dedup_key=f"finalize_leftover_{batch_id}",
                cooldown_sec=3600,
            )
            return
        now = time.time()
        batch_meta = self.db.conn.execute("SELECT item_count, note FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        expected_item_count = int(batch_meta["item_count"] or 0) if batch_meta else 0
        backed_up_count = len(self.db.get_batch_items(batch_id, statuses=("backed_up",)))
        failed_in_batch = len(self.db.get_batch_items(batch_id, statuses=("failed", "missing")))
        self.db.update_batch(
            batch_id,
            status="completed",
            completed_at=now,
            freeup_attempts=0,
            freeup_executed_at=None,
            note=f"{note}(backed_up={backed_up_count})",
        )
        self.db.set_kv("last_served_account", acc.name)
        log.info("[%s] Batch %s finalized (%s, backed_up=%d, failed=%d)! Next tick will rotate accounts.", acc.name, batch_id, note, backed_up_count, failed_in_batch)
        if failed_in_batch > 0:
            self.notifier.send(
                f"⚠️ <b>Pixel Photo Sync [{esc(acc.name)}] 批次结单含失败项</b>：批次 <code>{esc(batch_id)}</code> 完成 {backed_up_count} 项、失败/缺失 {failed_in_batch} 项，请运行 <code>pixel-sync failed --account {esc(acc.name)}</code> 排查。",
                dedup_key=f"finalize_failed_{batch_id}",
                cooldown_sec=3600,
            )
        if (
            self.cfg.test_limit > 0
            and expected_item_count > 0
            and backed_up_count > 0
            and failed_in_batch == 0
            and backed_up_count >= expected_item_count
        ):
            self.db.set_kv(f"{acc.name}:test_completed", "1")
            self.notifier.send(
                f"✅ <b>Pixel Photo Sync [{esc(acc.name)}] 试跑闭环验收完成</b>\n"
                f"批次 <code>{esc(batch_id)}</code>（{backed_up_count} 项）已由 Google Photos 原生释放空间清空。\n"
                f"请务必在 photos.google.com 网页端抽查试跑样本的 Live Photo 动态播放、声音及原画质不占空间；全部确认后将 <code>TEST_LIMIT=0</code> 即可放开全量轮转。",
                dedup_key=f"test_done_{batch_id}",
                cooldown_sec=3600,
            )
        elif self.cfg.test_limit > 0:
            log.warning(
                "[%s] Batch %s finalized with backed_up=%d expected=%d failed=%d; NOT marking test_completed!",
                acc.name,
                batch_id,
                backed_up_count,
                expected_item_count,
                failed_in_batch,
            )

    def _monitor_on_device_batch(self, serial: str, info: DeviceInfo, acc: AccountProfile, batch_row: object) -> None:
        batch_id = batch_row["batch_id"]
        now = time.time()

        batch_items = self.db.get_batch_items(batch_id, statuses=("on_device",))
        if not batch_items:
            # Crash recovery: if all items already became backed_up right before _finalize_batch ran
            staged_left = self.db.get_batch_items(batch_id, statuses=("staged",))
            backed_up_items = self.db.get_batch_items(batch_id, statuses=("backed_up",))
            if not staged_left and backed_up_items:
                log.warning("[%s] Recovering crash-split batch %s with %d backed_up items -> finalize.", acc.name, batch_id, len(backed_up_items))
                self._finalize_batch(acc, batch_id, "recovered_cleared", serial=serial)
                return
            if self.cfg.test_limit == 0 and not staged_left:
                log.warning("[%s] Self-healing empty on_device batch %s (0 items) -> abandon.", acc.name, batch_id)
                self.db.abandon_batch(batch_id, reason="self_healed_empty_on_device_batch")
                self._clear_turn_if_account(acc.name)
                self.db.set_kv("last_served_account", acc.name)
                return
            log.error("[%s] Batch %s entered monitor with 0 on_device items; refusing false cleared completion!", acc.name, batch_id)
            return

        if acc.profile_kind != "work" and info.current_user_id != acc.android_user_id:
            ok_prof, prof_reason = self.adb.ensure_profile_active(serial, acc)
            if not ok_prof:
                self._handle_profile_error(acc, prof_reason)
                return

        present_files = self._get_remaining_output_names(serial, acc)
        if present_files is None:
            streak = self._dir_unavail_streak.get(batch_id, 0) + 1
            self._dir_unavail_streak[batch_id] = streak
            log.error("[%s] Batch %s: target directory unavailable/unmounted (streak=%d); refusing fail-open backed_up!", acc.name, batch_id, streak)
            if acc.transport == "adb" and streak >= 2:
                log.info("[%s] Self-healing unavailable device storage/MediaStore by re-activating profile...", acc.name)
                self.adb.ensure_profile_active(serial, acc)
            self.notifier.send(
                f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 存储目录异常</b>：批次 <code>{esc(batch_id)}</code> 监控目录不可访问，已拒绝误标已完成，请检查设备/挂载。",
                dedup_key=f"dir_missing_{batch_id}",
                cooldown_sec=14400,
            )
            return
        self._dir_unavail_streak.pop(batch_id, None)

        pushed_at = float(batch_row["pushed_at"] or now)
        # Bounded authorization window: ONLY accept vanished files as backed_up within FREEUP_AUTH_WINDOW_SEC
        # of a confirmed `freed_ok` UI completion! Prevents sticky lifetime fail-open after partial freeups.
        freeup_exec_at = batch_row["freeup_executed_at"]
        in_freeup_auth_window = (
            freeup_exec_at is not None and 0.0 <= (now - float(freeup_exec_at)) <= FREEUP_AUTH_WINDOW_SEC
        )
        expected_out_names = {r["output_name"] for r in batch_items if r["output_name"]}
        vanished_files = expected_out_names - present_files
        if not in_freeup_auth_window and vanished_files:
            if self.cfg.test_limit == 0:
                # Production non-blocking mode (zero data loss, zero stall):
                # External deletions (e.g. Google Photos syncing cloud Trash during Quota Reclaim)
                # MUST NEVER mark items backed_up AND MUST NEVER freeze the pipeline!
                # Return ONLY the vanished items safely to `pending` so Pixel 1 re-uploads fresh copies,
                # while keeping the remaining on-device files moving cleanly!
                vanished_sorted = sorted(vanished_files)
                requeued_cnt = self.db.requeue_batch_items_by_output(
                    batch_id,
                    vanished_sorted,
                    reason=f"requeued_vanished_outside_freeup({len(vanished_sorted)})",
                )
                if acc.transport == "adb":
                    _remove_staging_files(acc.staging_dir, vanished_sorted)
                surviving = self.db.get_batch_items(batch_id, statuses=("on_device",))
                log.warning(
                    "[%s] Batch %s (%s): %d file(s) vanished outside Free up space window (e.g. cloud Trash sync); "
                    "requeued %d item(s) safely to pending (NEVER backed_up), %d surviving on device.",
                    acc.name,
                    batch_id,
                    acc.transport,
                    len(vanished_sorted),
                    requeued_cnt,
                    len(surviving),
                )
                self.notifier.send(
                    f"🔄 <b>Pixel Photo Sync [{esc(acc.name)}] 非阻塞自愈（外部删除退回重传）</b>\n"
                    f"批次 <code>{esc(batch_id)}</code> 有 <b>{len(vanished_sorted)}</b> 个文件在释放窗口外消失（常见于网页端「洗配额」移入回收站触发手机同步删除）。\n"
                    f"已安全退回 <code>pending</code>（绝不误标已备份，NAS 原片无损）待自动重传；其余 <b>{len(surviving)}</b> 个文件继续正常推进，不阻塞流水线。",
                    dedup_key=f"vanished_requeue_{batch_id}",
                    cooldown_sec=3600,
                )
                if not surviving:
                    backed_up_items = self.db.get_batch_items(batch_id, statuses=("backed_up",))
                    if backed_up_items:
                        self._finalize_batch(acc, batch_id, f"requeued_vanished({len(vanished_sorted)})", serial=serial)
                    else:
                        self.db.abandon_batch(batch_id, reason=f"all_vanished_requeued({len(vanished_sorted)})")
                        self._clear_turn_if_account(acc.name)
                        self.db.set_kv("last_served_account", acc.name)
                    return
                surviving_bytes = sum(int(r["output_size"] or 0) for r in surviving)
                self.db.update_batch(
                    batch_id,
                    status="on_device",
                    item_count=len(surviving),
                    total_bytes=surviving_bytes,
                    freeup_executed_at=None,
                    note=f"requeued_vanished({len(vanished_sorted)}), surviving={len(surviving)}",
                )
                batch_row = self.db.get_active_batch() or batch_row
                batch_items = surviving
            else:
                log.error(
                    "[%s] Batch %s (%s): %d file(s) vanished outside confirmed Free up space window! Marking stuck (refusing fail-open backed_up).",
                    acc.name,
                    batch_id,
                    acc.transport,
                    len(vanished_files),
                )
                self.db.update_batch(batch_id, status="stuck", freeup_executed_at=None, note=f"vanished_outside_freeup_window({len(vanished_files)})")
                self.notifier.send(
                    f"🚨 <b>Pixel Photo Sync [{esc(acc.name)}] 异常清空拦截</b>\n"
                    f"批次 <code>{esc(batch_id)}</code>（{esc(acc.transport)}）在非释放空间窗口内发生 <b>{len(vanished_files)}</b> 个文件消失（疑似手机端手动误删）。程序已拦截，未标记为已备份；若确认已手动释放，可执行 <code>pixel-sync abandon-batch --batch-id {esc(batch_id)}</code>。",
                    dedup_key=f"wipe_guard_{batch_id}",
                    cooldown_sec=43200,
                )
                return

        cleared = [r["output_name"] for r in batch_items if r["output_name"] and r["output_name"] not in present_files]
        if cleared:
            self.db.mark_items_backed_up_by_output(batch_id, cleared)
            if acc.transport == "adb":
                _remove_staging_files(acc.staging_dir, cleared)
            log.info("[%s] Batch %s: %d file(s) verified cleared -> backed_up", acc.name, batch_id, len(cleared))

        remaining_items = self.db.get_batch_items(batch_id, statuses=("on_device",))
        if not remaining_items:
            self._finalize_batch(acc, batch_id, "cleared", serial=serial)
            return

        # Sliding-window pool top-up: if active pool has >= POOL_REFILL_MIN_BYTES room and account's turn is active,
        # immediately refill back up to BATCH_MAX_BYTES (~5 GB) without waiting for full drain!
        draining, drain_reason = self._should_drain_pool(acc, batch_row, now)
        if not draining and batch_row["status"] == "on_device":
            if self._refill_on_device_pool(serial, info, acc, batch_row):
                return
        elif draining and drain_reason.startswith("turn_elapsed"):
            log.info("[%s] Sticky turn elapsed (%s); draining remaining %d item(s) before rotating accounts.", acc.name, drain_reason, len(remaining_items))

        if not info.wifi_connected:
            self._wifi_down_streak += 1
            log.warning("[%s] Pixel 1 has no active network/Wi-Fi (streak=%d); waiting...", acc.name, self._wifi_down_streak)
            if self._wifi_down_streak >= 2 and (now - self._last_wifi_heal_ts) >= 300:
                self._last_wifi_heal_ts = now
                log.info("[%s] Self-healing Pixel 1 Wi-Fi via svc wifi enable...", acc.name)
                self.adb.ensure_wifi_enabled(serial)
            self.notifier.send(
                "📶 <b>Pixel Photo Sync</b>：检测到 Pixel 1 当前未连接 Wi-Fi/网络，已尝试自动重连并暂停释放空间等待网络恢复。",
                dedup_key="no_wifi",
                cooldown_sec=14400,
            )
            return
        self._wifi_down_streak = 0

        if now - pushed_at < self.cfg.min_wait_after_push_sec:
            return

        should_try_freeup = False
        if now - self._last_tx_sample_ts >= self.cfg.upload_sample_interval_sec:
            cur_tx = self.adb.get_photos_tx_bytes(serial, android_user_id=acc.android_user_id)
            if cur_tx is not None and self._last_tx_bytes is not None:
                delta = max(0, cur_tx - self._last_tx_bytes)
                log.info(
                    "[%s] Batch %s upload monitor: remaining=%d/%d photos_tx_delta=%s idle_streak=%d/%d",
                    acc.name,
                    batch_id,
                    len(remaining_items),
                    len(batch_items),
                    _fmt_mb(delta),
                    self._idle_streak,
                    self.cfg.upload_idle_windows,
                )
                if delta < self.cfg.upload_idle_threshold_bytes:
                    self._idle_streak += 1
                    if self._idle_streak == 1:
                        self.adb.nudge_photos_foreground(serial, acc)
                else:
                    self._idle_streak = 0
                    self._tx_active_since_freeup = True
            else:
                # Fail-safe (P1-4): when tx counter is unreadable on Android 10, NEVER assume idle!
                # Rely on the gentle periodic_freeup_sec cadence instead of hammering Free up space.
                log.debug("[%s] Photos tx telemetry unavailable; relying on periodic_freeup_sec cadence.", acc.name)
                self._idle_streak = 0
            self._last_tx_bytes = cur_tx
            self._last_tx_sample_ts = now

            if self._idle_streak >= self.cfg.upload_idle_windows:
                should_try_freeup = True

        last_freeup = float(batch_row["last_freeup_at"] or pushed_at)
        if now - last_freeup >= self.cfg.periodic_freeup_sec:
            should_try_freeup = True

        if not should_try_freeup:
            return

        attempts = int(batch_row["freeup_attempts"] or 0)
        if batch_row["status"] == "stuck" and (now - last_freeup < 1800):
            return

        log.info("[%s] Triggering Google Photos native Free up space (batch=%s, attempt=%d)...", acc.name, batch_id, attempts + 1)
        res = self.adb.trigger_native_free_up_space(serial, acc)
        self._idle_streak = 0
        log.info("[%s] Free up space result: %s", acc.name, res)

        if "pin_missing" in res["outcome"] or "pin_rejected" in res["outcome"] or "account_mismatch" in res["outcome"]:
            self.db.update_batch(batch_id, last_freeup_at=now, note=_scrub_pin_text(res["detail"], self.cfg))
            self._handle_profile_error(acc, res["outcome"])
            return

        # Strictly require confirmed UI completion (`freed_ok`, NEVER `freed_timeout`) to authorize vanished files!
        # Settle local/MediaStore deletes INSIDE a deadline-bounded poll, then clear `freeup_executed_at=None`!
        freeup_confirmed = res["outcome"] == "freed_ok"
        post_now = time.time()
        total_cleared_now = 0
        post_list_unavailable = False
        if freeup_confirmed:
            self.db.update_batch(batch_id, freeup_executed_at=post_now)
            settle_timeout = FREEUP_SETTLE_TIMEOUT_SEC
            quiet_timeout = min(FREEUP_SETTLE_QUIET_SEC, settle_timeout)
            poll_step = 3.0
            settle_start = time.monotonic()
            settle_deadline = settle_start + settle_timeout
            last_activity = settle_start

            while self.running:
                now_mono = time.monotonic()
                effective_deadline = min(settle_deadline, last_activity + quiet_timeout)
                sleep_sec = min(poll_step, max(0.0, effective_deadline - now_mono))
                if sleep_sec > 0:
                    end_s = now_mono + sleep_sec
                    while self.running and time.monotonic() < end_s:
                        time.sleep(min(1.0, max(0.0, end_s - time.monotonic())))
                if not self.running:
                    break

                cur_check = self._get_remaining_output_names(serial, acc)
                if cur_check is None:
                    post_list_unavailable = True
                    if time.monotonic() >= min(settle_deadline, last_activity + quiet_timeout):
                        break
                    continue
                post_list_unavailable = False
                cur_remaining = self.db.get_batch_items(batch_id, statuses=("on_device",))
                cleared_step = [r["output_name"] for r in cur_remaining if r["output_name"] and r["output_name"] not in cur_check]
                if cleared_step:
                    self.db.mark_items_backed_up_by_output(batch_id, cleared_step)
                    if acc.transport == "adb":
                        _remove_staging_files(acc.staging_dir, cleared_step)
                    total_cleared_now += len(cleared_step)
                    last_activity = time.monotonic()
                    self.db.update_batch(batch_id, freeup_executed_at=time.time())
                    log.info("[%s] Post-freeup settle: %d file(s) cleared by Google Photos!", acc.name, len(cleared_step))

                if not self.db.get_batch_items(batch_id, statuses=("on_device",)):
                    break
                now_after = time.monotonic()
                if now_after >= settle_deadline or (now_after - last_activity) >= quiet_timeout:
                    break

            if not self.running:
                # Interrupted mid-settlement by SIGTERM: preserve bounded freeup_executed_at for restart recovery
                log.info("[%s] Interrupted during post-freeup settlement; preserving bounded auth window for restart.", acc.name)
                return

        if freeup_confirmed and post_list_unavailable and total_cleared_now == 0:
            # Record last_freeup_at so transient listing failure never causes 30s UI hammering!
            self.db.update_batch(batch_id, last_freeup_at=now, freeup_executed_at=None, note=f"{res['outcome']}:post_list_unavailable")
            return

        was_tx_active = self._tx_active_since_freeup
        if freeup_confirmed and total_cleared_now > 0:
            attempts = 0
        elif res["outcome"] == "nothing_to_free_up" and was_tx_active:
            log.info("[%s] Free up space reported nothing ready while upload TX was active; keeping attempts=%d.", acc.name, attempts)
        else:
            attempts += 1
        self._tx_active_since_freeup = False

        still_left = self.db.get_batch_items(batch_id, statuses=("on_device",))
        if not still_left:
            self._finalize_batch(acc, batch_id, res["outcome"], serial=serial)
            return

        # Non-blocking cleanup failure handoff (production ADB mode):
        # Cleanup failures NEVER block the next batch, refill, or sibling account rotation!
        # - Small stubborn stragglers (<= 25 files): mark `failed` (NEVER `backed_up`), evict temp copies from Pixel,
        #   finalize batch cleanly, and immediately move on.
        # - Large whole-batch cleanup failure (> 25 files): evict temp copies from Pixel to protect storage,
        #   abandon batch so all un-cleared items return safely to `pending`, and rotate immediately.
        eff_max_attempts = (
            min(2, self.cfg.max_stuck_freeup_attempts)
            if (draining and self.cfg.test_limit == 0 and acc.transport == "adb")
            else self.cfg.max_stuck_freeup_attempts
        )
        if self.cfg.test_limit == 0 and acc.transport == "adb" and attempts >= eff_max_attempts:
            self._release_cleanup_failed_batch(serial, acc, batch_id, still_left, res, draining=draining)
            return

        # Self-heal stalled Google Photos backup queue: if Free up space found nothing ready with zero TX,
        # restart Google Photos and nudge MediaScanner on remaining files so stalled uploads resume!
        if (
            self.cfg.test_limit == 0
            and acc.transport == "adb"
            and not was_tx_active
            and attempts == 1
            and total_cleared_now == 0
            and res["outcome"] == "nothing_to_free_up"
        ):
            self.adb.restart_photos_and_rescan(
                serial,
                acc,
                remaining_names=[r["output_name"] for r in still_left if r["output_name"]],
            )

        still_bytes = sum(int(r["output_size"] or 0) for r in still_left)
        new_status = "stuck" if attempts >= self.cfg.max_stuck_freeup_attempts else "on_device"
        # Consume authorization token for surviving files after settlement deadline (zero lingering fail-open window!)
        update_fields: dict[str, object] = {
            "status": new_status,
            "last_freeup_at": now,
            "freeup_executed_at": None,
            "freeup_attempts": attempts,
            "note": _scrub_pin_text(f"{res['outcome']}: {res['detail'][:120]}", self.cfg),
        }
        if self.cfg.test_limit == 0:
            update_fields["item_count"] = len(still_left)
            update_fields["total_bytes"] = still_bytes
        self.db.update_batch(batch_id, **update_fields)
        if new_status == "stuck":
            sample_names = ", ".join(r["output_name"] or r["rel_path"] for r in still_left[:5])
            self.notifier.send(
                f"⚠️ <b>Pixel Photo Sync [{esc(acc.name)}] 批次滞留提醒</b>\n"
                f"批次 <code>{esc(batch_id)}</code> 经 {attempts} 次原生释放空间后仍有 <b>{len(still_left)}</b> 个文件未清（程序严禁盲删）。\n"
                f"样例：<code>{esc(sample_names)}</code>\n"
                f"上次 UI 状态：<code>{esc(res['outcome'])}</code>（详情见 <code>/volume1/docker/pixel-photo-sync/data/logs/ui_dump_{esc(acc.name)}.xml</code>）。",
                dedup_key=f"stuck_{batch_id}",
                cooldown_sec=43200,
            )

    def _release_cleanup_failed_batch(
        self,
        serial: str,
        acc: AccountProfile,
        batch_id: str,
        still_left: list[object],
        res: dict[str, object],
        draining: bool = False,
    ) -> None:
        """
        Non-blocking release when Google Photos cleanup fails repeatedly:
        - NEVER falsely marks un-cleared files as `backed_up`.
        - NEVER touches NAS :ro originals.
        - Evicts temporary copies from Pixel's managed DCIM/PixelSync_* dir (best-effort) so Pixel never fills up.
        - Closes/abandons the batch so the next batch or sibling account starts immediately with zero stall.
        """
        out_names = [r["output_name"] for r in still_left if r["output_name"]]
        sample_names = ", ".join(r["output_name"] or r["rel_path"] for r in still_left[:5])
        reason_short = _scrub_pin_text(f"{res.get('outcome', 'unknown')}: {str(res.get('detail', ''))[:100]}", self.cfg)

        deleted_dev, still_dev = self.adb.delete_device_sync_files(
            serial,
            acc.device_sync_dir,
            out_names,
            android_user_id=acc.android_user_id,
        )
        _remove_staging_files(acc.staging_dir, out_names)

        if len(still_left) <= 25:
            err_msg = f"freeup_failed_quarantined({reason_short})"
            for row in still_left:
                self.db.mark_item_failed(row["id"], err_msg, batch_id=batch_id)
            if draining:
                self._clear_turn_if_account(acc.name)
            self._finalize_batch(acc, batch_id, f"nonblocking_quarantined({len(still_left)})", serial=serial)
            log.warning(
                "[%s] Non-blocking cleanup handoff on %s: quarantined %d stubborn item(s) as failed (evicted %d/%d from Pixel, %d left on device); advancing immediately.",
                acc.name,
                batch_id,
                len(still_left),
                len(deleted_dev),
                len(out_names),
                len(still_dev),
            )
            self.notifier.send(
                f"⏭️ <b>Pixel Photo Sync [{esc(acc.name)}] 非阻塞隔离滞留项</b>\n"
                f"批次 <code>{esc(batch_id)}</code> 清理失败遗留 <b>{len(still_left)}</b> 个顽固文件，已从手机临时目录清退 {len(deleted_dev)} 个并标为 <code>failed</code>（NAS 原片无损，绝不误标已备份），立即进入下一阶段不阻塞。\n"
                f"样例：<code>{esc(sample_names)}</code>",
                dedup_key=f"nonblocking_quarantine_{batch_id}",
                cooldown_sec=3600,
            )
        else:
            self.db.abandon_batch(batch_id, reason=f"freeup_failed_nonblocking_requeue({reason_short})")
            self._clear_turn_if_account(acc.name)
            self.db.set_kv("last_served_account", acc.name)
            log.warning(
                "[%s] Non-blocking cleanup handoff on %s: requeued %d un-cleared item(s) to pending (evicted %d/%d from Pixel); rotating accounts immediately.",
                acc.name,
                batch_id,
                len(still_left),
                len(deleted_dev),
                len(out_names),
            )
            self.notifier.send(
                f"⏭️ <b>Pixel Photo Sync [{esc(acc.name)}] 清理失败非阻塞轮转</b>\n"
                f"批次 <code>{esc(batch_id)}</code> 仍有 <b>{len(still_left)}</b> 个文件未能释放（<code>{esc(str(res.get('outcome', '')))}</code>），已清退手机临时副本 {len(deleted_dev)} 个并将条目退回 <code>pending</code> 待后重传，立即切换下一账号不阻塞。",
                dedup_key=f"nonblocking_requeue_{batch_id}",
                cooldown_sec=3600,
            )

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self._recover_interrupted_preparing_batch()
        api_handle = start_api_server_background(self.cfg)
        acc_desc = ", ".join(
            f"{a.name}(uid={a.android_user_id}/{a.profile_kind}/{a.transport})" for a in self.cfg.enabled_accounts()
        )
        log.info(
            "Starting multi-account pixel-photo-sync (accounts=[%s], test_limit=%d, batch_max=%s/%d files, temp=%.1fC->%.1fC)",
            acc_desc,
            self.cfg.test_limit,
            _fmt_mb(self.cfg.batch_max_bytes),
            self.cfg.batch_max_files,
            self.cfg.max_battery_temp_c,
            self.cfg.resume_battery_temp_c,
        )

        while self.running:
            try:
                now = time.time()
                if now - self._last_scan >= self.cfg.scan_interval_sec:
                    scan_all_accounts(self.cfg, self.db)
                    self._last_scan = time.time()

                if self.db.is_paused():
                    log.debug("Global dispatcher paused.")
                else:
                    self._step()
            except BatchNotActiveError as exc:
                log.warning("Active batch transitioned externally (e.g. abandon-batch): %s", exc)
            except Exception as exc:
                log.exception("Unhandled error in dispatcher loop: %s", exc)
                self.notifier.send(
                    f"🚨 <b>Pixel Photo Sync 异常</b>：<code>{esc(str(exc)[:300])}</code>",
                    dedup_key=f"loop_exc_{type(exc).__name__}",
                    cooldown_sec=7200,
                )

            for _ in range(self.cfg.loop_interval_sec):
                if not self.running:
                    break
                time.sleep(1)

        if api_handle is not None:
            api_srv, _ = api_handle
            try:
                api_srv.shutdown()
                api_srv.server_close()
            except Exception:
                pass
        self.db.close()
        log.info("Dispatcher exited cleanly.")


def main() -> None:
    cfg = Config.from_env()
    Dispatcher(cfg).run_forever()


if __name__ == "__main__":
    main()
