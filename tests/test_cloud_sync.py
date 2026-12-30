from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


def _fresh_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

from app.adb_ctrl import AdbController, DeviceInfo
from app.cloud_sync import extract_canonical_stem, import_cloud_inventory, plan_cloud_cleanup
from app.config import AccountProfile, Config
from app.db import ProgressDB
from app.dispatcher import Dispatcher
from app.muxer_wrap import make_safe_flat_name


def _make_test_config(root: Path, accounts: tuple[AccountProfile, ...]) -> Config:
    return Config(
        profiles_path=root / "profiles.json",
        accounts=accounts,
        staging_root=root / "staging",
        work_dir=root / "work",
        data_dir=root / "data",
        db_path=root / "data" / "progress.db",
        logs_dir=root / "data" / "logs",
        stability_seconds=120,
        batch_max_bytes=2 * 1024**3,
        batch_max_files=200,
        pool_refill_min_bytes=0,
        account_turn_hours=12.0,
        min_device_free_mb=4096,
        max_battery_temp_c=42.0,
        resume_battery_temp_c=36.0,
        test_limit=5,
        adb_server_socket="tcp:127.0.0.1:15037",
        adb_device_serial="",
        pixel_model_filter="pixel|sailfish|marlin",
        scan_interval_sec=300,
        loop_interval_sec=30,
        min_wait_after_push_sec=90,
        upload_sample_interval_sec=60,
        upload_idle_windows=3,
        upload_idle_threshold_bytes=262144,
        periodic_freeup_sec=1200,
        max_stuck_freeup_attempts=6,
        tg_relay_url="http://127.0.0.1:8877/v1/send",
        tg_thread_id=7,
        tg_enabled=False,
    )


def _make_account(
    root: Path,
    name: str = "alice",
    uid: int = 0,
    transport: str = "adb",
    google_email: str = "owner@example.com",
) -> AccountProfile:
    return AccountProfile(
        name=name,
        enabled=True,
        source_root=root / "src" / name,
        source_subdirs=(),
        staging_dir=root / "staging" / name,
        android_user_id=uid,
        profile_kind="primary" if uid == 0 else "secondary",
        profile_label="Owner" if uid == 0 else name,
        pin_env="",
        transport=transport,
        device_sync_dir=f"/sdcard/DCIM/PixelSync_{name}" if uid == 0 else f"/storage/emulated/{uid}/DCIM/PixelSync_{name}",
        google_email=google_email,
    )


class TestRedTeamRegressions(unittest.TestCase):
    def test_p0_1_pin_never_leaks_on_subprocess_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_test_config(root, (_make_account(root),))
            adb = AdbController(cfg)
            secret_pin = "849271"
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["adb", "shell", f"input text '{secret_pin}'"], 30)):
                with self.assertRaises(RuntimeError) as ctx:
                    adb._shell("SER123", f"input text '{secret_pin}'", redact_on_error=True)
                self.assertNotIn(secret_pin, str(ctx.exception))
                self.assertIn("[REDACTED]", str(ctx.exception))

    def test_p0_2_db_single_active_batch_and_skipped_cloud_requeue(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = ProgressDB(root / "progress.db")
            db.create_batch("alice-B1", "alice")
            # Second concurrent active batch MUST fail at SQLite engine level
            with self.assertRaises(sqlite3.IntegrityError):
                db.create_batch("bob-B2", "bob")

            # skipped_cloud item modified locally MUST re-queue to pending
            db.upsert_discovered("alice", "2023/IMG_1.HEIC", "photo", 1000, 1700000000.0)
            db.conn.execute("UPDATE items SET status='skipped_cloud' WHERE rel_path='2023/IMG_1.HEIC'")
            db.commit()
            act = db.upsert_discovered("alice", "2023/IMG_1.HEIC", "photo", 2000, 1700000500.0)
            self.assertEqual(act, "requeued")
            status = db.conn.execute("SELECT status FROM items WHERE rel_path='2023/IMG_1.HEIC'").fetchone()["status"]
            self.assertEqual(status, "pending")
            db.close()

    def test_p0_2_legacy_migration_without_batches_or_kv_tables(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT UNIQUE, item_type TEXT, "
                "size INTEGER, mtime REAL, paired_video_rel TEXT, paired_video_size INTEGER, paired_video_mtime REAL, "
                "status TEXT, batch_id TEXT, output_name TEXT, output_size INTEGER, error_msg TEXT, retry_count INTEGER, "
                "created_at REAL, updated_at REAL)"
            )
            conn.execute(
                "INSERT INTO items(rel_path, item_type, size, mtime, status, created_at, updated_at) "
                "VALUES('a.heic', 'live_photo', 100, 1.0, 'pending', 1.0, 1.0)"
            )
            conn.commit()
            conn.close()
            db = ProgressDB(db_path)
            row = db.conn.execute("SELECT account, has_motion FROM items WHERE rel_path='a.heic'").fetchone()
            self.assertEqual(row["account"], "primary")
            self.assertEqual(row["has_motion"], 1)
            db.close()

    def test_p0_3_launch_app_uses_resolved_component_for_secondary_user(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_test_config(root, (_make_account(root, "bob", uid=10, transport="adb"),))
            adb = AdbController(cfg)
            calls: list[str] = []

            def fake_shell(serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                calls.append(cmd)
                if "resolve-activity" in cmd:
                    return 0, "com.google.android.apps.photos/.home.HomeActivity", ""
                if "am start --user 10 -n" in cmd:
                    return 0, "Starting: Intent", ""
                return 1, "", "unexpected"

            with patch.object(adb, "_shell", side_effect=fake_shell):
                ok = adb._launch_app("SER1", "com.google.android.apps.photos", android_user_id=10)
            self.assertTrue(ok)
            self.assertTrue(any("resolve-activity --brief --user 10" in c for c in calls))
            self.assertTrue(any("am start --user 10 -n com.google.android.apps.photos/.home.HomeActivity" in c for c in calls))

    def test_p0_2_secondary_user_premature_empty_mediastore_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2023/IMG_1.HEIC", "photo", 1000, 1700000000.0)
            disp.db.create_batch("bob-B1", "bob")
            row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "bob-B1", "IMG_1.heic", 1000)
            disp.db.mark_batch_items_status("bob-B1", "staged", "on_device")
            import time as _t
            disp.db.update_batch("bob-B1", status="on_device", pushed_at=_t.time(), last_freeup_at=None)

            from app.adb_ctrl import DeviceInfo
            info = DeviceInfo(serial="S1", state="device", current_user_id=10, wifi_connected=True)
            batch = disp.db.get_active_batch()
            with patch.object(disp.adb, "list_device_sync_files", return_value=set()):
                disp._monitor_on_device_batch("S1", info, acc, batch)

            # Must NOT mark backed_up when MediaStore emptied before any Free up space ever ran!
            st_item = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (row_id,)).fetchone()["status"]
            st_batch = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='bob-B1'").fetchone()["status"]
            self.assertEqual(st_item, "on_device")
            self.assertEqual(st_batch, "stuck")
            disp.db.close()

    def test_canonical_stem_normalizes_and_separates_bursts(self) -> None:
        self.assertEqual(extract_canonical_stem("iPhone_2023_09_IMG_3010_eb926f1234.heic"), "img_3010")
        self.assertEqual(extract_canonical_stem("IMG_3010.HEIC"), "img_3010")
        self.assertEqual(extract_canonical_stem("IMG_3010(1).MOV"), "img_3010")
        self.assertEqual(extract_canonical_stem("MVIMG_20261201_075416.jpg"), "mvimg_20261201_075416")
        self.assertNotEqual(extract_canonical_stem("IMG_3010.HEIC"), extract_canonical_stem("IMG_3011.HEIC"))

    def test_import_cloud_account_guard_and_strict_matching(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice")
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)

            db.upsert_discovered("alice", "2023/IMG_1001.HEIC", "live_photo", 2000000, 1700000100.0, "2023/IMG_1001.MOV", 3000000, 1700000100.0, has_motion=True)
            db.upsert_discovered("alice", "2023/IMG_1002.HEIC", "live_photo", 2100000, 1700000200.0, "2023/IMG_1002.MOV", 3100000, 1700000200.0, has_motion=True)
            db.upsert_discovered("alice", "2023/IMG_1003.HEIC", "live_photo", 2200000, 1700000300.0, "2023/IMG_1003.MOV", 3200000, 1700000300.0, has_motion=True)
            db.upsert_discovered("alice", "2023/IMG_1004.JPG", "photo", 1500000, 1700000400.0)
            # Same stem & size as IMG_1004, but taken 1 year later -> MUST NOT SKIP
            db.upsert_discovered("alice", "2024/IMG_1004.JPG", "photo", 1500000, 1731536400.0)
            db.commit()

            # Wrong account inventory MUST be rejected
            wrong_inv = root / "wrong.json"
            wrong_inv.write_text(
                json.dumps({"account": "bob", "google_email": "owner@example.com", "exported_at": _fresh_iso(), "items": []}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                import_cloud_inventory(cfg, db, acc, wrong_inv, apply=False)

            cloud = {
                "account": "alice",
                "google_email": "owner@example.com",
                "exported_at": _fresh_iso(),
                "items": [
                    {"mediaKey": "m1", "dedupKey": "d1", "fileName": "IMG_1001.HEIC", "timestamp": 1700000100000, "resWidth": 4032, "resHeight": 3024, "size": 5000000, "isLivePhoto": True, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "m2", "dedupKey": "d2", "fileName": "IMG_1002.HEIC", "timestamp": 1700000200000, "resWidth": 4032, "resHeight": 3024, "size": 5200000, "isLivePhoto": True, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "m3", "dedupKey": "d3", "fileName": "IMG_1003.HEIC", "timestamp": 1700000300000, "resWidth": 4032, "resHeight": 3024, "size": 2200000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "m4", "dedupKey": "d4", "fileName": "IMG_1004.JPG", "timestamp": 1700000400000, "resWidth": 4032, "resHeight": 3024, "size": 1500000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                ],
            }
            inv = root / "cloud.json"
            inv.write_text(json.dumps(cloud), encoding="utf-8")

            res = import_cloud_inventory(cfg, db, acc, inv, skip_quota_consuming=False, apply=True)
            self.assertEqual(res["skip_cloud_live"], 1)
            self.assertEqual(res["skip_cloud_exact"], 1)
            self.assertEqual(res["keep_to_reclaim_quota"], 1)
            self.assertEqual(res["keep_to_replace_static"], 1)
            self.assertEqual(res["keep_new"], 1)  # 2024/IMG_1004.JPG NOT skipped!
            self.assertEqual(res["saved_bytes"], 2000000 + 3000000 + 1500000)

            statuses = {r["rel_path"]: r["status"] for r in db.conn.execute("SELECT rel_path, status FROM items").fetchall()}
            self.assertEqual(statuses["2024/IMG_1004.JPG"], "pending")
            db.close()

    def test_p0_4_and_p0_5_cleanup_fail_closed_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cloud = {
                "account": "alice",
                "google_email": "owner@example.com",
                "exported_at": _fresh_iso(),
                "items": [
                    # 1+2) Live + old static + orphan 2s MOV -> auto trash old static & orphan MOV
                    {"mediaKey": "live_new", "dedupKey": "dk_live", "fileName": "iPhone_2023_09_IMG_3010_eb926f1234.heic", "timestamp": 1700001000000, "creationTimestamp": 1798000000000, "resWidth": 4032, "resHeight": 3024, "size": 5900000, "isLivePhoto": True, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "static_old", "dedupKey": "dk_static", "fileName": "IMG_3010.HEIC", "timestamp": 1700001000500, "creationTimestamp": 1700005000000, "resWidth": 3024, "resHeight": 4032, "size": 2300000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "mov_orphan", "dedupKey": "dk_mov", "fileName": "IMG_3010.MOV", "timestamp": 1700001000000, "creationTimestamp": 1700005001000, "resWidth": 1440, "resHeight": 1080, "size": 3500000, "duration": 2100, "isLivePhoto": False, "takesUpSpace": True, "isOwned": True},
                    # Burst sibling same second -> NEVER trashed
                    {"mediaKey": "burst_sibling", "dedupKey": "dk_burst", "fileName": "IMG_3011.HEIC", "timestamp": 1700001000200, "resWidth": 4032, "resHeight": 3024, "size": 2400000, "isLivePhoto": False, "takesUpSpace": False, "isOwned": True},
                    # 3) Shared dedupKey with keeper -> MUST go to manual_review_only, NEVER auto-trash!
                    {"mediaKey": "sh_keep", "dedupKey": "dk_shared", "fileName": "IMG_4000.JPG", "timestamp": 1700002000000, "resWidth": 4000, "resHeight": 3000, "size": 4000000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "sh_dup", "dedupKey": "dk_shared", "fileName": "IMG_4000.JPG", "timestamp": 1700002000000, "resWidth": 4000, "resHeight": 3000, "size": 4000000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    # 4) Edited variant (same stem/time/dims, DIFFERENT size, both zero quota) -> MUST go to manual_review_only!
                    {"mediaKey": "ed_v1", "dedupKey": "dk_v1", "fileName": "IMG_5000.JPG", "timestamp": 1700003000000, "resWidth": 4000, "resHeight": 3000, "size": 5000000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "ed_v2", "dedupKey": "dk_v2", "fileName": "IMG_5000(1).JPG", "timestamp": 1700003000000, "resWidth": 4000, "resHeight": 3000, "size": 3100000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    # 5) Missing dimensions -> fail-closed, NEVER auto-trashed!
                    {"mediaKey": "nodim_1", "dedupKey": "dk_nd1", "fileName": "IMG_6000.JPG", "timestamp": 1700004000000, "resWidth": None, "resHeight": None, "size": 2000000, "isLivePhoto": False, "takesUpSpace": False, "isOwned": True},
                    {"mediaKey": "nodim_2", "dedupKey": "dk_nd2", "fileName": "IMG_6000.JPG", "timestamp": 1700004000000, "resWidth": 4000, "resHeight": 3000, "size": 2000000, "isLivePhoto": False, "takesUpSpace": True, "isOwned": True},
                    # 6) Exact same-size duplicate with distinct dedupKeys -> auto-trash older/inferior copy
                    {"mediaKey": "ex_keep", "dedupKey": "dk_ex1", "fileName": "IMG_7000.JPG", "timestamp": 1700005000000, "resWidth": 4000, "resHeight": 3000, "size": 4500000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                    {"mediaKey": "ex_dup", "dedupKey": "dk_ex2", "fileName": "IMG_7000(1).JPG", "timestamp": 1700005000000, "resWidth": 4000, "resHeight": 3000, "size": 4500000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": False, "isOwned": True},
                ],
            }
            inv = root / "cloud.json"
            inv.write_text(json.dumps(cloud), encoding="utf-8")

            res = plan_cloud_cleanup("alice", inv, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(set(plan["trash_media_keys"]), {"static_old", "mov_orphan", "ex_dup"})
            self.assertEqual(len(plan["trash_media_keys"]), len(plan["trash_dedup_keys"]))
            self.assertNotIn("burst_sibling", plan["trash_media_keys"])
            self.assertNotIn("sh_dup", plan["trash_media_keys"])
            self.assertNotIn("ed_v2", plan["trash_media_keys"])
            self.assertNotIn("nodim_2", plan["trash_media_keys"])
            self.assertEqual(plan["summary"]["manual_review_only"], 2)

    def test_r2_late_wipe_beyond_120s_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2023/IMG_2.HEIC", "photo", 1000, 1700000000.0)
            disp.db.create_batch("bob-B2", "bob")
            row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "bob-B2", "IMG_2.heic", 1000)
            disp.db.mark_batch_items_status("bob-B2", "staged", "on_device")
            import time as _t
            # 1 hour AFTER pushed_at (well beyond 120s), still no freeup ever ran!
            disp.db.update_batch("bob-B2", status="on_device", pushed_at=_t.time() - 3600, last_freeup_at=None)

            info = DeviceInfo(serial="S1", state="device", current_user_id=10, wifi_connected=True)
            batch = disp.db.get_active_batch()
            with patch.object(disp.adb, "list_device_sync_files", return_value=set()):
                disp._monitor_on_device_batch("S1", info, acc, batch)

            st_item = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (row_id,)).fetchone()["status"]
            st_batch = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='bob-B2'").fetchone()["status"]
            self.assertEqual(st_item, "on_device")
            self.assertEqual(st_batch, "stuck")
            disp.db.close()

    def test_r2_verify_pushed_hashes_fail_closed_and_empty_push_never_completes_test(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)

            # 1) verify_pushed_hashes returns None when sha256sum fails on device
            with patch.object(disp.adb, "_shell", return_value=(127, "", "sha256sum: not found")):
                self.assertIsNone(disp.adb.verify_pushed_hashes("S1", acc.device_sync_dir, {"a.jpg": "deadbeef"}))

            # 2) All staged files missing before push -> batch abandoned, test_completed stays 0!
            disp.db.upsert_discovered("alice", "2023/IMG_9.JPG", "photo", 1000, 1700000000.0)
            disp.db.create_batch("alice-B9", "alice")
            row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "alice-B9", "missing_staged.jpg", 1000)
            batch = disp.db.get_active_batch()
            with patch.object(disp.adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(disp.adb, "list_device_sync_files", return_value=set()):
                disp._push_batch_via_adb("S1", acc, batch)

            b_status = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='alice-B9'").fetchone()["status"]
            self.assertEqual(b_status, "abandoned")
            self.assertEqual(disp.db.get_kv("alice:test_completed", "0"), "0")
            disp.db.close()

    def test_r2_legacy_two_active_batches_migration_and_abandon_batch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "dup_active.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL DEFAULT 'alice',
                    rel_path TEXT NOT NULL, item_type TEXT NOT NULL, has_motion INTEGER NOT NULL DEFAULT 0,
                    size INTEGER NOT NULL, mtime REAL NOT NULL, paired_video_rel TEXT,
                    paired_video_size INTEGER DEFAULT 0, paired_video_mtime REAL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending', batch_id TEXT, output_name TEXT,
                    output_size INTEGER DEFAULT 0, error_msg TEXT, retry_count INTEGER DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(account, rel_path)
                );
                CREATE TABLE batches (
                    batch_id TEXT PRIMARY KEY, account TEXT NOT NULL DEFAULT 'alice',
                    status TEXT NOT NULL, item_count INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0, freeup_attempts INTEGER NOT NULL DEFAULT 0,
                    pushed_at REAL, last_freeup_at REAL, completed_at REAL, note TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                INSERT INTO batches(batch_id, account, status, created_at, updated_at) VALUES
                    ('B1', 'alice', 'on_device', 100.0, 100.0),
                    ('B2', 'bob', 'stuck', 200.0, 200.0);
                INSERT INTO items(account, rel_path, item_type, size, mtime, status, batch_id, created_at, updated_at) VALUES
                    ('bob', 'x.jpg', 'photo', 100, 1.0, 'on_device', 'B2', 1.0, 1.0);
                """
            )
            conn.commit()
            conn.close()

            db = ProgressDB(db_path)
            active = db.get_active_batch()
            self.assertEqual(active["batch_id"], "B1")
            b2 = db.conn.execute("SELECT status FROM batches WHERE batch_id='B2'").fetchone()["status"]
            self.assertEqual(b2, "abandoned")
            it_st = db.conn.execute("SELECT status FROM items WHERE rel_path='x.jpg'").fetchone()["status"]
            self.assertEqual(it_st, "pending")

            # Also test explicit abandon_batch escape hatch
            res = db.abandon_batch("B1", reason="operator_abort")
            self.assertEqual(res["batches_abandoned"], 1)
            self.assertIsNone(db.get_active_batch())
            db.close()

    def test_r2_google_email_guard_and_64bit_flat_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", google_email="owner@example.com")
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)

            # 1) Wrong google_email rejected even if label says alice
            bad_inv = root / "bad_email.json"
            bad_inv.write_text(
                json.dumps({"account": "alice", "google_email": "other@example.com", "exported_at": _fresh_iso(), "items": []}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                import_cloud_inventory(cfg, db, acc, bad_inv, apply=False)

            # 2) Matching google_email propagated to cleanup plan
            good_inv = root / "good_email.json"
            good_inv.write_text(
                json.dumps({"account": "alice", "google_email": "owner@example.com", "exported_at": _fresh_iso(), "items": []}),
                encoding="utf-8",
            )
            res = plan_cloud_cleanup("alice", good_inv, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["google_email"], "owner@example.com")

            # 3) 64-bit flat filename round-trips through extract_canonical_stem
            flat = make_safe_flat_name("MobileBackup/iPhone/2023/09/IMG_3010.HEIC")
            self.assertEqual(extract_canonical_stem(flat), "img_3010")
            db.close()

    def test_r3_p0_1_failed_freeup_never_disarms_vanish_guard_both_users(self) -> None:
        import time as _t
        for transport, uid in (("adb", 10), ("adb", 0)):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                acc = _make_account(root, "acc", uid=uid, transport=transport)
                acc.staging_dir.mkdir(parents=True, exist_ok=True)
                cfg = _make_test_config(root, (acc,))
                disp = Dispatcher(cfg)
                disp.db.upsert_discovered("acc", "2023/IMG_10.HEIC", "photo", 1000, 1700000000.0)
                disp.db.create_batch("acc-B10", "acc")
                row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
                disp.db.mark_item_staged(row_id, "acc-B10", "IMG_10.heic", 1000)
                disp.db.mark_batch_items_on_device_by_output("acc-B10", ["IMG_10.heic"])
                # Simulate previous FAILED freeup attempt (pin_missing wrote last_freeup_at, NOT freeup_executed_at!)
                disp.db.update_batch(
                    "acc-B10",
                    status="on_device",
                    pushed_at=_t.time() - 3600,
                    last_freeup_at=_t.time() - 600,
                    freeup_executed_at=None,
                )
                info = DeviceInfo(serial="S1", state="device", current_user_id=uid, battery_temp_c=30.0, wifi_connected=True)
                batch = disp.db.get_active_batch()
                with patch.object(disp.adb, "list_device_sync_files", return_value=set()):
                    disp._monitor_on_device_batch("S1", info, acc, batch)
                st_item = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (row_id,)).fetchone()["status"]
                st_batch = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='acc-B10'").fetchone()["status"]
                self.assertEqual(st_item, "on_device", f"{transport} must NOT mark backed_up after failed freeup")
                self.assertEqual(st_batch, "stuck", f"{transport} must mark stuck")
                disp.db.close()

    def test_r3_p0_2_push_stuck_batch_never_finalizes_or_orphans_staged_items(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "2023/IMG_11.JPG", "photo", 1000, 1700000000.0)
            disp.db.create_batch("alice-B11", "alice")
            row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "alice-B11", "IMG_11.jpg", 1000)
            disp.db.update_batch("alice-B11", status="stuck", note="adb_push_failed(5)")

            info = DeviceInfo(serial="S1", state="device", current_user_id=0, battery_temp_c=30.0, free_mb=8000, wifi_connected=True)
            with patch.object(disp.adb, "find_target_device", return_value=("S1", "ready", "Pixel")), \
                 patch.object(disp.adb, "get_device_info", return_value=info):
                disp._step()
                # Even direct call to monitor or finalize MUST refuse to complete!
                disp._monitor_on_device_batch("S1", info, acc, disp.db.get_active_batch())
                disp._finalize_batch(acc, "alice-B11", "cleared")

            st_batch = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='alice-B11'").fetchone()["status"]
            st_item = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (row_id,)).fetchone()["status"]
            self.assertEqual(st_batch, "stuck")
            self.assertEqual(st_item, "staged")
            disp.db.close()

    def test_r3_p0_3_mediastore_query_error_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            # Permission Denial or error text MUST return None (never empty set -> false backed_up!)
            with patch.object(adb, "_shell", return_value=(0, "SecurityException: Permission Denial", "")):
                self.assertIsNone(adb.list_device_sync_files("S1", acc.device_sync_dir, android_user_id=10))
            with patch.object(adb, "_shell", return_value=(1, "", "Could not find provider: media")):
                self.assertIsNone(adb.list_device_sync_files("S1", acc.device_sync_dir, android_user_id=10))
            # Explicit "No result found." with rc=0 returns empty set
            with patch.object(adb, "_shell", return_value=(0, "No result found.", "")):
                self.assertEqual(adb.list_device_sync_files("S1", acc.device_sync_dir, android_user_id=10), set())

    def test_r3_p0_4_unmounted_empty_source_dir_never_marks_items_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            acc.source_root.mkdir(parents=True, exist_ok=True)  # Empty mountpoint!
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "2023/IMG_13.JPG", "photo", 1000, 1700000000.0)
            disp.db.commit()

            bid = disp.prepare_batch(acc, 10**9, 10)
            self.assertIsNone(bid)
            st_item = disp.db.conn.execute("SELECT status FROM items WHERE rel_path='2023/IMG_13.JPG'").fetchone()["status"]
            self.assertEqual(st_item, "pending")
            disp.db.close()

    def test_r3_p0_5_android_datetime_stems_stay_unique_and_never_auto_trash_bursts(self) -> None:
        a = extract_canonical_stem("IMG_20261224_075416.jpg")
        b = extract_canonical_stem("IMG_20261224_075417.jpg")
        self.assertEqual(a, "img_20261224_075416")
        self.assertEqual(b, "img_20261224_075417")
        self.assertNotEqual(a, b)
        self.assertEqual(extract_canonical_stem("IMG_20261224_075416(1).JPG"), a)
        self.assertEqual(extract_canonical_stem("Mi_2026_IMG_20261224_075416_1234abcd5678ef90.jpg"), a)
        self.assertNotEqual(
            extract_canonical_stem("IMG_20261224_075416_1.jpg"),
            extract_canonical_stem("IMG_20261224_075416_2.jpg"),
        )
        self.assertNotEqual(
            extract_canonical_stem("DSC_20261224_075416.jpg"),
            extract_canonical_stem("DSC_20261224_075417.jpg"),
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Bare list inventory MUST be rejected (R3-P1-2)
            bare_list = root / "bare.json"
            bare_list.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                plan_cloud_cleanup("alice", bare_list, root / "out", expected_email="owner@example.com")

            # Two adjacent-second Android burst frames with mixed quota MUST NEVER auto-trash!
            burst_inv = root / "burst.json"
            burst_inv.write_text(
                json.dumps(
                    {
                        "account": "alice",
                        "google_email": "owner@example.com",
                        "exported_at": _fresh_iso(),
                        "items": [
                            {"mediaKey": "f1", "dedupKey": "dk1", "fileName": "IMG_20261224_075416.jpg", "timestamp": 1766534056000, "resWidth": 4000, "resHeight": 3000, "size": 4100000, "isLivePhoto": False, "takesUpSpace": False, "isOwned": True},
                            {"mediaKey": "f2", "dedupKey": "dk2", "fileName": "IMG_20261224_075417.jpg", "timestamp": 1766534057000, "resWidth": 4000, "resHeight": 3000, "size": 4200000, "isLivePhoto": False, "takesUpSpace": True, "isOwned": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res = plan_cloud_cleanup("alice", burst_inv, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["trash_media_keys"], [])
            self.assertEqual(plan["summary"]["total_to_trash"], 0)

    def test_r4_p0_1_dump_ui_xml_clears_stale_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_test_config(root, (_make_account(root),))
            adb = AdbController(cfg)
            shell_cmds: list[str] = []

            def fake_shell(serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                shell_cmds.append(cmd)
                if cmd.startswith("rm -f"):
                    return 0, "", ""
                # Both uiautomator dumps fail with idle-state error
                return 1, "", "ERROR: could not get idle state."

            with patch.object(adb, "_shell", side_effect=fake_shell), \
                 patch.object(adb, "_run") as mock_run:
                res = adb._dump_ui_xml("S1")
            self.assertIsNone(res)
            self.assertTrue(shell_cmds[0].startswith("rm -f /data/local/tmp/pixel_sync_ui_"))
            mock_run.assert_not_called()

    def test_r4_p0_2_expired_freeup_window_blocks_vanish_after_partial_freeup(self) -> None:
        import time as _t
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2023/IMG_20.HEIC", "photo", 1000, 1700000000.0)
            disp.db.create_batch("bob-B20", "bob")
            row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "bob-B20", "IMG_20.heic", 1000)
            disp.db.mark_batch_items_on_device_by_output("bob-B20", ["IMG_20.heic"])
            # Earlier freeup succeeded 10 minutes ago (beyond 300s bounded window!)
            disp.db.update_batch(
                "bob-B20",
                status="on_device",
                pushed_at=_t.time() - 3600,
                last_freeup_at=_t.time() - 600,
                freeup_executed_at=_t.time() - 600,
            )
            info = DeviceInfo(serial="S1", state="device", current_user_id=10, battery_temp_c=30.0, wifi_connected=True)
            with patch.object(disp.adb, "list_device_sync_files", return_value=set()):
                disp._monitor_on_device_batch("S1", info, acc, disp.db.get_active_batch())
            st_item = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (row_id,)).fetchone()["status"]
            st_batch = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='bob-B20'").fetchone()["status"]
            self.assertEqual(st_item, "on_device")
            self.assertEqual(st_batch, "stuck")
            disp.db.close()

    def test_r4_p0_3_and_4_early_exit_rotates_and_paused_staged_releases_slot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc1 = _make_account(root, "alice", uid=0, transport="adb")
            acc2 = _make_account(root, "bob", uid=10, transport="adb")
            acc1.staging_dir.mkdir(parents=True, exist_ok=True)
            acc2.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc1, acc2))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "a.jpg", "photo", 100, 1700000000.0)
            disp.db.upsert_discovered("bob", "b.jpg", "photo", 100, 1700000000.0)
            disp.db.commit()

            # 1) Paused account with staged-only active batch releases slot so sibling runs!
            disp.db.create_batch("alice-B1", "alice")
            row_id = disp.db.conn.execute("SELECT id FROM items WHERE account='alice'").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "alice-B1", "a.jpg", 100)
            disp.db.update_batch("alice-B1", status="staged")
            disp.db.set_paused(True, account="alice")
            info = DeviceInfo(serial="S1", state="device", current_user_id=0, free_mb=8000, battery_temp_c=30.0, wifi_connected=True)
            with patch.object(disp.adb, "find_target_device", return_value=("S1", "ready", "Pixel")), \
                 patch.object(disp.adb, "get_device_info", return_value=info):
                disp._step()
            self.assertIsNone(disp.db.get_active_batch())
            self.assertEqual(disp.db.get_kv("last_served_account"), "alice")
            self.assertEqual(disp._pick_next_account().name, "bob")

            # 2) Early exit on empty/unmounted source advances last_served_account!
            disp.db.set_paused(False, account="alice")
            acc2.source_root.mkdir(parents=True, exist_ok=True)  # Empty -> prepare_batch returns None
            with patch.object(disp.adb, "find_target_device", return_value=("S1", "ready", "Pixel")), \
                 patch.object(disp.adb, "get_device_info", return_value=info), \
                 patch.object(disp.adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(disp.adb, "list_device_sync_files", return_value=set()):
                disp._step()
            self.assertEqual(disp.db.get_kv("last_served_account"), "bob")
            disp.db.close()

    def test_r4_p0_5_6_7_scanner_missing_recovery_orphan_mov_and_mvimg_preservation(self) -> None:
        import os as _os
        from app.scanner import scan_account
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            d1 = acc.source_root / "2026"
            d1.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)

            # 1) Missing file returns unchanged -> MUST recover to pending!
            f_miss = d1 / "IMG_MISS.JPG"
            f_miss.write_bytes(b"jpgdata12345")
            old_ts = 1700000000.0
            _os.utime(f_miss, (old_ts, old_ts))
            db.upsert_discovered("alice", "2026/IMG_MISS.JPG", "photo", f_miss.stat().st_size, old_ts)
            db.conn.execute("UPDATE items SET status='missing' WHERE rel_path='2026/IMG_MISS.JPG'")

            # 2) Pending live_photo whose still HEIC vanished -> orphan MOV MUST be discovered as standalone video!
            f_mov = d1 / "IMG_ORPHAN.MOV"
            f_mov.write_bytes(b"movdata12345")
            _os.utime(f_mov, (old_ts, old_ts))
            db.upsert_discovered(
                "alice", "2026/IMG_ORPHAN.HEIC", "live_photo", 999, old_ts,
                paired_video_rel="2026/IMG_ORPHAN.MOV", paired_video_size=12, paired_video_mtime=old_ts, has_motion=True,
            )

            # 3) Backed-up Xiaomi MVIMG in separate folder without .mov -> adding 1 new photo MUST keep has_motion=1 & backed_up!
            d_mi = acc.source_root / "Mi"
            d_mi.mkdir(parents=True, exist_ok=True)
            f_mv = d_mi / "MVIMG_20261201_075416.jpg"
            f_mv.write_bytes(b"mvimgpayload")
            _os.utime(f_mv, (old_ts, old_ts))
            db.upsert_discovered("alice", "Mi/MVIMG_20261201_075416.jpg", "photo", f_mv.stat().st_size, old_ts, has_motion=True)
            db.conn.execute("UPDATE items SET status='backed_up' WHERE rel_path='Mi/MVIMG_20261201_075416.jpg'")
            f_new = d_mi / "IMG_20261224_100000.jpg"
            f_new.write_bytes(b"newphoto")
            _os.utime(f_new, (old_ts, old_ts))
            db.commit()

            class FakeET:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def get_tags(self, paths, tags=None, params=None):
                    return [{"SourceFile": p} for p in paths]

            with patch("exiftool.ExifToolHelper", return_value=FakeET()):
                scan_account(cfg, acc, db, force_rescan=False)

            r_miss = db.conn.execute("SELECT status FROM items WHERE rel_path='2026/IMG_MISS.JPG'").fetchone()
            r_mov = db.conn.execute("SELECT item_type, status FROM items WHERE rel_path='2026/IMG_ORPHAN.MOV'").fetchone()
            r_mv = db.conn.execute("SELECT has_motion, status FROM items WHERE rel_path='Mi/MVIMG_20261201_075416.jpg'").fetchone()
            self.assertEqual(r_miss["status"], "pending")
            self.assertIsNotNone(r_mov)
            self.assertEqual(r_mov["item_type"], "video")
            self.assertEqual(r_mov["status"], "pending")
            self.assertEqual(r_mv["has_motion"], 1)
            self.assertEqual(r_mv["status"], "backed_up")
            db.close()

    def test_r4_p0_8_and_9_classic_bursts_solo_keeper_dedup_unknown_quota_and_favorites(self) -> None:
        # 1) Classic burst suffixes stay distinct while flat hash is still stripped
        self.assertNotEqual(extract_canonical_stem("IMG_3010_BURST001.HEIC"), extract_canonical_stem("IMG_3010_BURST002.HEIC"))
        self.assertNotEqual(extract_canonical_stem("IMG_3010_1.HEIC"), extract_canonical_stem("IMG_3010_2.HEIC"))
        self.assertEqual(extract_canonical_stem("iPhone_2023_09_IMG_3010_eb926f1234.heic"), "img_3010")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cloud = {
                "account": "alice",
                "google_email": "owner@example.com",
                "exported_at": _fresh_iso(),
                "items": [
                    # Solo item sharing dedupKey dk_solo with another stem's candidate -> MUST block auto-trash!
                    {"mediaKey": "solo_keep", "dedupKey": "dk_solo", "fileName": "IMG_1000.JPG", "timestamp": 1700000000000, "creationTimestamp": 1700000000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": False, "isOwned": True},
                    {"mediaKey": "dup_keep", "dedupKey": "dk_y", "fileName": "IMG_2000.JPG", "timestamp": 1700001000000, "creationTimestamp": 1700001000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": False, "isOwned": True},
                    {"mediaKey": "dup_collides_solo", "dedupKey": "dk_solo", "fileName": "IMG_2000.JPG", "timestamp": 1700001000000, "creationTimestamp": 1700001000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": True, "isOwned": True},
                    # Live with takesUpSpace=None + free static -> MUST NOT auto-trash!
                    {"mediaKey": "live_unk", "dedupKey": "dk_lu", "fileName": "IMG_3000.HEIC", "timestamp": 1700002000000, "creationTimestamp": 1700009000000, "resWidth": 4032, "resHeight": 3024, "size": 5000000, "isLivePhoto": True, "takesUpSpace": None, "isOwned": True},
                    {"mediaKey": "st_free", "dedupKey": "dk_sf", "fileName": "IMG_3000.HEIC", "timestamp": 1700002000000, "creationTimestamp": 1700002000000, "resWidth": 4032, "resHeight": 3024, "size": 2000000, "isLivePhoto": False, "takesUpSpace": False, "isOwned": True},
                    # Live + favorited static -> favorited static MUST go to manual_review_only!
                    {"mediaKey": "live_fav", "dedupKey": "dk_lf", "fileName": "IMG_4000.HEIC", "timestamp": 1700003000000, "creationTimestamp": 1700009000000, "resWidth": 4032, "resHeight": 3024, "size": 5000000, "isLivePhoto": True, "takesUpSpace": False, "isOwned": True},
                    {"mediaKey": "st_fav", "dedupKey": "dk_stf", "fileName": "IMG_4000.HEIC", "timestamp": 1700003000000, "creationTimestamp": 1700003000000, "resWidth": 4032, "resHeight": 3024, "size": 2000000, "isLivePhoto": False, "takesUpSpace": True, "isFavorite": True, "isOwned": True},
                    # Live + NEWER edited static export -> MUST go to manual_review_only!
                    {"mediaKey": "live_old", "dedupKey": "dk_lo", "fileName": "IMG_5000.HEIC", "timestamp": 1700004000000, "creationTimestamp": 1700004000000, "resWidth": 4032, "resHeight": 3024, "size": 5000000, "isLivePhoto": True, "takesUpSpace": False, "isOwned": True},
                    {"mediaKey": "st_newer_edit", "dedupKey": "dk_sne", "fileName": "IMG_5000.HEIC", "timestamp": 1700004000000, "creationTimestamp": 1700099000000, "resWidth": 4032, "resHeight": 3024, "size": 2100000, "isLivePhoto": False, "takesUpSpace": True, "isOwned": True},
                ],
            }
            inv = root / "r4_cloud.json"
            inv.write_text(json.dumps(cloud), encoding="utf-8")
            res = plan_cloud_cleanup("alice", inv, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["trash_media_keys"], [])
            self.assertEqual(plan["summary"]["manual_review_only"], 4)

    def test_r5_p0_1_unlock_screen_refuses_pin_when_dump_and_focus_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_test_config(root, (_make_account(root),))
            adb = AdbController(cfg)
            typed: list[str] = []

            def fake_shell(serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                if "input text" in cmd:
                    typed.append(cmd)
                if "dumpsys window windows" in cmd:
                    return 0, "mCurrentFocus=Window{123 com.google.android.apps.photos/HomeActivity}", ""
                if "dumpsys window policy" in cmd:
                    return 0, "mIsShowing=true", ""
                return 0, "", ""

            with patch.object(adb, "_shell", side_effect=fake_shell), \
                 patch.object(adb, "_dump_ui_xml", return_value=None), \
                 patch("time.sleep"):
                ok, reason = adb.unlock_screen("S1", pin="123456")
            self.assertFalse(ok)
            self.assertEqual(reason, "keyguard_state_unverified")
            self.assertEqual(typed, [], "PIN MUST NEVER be typed when keyguard focus is unverified!")

    def test_r5_p0_2_paused_staging_only_batch_never_deletes_staging_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="staging_only")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            f_stage = acc.staging_dir / "IMG_88.heic"
            f_stage.write_bytes(b"payload")
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2023/IMG_88.HEIC", "photo", 7, 1700000000.0)
            disp.db.create_batch("bob-B88", "bob")
            row_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.mark_item_staged(row_id, "bob-B88", "IMG_88.heic", 7)
            disp.db.update_batch("bob-B88", status="pushing")
            disp.db.set_paused(True, account="bob")

            info = DeviceInfo(serial="S1", state="device", current_user_id=10, free_mb=8000, battery_temp_c=30.0, wifi_connected=True)
            with patch.object(disp.adb, "find_target_device", return_value=("S1", "ready", "Pixel")), \
                 patch.object(disp.adb, "get_device_info", return_value=info):
                disp._step()
            self.assertTrue(f_stage.exists(), "Paused staging_only account MUST NOT delete staging files!")
            disp.db.close()

    def test_r5_p0_3_scanner_partial_subdir_and_exif_error_fail_closed(self) -> None:
        import os as _os
        from app.scanner import scan_account
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = AccountProfile(
                name="alice",
                enabled=True,
                source_root=root / "src",
                source_subdirs=("ok_sub", "missing_sub"),
                staging_dir=root / "staging" / "alice",
                android_user_id=0,
                profile_kind="primary",
                profile_label="Owner",
                pin_env="",
                transport="adb",
                device_sync_dir="/sdcard/DCIM/PixelSync_alice",
                google_email="owner@example.com",
            )
            ok_dir = acc.source_root / "ok_sub"
            ok_dir.mkdir(parents=True, exist_ok=True)
            f_heic = ok_dir / "IMG_55.HEIC"
            f_mov = ok_dir / "IMG_55.MOV"
            f_heic.write_bytes(b"heicdata")
            f_mov.write_bytes(b"movdata")
            old_ts = 1700000000.0
            _os.utime(f_heic, (old_ts, old_ts))
            _os.utime(f_mov, (old_ts, old_ts))

            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)

            class FailingET:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def get_tags(self, paths, tags=None, params=None):
                    # HEIC fails exiftool, MOV succeeds -> MOV MUST also be deferred (not split!)
                    out = []
                    for p in paths:
                        if p.endswith(".HEIC"):
                            out.append({"SourceFile": p, "ExifTool:Error": "corrupt"})
                        else:
                            out.append({"SourceFile": p, "QuickTime:Duration": 2.0})
                    return out

            with patch("exiftool.ExifToolHelper", return_value=FailingET()):
                res = scan_account(cfg, acc, db, force_rescan=False)
            self.assertFalse(res["ok"])
            self.assertEqual(db.get_kv("alice:last_scan_at", ""), "")
            # MOV MUST NOT be inserted as standalone video when same-stem HEIC failed ExifTool!
            self.assertEqual(db.count_pending("alice"), 0)
            db.close()

    def test_r5_p0_4_and_5_email_exported_at_empty_mk_dedup_and_original_quality_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Empty google_email config MUST fail closed
            acc_no_email = _make_account(root, "alice", google_email="")
            cfg = _make_test_config(root, (acc_no_email,))
            db = ProgressDB(cfg.db_path)
            inv_ok = root / "inv.json"
            inv_ok.write_text(
                json.dumps({"account": "alice", "google_email": "owner@example.com", "exported_at": _fresh_iso(), "items": []}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                import_cloud_inventory(cfg, db, acc_no_email, inv_ok, apply=False)

            # 2) Missing exported_at MUST fail closed
            inv_no_ts = root / "inv_no_ts.json"
            inv_no_ts.write_text(json.dumps({"account": "alice", "google_email": "owner@example.com", "items": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                plan_cloud_cleanup("alice", inv_no_ts, root / "out", expected_email="owner@example.com")

            # 3) Empty-mediaKey owned item protects dedupKey + Original-quality paid item NEVER replaced by non-Original free copy!
            inv_guards = root / "inv_guards.json"
            inv_guards.write_text(
                json.dumps(
                    {
                        "account": "alice",
                        "google_email": "owner@example.com",
                        "exported_at": _fresh_iso(),
                        "items": [
                            {"mediaKey": "", "dedupKey": "dk_nomk", "fileName": "IMG_1.JPG", "isOwned": True},
                            {"mediaKey": "k1", "dedupKey": "dk_k1", "fileName": "IMG_9000.JPG", "timestamp": 1700001000000, "creationTimestamp": 1700001000000, "resWidth": 4000, "resHeight": 3000, "size": 2000000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": False, "isOwned": True},
                            {"mediaKey": "c1", "dedupKey": "dk_c1", "fileName": "IMG_9000.JPG", "timestamp": 1700001000000, "creationTimestamp": 1700001000000, "resWidth": 4000, "resHeight": 3000, "size": 4500000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                            {"mediaKey": "k2", "dedupKey": "dk_k2", "fileName": "IMG_9100.JPG", "timestamp": 1700002000000, "creationTimestamp": 1700002000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                            {"mediaKey": "c2", "dedupKey": "dk_nomk", "fileName": "IMG_9100.JPG", "timestamp": 1700002000000, "creationTimestamp": 1700002000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res = plan_cloud_cleanup("alice", inv_guards, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["trash_media_keys"], [])
            db.close()

    def test_r6_pin_handler_scrub_ui_password_scrub_and_stale_reverify_and_quality_guards(self) -> None:
        import io
        import os as _os
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Child logger record MUST be scrubbed by handler-attached _PinScrubFilter!
            _os.environ["TEST_PIN_R6"] = "918273"
            try:
                acc = AccountProfile(
                    name="alice", enabled=True, source_root=root / "src", source_subdirs=(),
                    staging_dir=root / "staging" / "alice", android_user_id=0, profile_kind="primary",
                    profile_label="Owner", pin_env="TEST_PIN_R6", transport="adb",
                    device_sync_dir="/sdcard/DCIM/PixelSync_alice",
                    google_email="owner@example.com",
                )
                cfg = _make_test_config(root, (acc,))
                buf = io.StringIO()
                handler = logging.StreamHandler(buf)
                logging.getLogger().addHandler(handler)
                try:
                    disp = Dispatcher(cfg)
                    logging.getLogger("adb").warning("simulated leak pin=918273")
                    logged = buf.getvalue()
                    self.assertNotIn("918273", logged)
                    self.assertIn("[REDACTED_PIN]", logged)
                    disp.db.close()
                finally:
                    logging.getLogger().removeHandler(handler)
            finally:
                _os.environ.pop("TEST_PIN_R6", None)

            # 2) _dump_ui_xml scrubs password="true" node text before saving & cleans device file!
            cfg2 = _make_test_config(root, (_make_account(root),))
            adb = AdbController(cfg2)
            xml_raw = '<hierarchy><node package="com.android.systemui" password="true" resource-id="com.android.systemui:id/pinEntry" text="918273" content-desc="918273"/></hierarchy>'
            dump_out = root / "ui.xml"
            rm_calls: list[str] = []

            def fake_shell(serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                if cmd.startswith("rm -f"):
                    rm_calls.append(cmd)
                    return 0, "", ""
                return 0, "UI hierchary dumped to: /data/local/tmp/pixel_sync_ui.xml", ""

            with patch.object(adb, "_shell", side_effect=fake_shell), \
                 patch.object(adb, "_run", return_value=subprocess.CompletedProcess(["adb"], 0, xml_raw, "")):
                node = adb._dump_ui_xml("S1", save_to=dump_out)
            self.assertIsNotNone(node)
            self.assertNotIn("918273", dump_out.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(rm_calls), 2, "Device temp XML must be removed both before and after capture")

            # 3) Stale inventory rejected on import + skipped_cloud self-heals when cloud copy gone + compressed Live rejected!
            db = ProgressDB(cfg2.db_path)
            db.upsert_discovered("alice", "2023/IMG_77.HEIC", "live_photo", 2000000, 1700000000.0, "2023/IMG_77.MOV", 3000000, 1700000000.0, has_motion=True)
            db.conn.execute("UPDATE items SET status='skipped_cloud' WHERE rel_path='2023/IMG_77.HEIC'")
            db.commit()

            stale_inv = root / "stale.json"
            stale_inv.write_text(json.dumps({"account": "alice", "google_email": "owner@example.com", "exported_at": "2020-01-01T00:00:00Z", "items": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_cloud_inventory(cfg2, db, cfg2.accounts[0], stale_inv, apply=True)

            # Fresh inventory has ONLY compressed Live (isOriginalQuality=False) -> skipped_cloud MUST self-heal to pending!
            comp_inv = root / "comp.json"
            comp_inv.write_text(
                json.dumps(
                    {
                        "account": "alice",
                        "google_email": "owner@example.com",
                        "exported_at": _fresh_iso(),
                        "items": [
                            {"mediaKey": "ml1", "dedupKey": "dl1", "fileName": "IMG_77.HEIC", "timestamp": 1700000000000, "creationTimestamp": 1700099000000, "resWidth": 4032, "resHeight": 3024, "size": 1200000, "isLivePhoto": True, "takesUpSpace": False, "isOriginalQuality": False, "isOwned": True},
                            {"mediaKey": "ms1", "dedupKey": "ds1", "fileName": "IMG_77.HEIC", "timestamp": 1700000000000, "creationTimestamp": 1700000000000, "resWidth": 4032, "resHeight": 3024, "size": 2000000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            imp = import_cloud_inventory(cfg2, db, cfg2.accounts[0], comp_inv, apply=True)
            self.assertEqual(imp["requeued_from_skipped"], 1)
            self.assertEqual(db.conn.execute("SELECT status FROM items WHERE rel_path='2023/IMG_77.HEIC'").fetchone()["status"], "pending")

            # Compressed Live + Original static MUST NOT enter replace_static_with_live!
            plan_res = plan_cloud_cleanup("alice", comp_inv, root / "out", expected_email="owner@example.com")
            plan_obj = json.loads(Path(plan_res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan_obj["trash_media_keys"], [])
            db.close()

    def test_r7_p0_1_post_freeup_delete_settlement_absorbs_delayed_clear(self) -> None:
        import time as _t
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            f1 = acc.staging_dir / "IMG_1.heic"
            f2 = acc.staging_dir / "IMG_2.heic"
            f1.write_bytes(b"a")
            f2.write_bytes(b"b")
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2023/IMG_1.HEIC", "photo", 1, 1700000000.0)
            disp.db.upsert_discovered("bob", "2023/IMG_2.HEIC", "photo", 1, 1700000000.0)
            disp.db.create_batch("bob-B71", "bob")
            ids = [r["id"] for r in disp.db.conn.execute("SELECT id FROM items ORDER BY id").fetchall()]
            disp.db.mark_item_staged(ids[0], "bob-B71", "IMG_1.heic", 1)
            disp.db.mark_item_staged(ids[1], "bob-B71", "IMG_2.heic", 1)
            disp.db.mark_batch_items_on_device_by_output("bob-B71", ["IMG_1.heic", "IMG_2.heic"])
            disp.db.update_batch("bob-B71", status="on_device", item_count=2, pushed_at=_t.time() - 3600, last_freeup_at=_t.time() - 3600)

            poll_count = {"n": 0}
            fake_clock = {"t": 1000.0}

            def fake_sleep(sec: float) -> None:
                fake_clock["t"] += sec

            def fake_remaining(_serial: str, _acc: AccountProfile):
                poll_count["n"] += 1
                if poll_count["n"] == 1:
                    return {"IMG_1.heic", "IMG_2.heic"}
                if poll_count["n"] <= 2:
                    return {"IMG_1.heic", "IMG_2.heic"}
                if poll_count["n"] <= 4:
                    return {"IMG_2.heic"}
                return set()

            info = DeviceInfo(serial="S1", state="device", current_user_id=10, battery_temp_c=30.0, wifi_connected=True)
            with patch.object(disp.adb, "trigger_native_free_up_space", return_value={"outcome": "freed_ok", "detail": "ok"}), \
                 patch.object(disp.adb, "get_photos_tx_bytes", return_value=None), \
                 patch.object(disp, "_get_remaining_output_names", side_effect=fake_remaining), \
                 patch("time.sleep", side_effect=fake_sleep), \
                 patch("time.monotonic", side_effect=lambda: fake_clock["t"]):
                disp._monitor_on_device_batch("S1", info, acc, disp.db.get_active_batch())

            b = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='bob-B71'").fetchone()
            self.assertEqual(b["status"], "completed")
            statuses = [r["status"] for r in disp.db.conn.execute("SELECT status FROM items ORDER BY id").fetchall()]
            self.assertEqual(statuses, ["backed_up", "backed_up"])
            disp.db.close()

    def test_r7_p0_2_abandon_batch_vs_mark_item_staged_and_update_batch_cas(self) -> None:
        from app.db import BatchNotActiveError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = ProgressDB(root / "progress.db")
            db.upsert_discovered("alice", "2023/IMG_1.HEIC", "photo", 100, 1700000000.0)
            db.upsert_discovered("alice", "2023/IMG_2.HEIC", "photo", 100, 1700000000.0)
            db.commit()
            ids = [r["id"] for r in db.conn.execute("SELECT id FROM items ORDER BY id").fetchall()]
            db.create_batch("alice-B72", "alice")
            db.mark_item_staged(ids[0], "alice-B72", "IMG_1.heic", 100)

            # Concurrent operator abandons batch while item 2 is mid-stage!
            res = db.abandon_batch("alice-B72", reason="operator_cancel")
            self.assertEqual(res["batches_abandoned"], 1)
            self.assertEqual(res["items_released"], 1)

            # 1) Late mark_item_staged MUST fail with BatchNotActiveError and keep item 2 pending!
            with self.assertRaises(BatchNotActiveError):
                db.mark_item_staged(ids[1], "alice-B72", "IMG_2.heic", 100)
            st2 = db.conn.execute("SELECT status, batch_id FROM items WHERE id=?", (ids[1],)).fetchone()
            self.assertEqual(st2["status"], "pending")
            self.assertIsNone(st2["batch_id"])

            # 2) Late update_batch MUST NOT revive abandoned batch!
            with self.assertRaises(BatchNotActiveError):
                db.update_batch("alice-B72", status="staged", item_count=1)
            self.assertEqual(db.conn.execute("SELECT status FROM batches WHERE batch_id='alice-B72'").fetchone()["status"], "abandoned")

            # 3) Invalid status value MUST be rejected!
            db.create_batch("alice-B73", "alice")
            with self.assertRaises(ValueError):
                db.update_batch("alice-B73", status="bogus_state")
            db.close()

    def test_r7_p1_traceback_pin_scrub_paired_video_traversal_and_backed_up_mov_guard(self) -> None:
        import io
        import os as _os
        from app.muxer_wrap import stage_item
        from app.scanner import scan_account
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) PIN inside log.exception traceback MUST be scrubbed!
            _os.environ["TEST_PIN_R7"] = "654321"
            try:
                acc = AccountProfile(
                    name="alice", enabled=True, source_root=root / "src", source_subdirs=(),
                    staging_dir=root / "staging" / "alice", android_user_id=0, profile_kind="primary",
                    profile_label="Owner", pin_env="TEST_PIN_R7", transport="adb",
                    device_sync_dir="/sdcard/DCIM/PixelSync_alice",
                    google_email="owner@example.com",
                )
                cfg = _make_test_config(root, (acc,))
                buf = io.StringIO()
                handler = logging.StreamHandler(buf)
                logging.getLogger().addHandler(handler)
                try:
                    disp = Dispatcher(cfg)
                    try:
                        raise RuntimeError("boom with secret 654321 inside exc")
                    except RuntimeError:
                        logging.getLogger("dispatcher").exception("wrapper error")
                    logged = buf.getvalue()
                    self.assertNotIn("654321", logged)
                    self.assertIn("[REDACTED_PIN]", logged)
                    disp.db.close()
                finally:
                    logging.getLogger().removeHandler(handler)
            finally:
                _os.environ.pop("TEST_PIN_R7", None)

            # 2) paired_video_rel path traversal rejected in stage_item
            src_dir = root / "src2"
            src_dir.mkdir(parents=True, exist_ok=True)
            (src_dir / "IMG_1.HEIC").write_bytes(b"heic")
            with self.assertRaises(ValueError):
                stage_item(
                    et=None,  # type: ignore[arg-type]
                    source_root=src_dir,
                    work_dir=root / "work",
                    staging_dir=root / "st",
                    item_type="live_photo",
                    rel_path="IMG_1.HEIC",
                    paired_video_rel="../../etc/passwd",
                )

            # 3) Backed-up live_photo whose MOV is later deleted from NAS MUST NOT downgrade to static photo/pending!
            acc2 = _make_account(root, "alice", uid=0, transport="adb")
            d1 = acc2.source_root / "2026"
            d1.mkdir(parents=True, exist_ok=True)
            f_heic = d1 / "IMG_KEEP.HEIC"
            f_heic.write_bytes(b"heicdata123")
            old_ts = 1700000000.0
            _os.utime(f_heic, (old_ts, old_ts))
            cfg2 = _make_test_config(root, (acc2,))
            db = ProgressDB(cfg2.db_path)
            db.upsert_discovered("alice", "2026/IMG_KEEP.HEIC", "live_photo", f_heic.stat().st_size, old_ts, "2026/IMG_KEEP.MOV", 500, old_ts, has_motion=True)
            db.conn.execute("UPDATE items SET status='backed_up' WHERE rel_path='2026/IMG_KEEP.HEIC'")
            db.commit()

            class FakeET:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def get_tags(self, paths, tags=None, params=None):
                    return [{"SourceFile": p} for p in paths]

            with patch("exiftool.ExifToolHelper", return_value=FakeET()):
                scan_account(cfg2, acc2, db, force_rescan=False)
            row = db.conn.execute("SELECT item_type, status, has_motion FROM items WHERE rel_path='2026/IMG_KEEP.HEIC'").fetchone()
            self.assertEqual(row["item_type"], "live_photo")
            self.assertEqual(row["status"], "backed_up")
            self.assertEqual(row["has_motion"], 1)
            db.close()

    def test_r8_p0_1_edited_backed_up_live_photo_after_mov_removed_requeues(self) -> None:
        import os as _os
        from app.scanner import scan_account
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            d1 = acc.source_root / "2026"
            d1.mkdir(parents=True, exist_ok=True)
            f_heic = d1 / "IMG_EDIT.HEIC"
            f_heic.write_bytes(b"edited_larger_heic_payload")
            old_ts = 1700000000.0
            _os.utime(f_heic, (old_ts, old_ts))
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)
            # Previously backed up as live_photo with smaller original size and a paired MOV now deleted from NAS
            db.upsert_discovered("alice", "2026/IMG_EDIT.HEIC", "live_photo", 10, old_ts, "2026/IMG_EDIT.MOV", 500, old_ts, has_motion=True)
            db.conn.execute("UPDATE items SET status='backed_up' WHERE rel_path='2026/IMG_EDIT.HEIC'")
            db.commit()

            class FakeET:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def get_tags(self, paths, tags=None, params=None):
                    return [{"SourceFile": p} for p in paths]

            with patch("exiftool.ExifToolHelper", return_value=FakeET()):
                scan_account(cfg, acc, db, force_rescan=False)
            row = db.conn.execute("SELECT item_type, status, paired_video_rel, size FROM items WHERE rel_path='2026/IMG_EDIT.HEIC'").fetchone()
            self.assertEqual(row["status"], "pending", "Edited backed-up image after MOV deletion MUST requeue!")
            self.assertEqual(row["item_type"], "photo")
            self.assertIsNone(row["paired_video_rel"])
            self.assertEqual(row["size"], len(b"edited_larger_heic_payload"))
            db.close()

    def test_r8_p0_2_mediastore_secondary_user_push_and_sha256_verify(self) -> None:
        from app.adb_ctrl import sha256_file
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            local_file = root / "IMG_10.heic"
            local_file.write_bytes(b"motion-photo-payload-bytes")
            expected_sha = sha256_file(local_file)
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            shell_calls: list[str] = []

            def fake_shell(serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                shell_calls.append(cmd)
                if cmd.startswith("sha256sum /data/local/tmp/mediastore_io.jar"):
                    return 0, "0" * 64 + "  /data/local/tmp/mediastore_io.jar", ""
                if cmd.startswith("stat -c %s"):
                    return 0, str(local_file.stat().st_size), ""
                if cmd.startswith("content query --user 10") and "includePending=1" in cmd:
                    return 0, "Row: 0 _id=420", ""
                if "MediaStoreIO write 10" in cmd:
                    return 0, f"OK {local_file.stat().st_size}", ""
                if cmd.startswith("content query --user 10") and "images/media" in cmd and "is_pending=0" in cmd:
                    return 0, f"Row: 0 _id=420, _display_name=IMG_10.heic, _size={local_file.stat().st_size}, is_pending=0", ""
                if cmd.startswith("content query --user 10") and "video/media" in cmd:
                    return 0, "No result found.", ""
                if "MediaStoreIO sha256 10" in cmd:
                    return 0, expected_sha, ""
                return 0, "", ""

            with patch.object(adb, "_shell", side_effect=fake_shell), \
                 patch.object(adb, "_run", return_value=subprocess.CompletedProcess(["adb", "push"], 0, "", "")):
                adb.push_file("S1", acc.device_sync_dir, local_file, "IMG_10.heic", android_user_id=10)
                listed = adb.list_device_sync_files("S1", acc.device_sync_dir, android_user_id=10)
                mismatched = adb.verify_pushed_hashes("S1", acc.device_sync_dir, {"IMG_10.heic": expected_sha}, android_user_id=10)

            self.assertEqual(listed, {"IMG_10.heic"})
            self.assertEqual(mismatched, [])
            self.assertTrue(any("content insert --user 10" in c and "is_pending:i:1" in c for c in shell_calls))
            self.assertTrue(any("includePending=1" in c for c in shell_calls))
            self.assertTrue(any("MediaStoreIO write 10 content://media/external/images/media/420" in c for c in shell_calls))
            self.assertTrue(any("content update --user 10 --uri content://media/external/images/media/420" in c and "is_pending:i:0" in c for c in shell_calls))
            self.assertTrue(any("MediaStoreIO sha256 10 content://media/external/images/media/420" in c for c in shell_calls))
            self.assertTrue(any("rm -f /data/local/tmp/.pixel_sync_xfer_" in c for c in shell_calls))

    def test_r8_p0_3_two_phase_publish_prevents_staging_orphan_on_db_fail(self) -> None:
        from app.db import BatchNotActiveError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            d1 = acc.source_root / "2026"
            d1.mkdir(parents=True, exist_ok=True)
            f1 = d1 / "IMG_1.JPG"
            f1.write_bytes(b"jpegdata")
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2026/IMG_1.JPG", "photo", 8, 1700000000.0)
            disp.db.commit()

            class DummyET:
                def __enter__(self): return self
                def __exit__(self, *a): return False

            with patch("exiftool.ExifToolHelper", return_value=DummyET()), \
                 patch.object(disp.db, "mark_item_staged", side_effect=BatchNotActiveError("abandoned")):
                bid = disp.prepare_batch(acc, 1024 * 1024, 10)
            self.assertIsNone(bid)
            # Zero visible files AND zero leftover .tmp files in staging dir!
            visible = [p.name for p in acc.staging_dir.iterdir() if not p.name.startswith(".")]
            tmps = [p.name for p in acc.staging_dir.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(visible, [])
            self.assertEqual(tmps, [])
            disp.db.close()

    def test_r8_p0_4_pin_via_stdin_strips_env_and_freeup_checks_google_email(self) -> None:
        import os as _os
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _os.environ["TEST_PIN_R8"] = "847291"
            try:
                acc = AccountProfile(
                    name="alice", enabled=True, source_root=root / "src", source_subdirs=(),
                    staging_dir=root / "staging" / "alice", android_user_id=0, profile_kind="primary",
                    profile_label="Owner", pin_env="TEST_PIN_R8", transport="adb",
                    device_sync_dir="/sdcard/DCIM/PixelSync_alice",
                    google_email="right.owner@example.com",
                )
                cfg = _make_test_config(root, (acc,))
                adb = AdbController(cfg)

                # 1) _base_env MUST strip configured pin_env!
                self.assertNotIn("TEST_PIN_R8", adb._base_env())

                # 2) unlock_screen MUST pass PIN via stdin_text, NEVER in argv!
                seen_runs: list[tuple[list[str], str | None]] = []

                def fake_run(args, timeout=30, serial=None, redact_on_error=False, stdin_text=None):
                    seen_runs.append((list(args), stdin_text))
                    return subprocess.CompletedProcess(["adb", *args], 0, "", "")

                lock_states = iter([True, True, True, True, False, False])
                pin_xml = ET.fromstring('<hierarchy><node package="com.android.systemui" resource-id="com.android.systemui:id/pinEntry"/></hierarchy>')
                with patch.object(adb, "_run", side_effect=fake_run), \
                     patch.object(adb, "_is_keyguard_locked", side_effect=lambda _s: next(lock_states)), \
                     patch.object(adb, "_dump_ui_xml", return_value=pin_xml), \
                     patch("time.sleep"):
                    ok, reason = adb.unlock_screen("S1", pin="847291")
                self.assertTrue(ok)
                self.assertEqual(reason, "pin_unlocked")
                for argv, _ in seen_runs:
                    self.assertNotIn("847291", " ".join(argv), "PIN MUST NEVER appear in adb argv!")
                self.assertTrue(any(st and "847291" in st for _, st in seen_runs), "PIN must be sent via adb shell stdin!")

                # 3) trigger_native_free_up_space MUST reject wrong Google account email!
                avatar_xml = ET.fromstring('<hierarchy><node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/account_particle_disc" bounds="[900,100][1000,200]"/></hierarchy>')
                wrong_menu_xml = ET.fromstring('<hierarchy><node package="com.google.android.apps.photos" text="wrong.user@example.com"/><node text="Free up space" bounds="[100,400][500,500]"/></hierarchy>')
                with patch.object(adb, "ensure_profile_active", return_value=(True, "ok")), \
                     patch.object(adb, "_ensure_photos_ready", return_value=avatar_xml), \
                     patch.object(adb, "_dump_ui_xml", return_value=wrong_menu_xml), \
                     patch.object(adb, "_shell", return_value=(0, "", "")), \
                     patch("time.sleep"):
                    res = adb.trigger_native_free_up_space("S1", acc)
                self.assertEqual(res["outcome"], "account_mismatch")
            finally:
                _os.environ.pop("TEST_PIN_R8", None)

    def test_r8_p1_sql_hard_max_bytes_no_hol_blocking_and_non_owned_dedup_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = ProgressDB(root / "progress.db")
            # Insert 20 old oversized items (5GB each) + 1 newer small item (1MB)
            for i in range(20):
                db.upsert_discovered("alice", f"old/BIG_{i:02d}.MP4", "video", 5 * 1024**3, 1600000000.0 + i)
            db.upsert_discovered("alice", "new/SMALL.JPG", "photo", 1024 * 1024, 1700000000.0)
            db.commit()
            chosen = db.select_pending_items("alice", max_bytes=2 * 1024**3, max_files=5, hard_max_bytes=2 * 1024**3)
            self.assertEqual([r["rel_path"] for r in chosen], ["new/SMALL.JPG"])
            db.close()

            # Non-owned (partner-shared) item dedupKey protects owned duplicate from collateral trash!
            inv = root / "non_owned.json"
            inv.write_text(
                json.dumps(
                    {
                        "account": "alice",
                        "google_email": "owner@example.com",
                        "exported_at": _fresh_iso(),
                        "items": [
                            {"mediaKey": "partner1", "dedupKey": "dk_shared", "fileName": "IMG_9.JPG", "isOwned": False},
                            {"mediaKey": "own_keep", "dedupKey": "dk_keep", "fileName": "IMG_9.JPG", "timestamp": 1700000000000, "creationTimestamp": 1700000000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                            {"mediaKey": "own_paid", "dedupKey": "dk_shared", "fileName": "IMG_9.JPG", "timestamp": 1700000000000, "creationTimestamp": 1700000000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res = plan_cloud_cleanup("alice", inv, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["trash_media_keys"], [])

    def test_r9_p0_1_stale_mark_item_failed_cannot_clobber_new_batch_or_released_item(self) -> None:
        from app.db import BatchNotActiveError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = ProgressDB(root / "progress.db")
            db.upsert_discovered("alice", "2023/IMG_1.HEIC", "photo", 100, 1700000000.0)
            db.commit()
            item_id = db.conn.execute("SELECT id FROM items").fetchone()["id"]
            db.create_batch("alice-BA", "alice")
            db.mark_item_staged(item_id, "alice-BA", "IMG_1.heic", 100)
            db.abandon_batch("alice-BA", reason="manual")

            # 1) Stale worker from abandoned batch A MUST NOT mark released pending item failed!
            with self.assertRaises(BatchNotActiveError):
                db.mark_item_failed(item_id, "stale_err", batch_id="alice-BA")
            row1 = db.conn.execute("SELECT status, batch_id FROM items WHERE id=?", (item_id,)).fetchone()
            self.assertEqual(row1["status"], "pending")
            self.assertIsNone(row1["batch_id"])

            # 2) New batch B stages item -> stale worker from A (or no-batch_id call) MUST NOT clobber B!
            db.create_batch("alice-BB", "alice")
            db.mark_item_staged(item_id, "alice-BB", "IMG_1.heic", 100)
            with self.assertRaises(BatchNotActiveError):
                db.mark_item_failed(item_id, "stale_err", batch_id="alice-BA")
            self.assertEqual(db.mark_item_failed(item_id, "no_batch_err"), 0)
            row2 = db.conn.execute("SELECT status, batch_id FROM items WHERE id=?", (item_id,)).fetchone()
            self.assertEqual(row2["status"], "staged")
            self.assertEqual(row2["batch_id"], "alice-BB")
            db.close()

    def test_r9_p0_2_scanner_empty_placeholder_dir_fails_closed_when_library_exists(self) -> None:
        from app.scanner import scan_account
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            # Simulate broken mountpoint with leftover empty Camera/ dir & readme.txt (0 real media files!)
            (acc.source_root / "Camera").mkdir(parents=True, exist_ok=True)
            (acc.source_root / "readme.txt").write_text("placeholder", encoding="utf-8")
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)
            db.upsert_discovered("alice", "Camera/IMG_EXISTING.JPG", "photo", 1234, 1700000000.0)
            db.commit()

            class FakeET:
                def __enter__(self): return self
                def __exit__(self, *a): return False

            with patch("exiftool.ExifToolHelper", return_value=FakeET()):
                res = scan_account(cfg, acc, db, force_rescan=False)
            self.assertFalse(res["ok"], "0 media files despite existing DB library MUST fail closed!")
            self.assertEqual(db.get_kv("alice:last_scan_at", ""), "")
            db.close()

    def test_r9_p1_keyguard_deviceLocked_true_and_reclaim_upload_order_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_test_config(root, (_make_account(root),))
            adb = AdbController(cfg)

            # Android 10 dumpsys trust outputs deviceLocked=true (not 1) -> MUST report locked!
            def fake_shell(_serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                if "dumpsys trust" in cmd:
                    return 0, "deviceLocked=true", ""
                return 0, "", ""

            with patch.object(adb, "_shell", side_effect=fake_shell):
                self.assertTrue(adb._is_keyguard_locked("S1"))

            # Paid newer external edit uploaded AFTER zero-quota Pixel copy MUST go to manual_review_only!
            inv = root / "reclaim_edit.json"
            inv.write_text(
                json.dumps(
                    {
                        "account": "alice",
                        "google_email": "owner@example.com",
                        "exported_at": _fresh_iso(),
                        "items": [
                            {"mediaKey": "free_orig", "dedupKey": "dk_f1", "fileName": "IMG_80.JPG", "timestamp": 1700000000000, "creationTimestamp": 1700001000000, "resWidth": 4000, "resHeight": 3000, "size": 3000000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                            {"mediaKey": "paid_edit", "dedupKey": "dk_p1", "fileName": "IMG_80.JPG", "timestamp": 1700000000000, "creationTimestamp": 1700099000000, "resWidth": 4000, "resHeight": 3000, "size": 3100000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res = plan_cloud_cleanup("alice", inv, root / "out", expected_email="owner@example.com")
            plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["trash_media_keys"], [])
            self.assertEqual(plan["summary"]["manual_review_only"], 1)

    def test_r10_p0_1_recover_preparing_completes_two_phase_publish_before_tmp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("bob", "2023/IMG_50.HEIC", "photo", 12, 1700000000.0)
            disp.db.commit()
            item_id = disp.db.conn.execute("SELECT id FROM items").fetchone()["id"]
            disp.db.create_batch("bob-B101", "bob")
            disp.db.mark_item_staged(item_id, "bob-B101", "2023_IMG_50_abcd.heic", 12)
            # Simulate crash right between mark_item_staged commit and os.replace:
            # only hidden `.{out_name}.{pid}.{ns}.tmp` exists, plus an unreferenced stale tmp!
            pending_tmp = acc.staging_dir / ".2023_IMG_50_abcd.heic.99.12345.tmp"
            pending_tmp.write_bytes(b"validpayload")
            orphan_tmp = acc.staging_dir / ".orphan.99.99999.tmp"
            orphan_tmp.write_bytes(b"junk")

            disp._recover_interrupted_preparing_batch()
            final_file = acc.staging_dir / "2023_IMG_50_abcd.heic"
            self.assertTrue(final_file.is_file(), "Recovery MUST complete interrupted two-phase os.replace before cleaning tmps!")
            self.assertEqual(final_file.read_bytes(), b"validpayload")
            self.assertFalse(orphan_tmp.exists(), "Unreferenced orphan tmp must be cleaned up!")
            b = disp.db.conn.execute("SELECT status, item_count FROM batches WHERE batch_id='bob-B101'").fetchone()
            self.assertEqual(b["status"], "staged")
            self.assertEqual(b["item_count"], 1)
            disp.db.close()

    def test_r10_p0_2_quiet_dir_orphan_mov_and_in_flight_image_defer(self) -> None:
        import os as _os
        from app.scanner import scan_account
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            # 1) Quiet directory where ONLY unchanged MOV remains after pending HEIC was deleted
            d_quiet = acc.source_root / "quiet"
            d_quiet.mkdir(parents=True, exist_ok=True)
            f_mov = d_quiet / "IMG_Q1.MOV"
            f_mov.write_bytes(b"movbytes1234")
            old_ts = 1700000000.0
            _os.utime(f_mov, (old_ts, old_ts))

            # 2) In-flight static photo whose matching MOV just arrived -> both MUST be deferred cleanly!
            d_flight = acc.source_root / "flight"
            d_flight.mkdir(parents=True, exist_ok=True)
            f_img = d_flight / "IMG_F1.HEIC"
            f_fmov = d_flight / "IMG_F1.MOV"
            f_img.write_bytes(b"heicbytes")
            f_fmov.write_bytes(b"movbytes")
            _os.utime(f_img, (old_ts, old_ts))
            _os.utime(f_fmov, (old_ts, old_ts))

            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)
            db.upsert_discovered(
                "alice", "quiet/IMG_Q1.HEIC", "live_photo", 500, old_ts,
                paired_video_rel="quiet/IMG_Q1.MOV", paired_video_size=f_mov.stat().st_size, paired_video_mtime=old_ts, has_motion=True,
            )
            db.upsert_discovered("alice", "flight/IMG_F1.HEIC", "photo", f_img.stat().st_size, old_ts)
            db.commit()
            flight_id = db.conn.execute("SELECT id FROM items WHERE rel_path='flight/IMG_F1.HEIC'").fetchone()["id"]
            db.create_batch("alice-BF1", "alice")
            db.mark_item_staged(flight_id, "alice-BF1", "flight_IMG_F1.heic", f_img.stat().st_size)

            class FakeET:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def get_tags(self, paths, tags=None, params=None):
                    return [{"SourceFile": p, "ContentIdentifier": "CID-F1"} for p in paths]

            with patch("exiftool.ExifToolHelper", return_value=FakeET()):
                res = scan_account(cfg, acc, db, force_rescan=False)
            self.assertTrue(res["ok"])
            q_mov = db.conn.execute("SELECT item_type, status FROM items WHERE rel_path='quiet/IMG_Q1.MOV'").fetchone()
            self.assertIsNotNone(q_mov, "Orphan MOV in quiet dir MUST be released as standalone video!")
            self.assertEqual(q_mov["item_type"], "video")
            self.assertEqual(q_mov["status"], "pending")
            # In-flight photo stayed untouched AND its newly arrived MOV was deferred (not inserted standalone!)
            f_row = db.conn.execute("SELECT status, item_type FROM items WHERE id=?", (flight_id,)).fetchone()
            self.assertEqual(f_row["status"], "staged")
            self.assertEqual(f_row["item_type"], "photo")
            f_mov_row = db.conn.execute("SELECT id FROM items WHERE rel_path='flight/IMG_F1.MOV'").fetchone()
            self.assertIsNone(f_mov_row)
            db.close()

    def test_r10_p1_db_complete_rejects_leftover_staged_and_adb_shell_no_pty_echo(self) -> None:
        from app.db import BatchNotActiveError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = ProgressDB(root / "progress.db")
            db.upsert_discovered("alice", "2023/IMG_1.HEIC", "photo", 100, 1700000000.0)
            db.commit()
            iid = db.conn.execute("SELECT id FROM items").fetchone()["id"]
            db.create_batch("alice-B102", "alice")
            db.mark_item_staged(iid, "alice-B102", "IMG_1.heic", 100)
            with self.assertRaises(BatchNotActiveError):
                db.update_batch("alice-B102", status="completed")
            db.close()

            cfg = _make_test_config(root, (_make_account(root),))
            adb = AdbController(cfg)
            seen_args: list[list[str]] = []

            def fake_run(args, timeout=30, serial=None, redact_on_error=False, stdin_text=None):
                seen_args.append(list(args))
                return subprocess.CompletedProcess(["adb", *args], 0, "echoed 123456", "")

            with patch.object(adb, "_run", side_effect=fake_run):
                rc, out, err = adb._shell_stdin("S1", "input text 123456", redact_on_error=True)
            self.assertEqual(rc, 0)
            self.assertEqual(seen_args[0], ["shell", "-T"])
            self.assertEqual(out, "")
            self.assertEqual(err, "")

    def test_empty_adb_server_socket_env_is_stripped_for_local_usb(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = replace(_make_test_config(root, (_make_account(root),)), adb_server_socket="")
            adb = AdbController(cfg)
            with patch.dict(os.environ, {"ADB_SERVER_SOCKET": ""}):
                env = adb._base_env()
                self.assertNotIn("ADB_SERVER_SOCKET", env)

    def test_keyguard_check_reads_current_user_trust_line_not_user0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_test_config(root, (_make_account(root, "bob", uid=10, transport="adb"),))
            adb = AdbController(cfg)

            def fake_shell(_serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                if "dumpsys window policy" in cmd:
                    return 0, "mIsShowing=false", ""
                if "dumpsys window |" in cmd:
                    return 0, "", ""
                if "current" in cmd and "dumpsys trust" in cmd:
                    return 0, ' User "Secondary" (id=10, flags=0x10) (current): trusted=0, trustManaged=0, deviceLocked=0', ""
                # Non-current fallback would return User 0 locked!
                return 0, ' User "Owner" (id=0, flags=0x13): trusted=0, trustManaged=0, deviceLocked=1', ""

            with patch.object(adb, "_shell", side_effect=fake_shell):
                self.assertFalse(adb._is_keyguard_locked("S1"))

    def test_select_pending_items_newest_first_and_packs_full_2gb_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = ProgressDB(root / "progress.db")
            # Insert 250 small photos (~5 MB each = 1.25 GB total) with ascending timestamps
            for i in range(250):
                db.upsert_discovered(
                    "alice",
                    f"2026/IMG_{i:04d}.JPG",
                    "photo",
                    5 * 1024 * 1024,
                    1700000000.0 + i * 60.0,
                )
            db.commit()
            # With default 2GB budget and max_files=2000, ALL 250 items are packed, strictly newest -> oldest!
            picked = db.select_pending_items("alice", max_bytes=2 * 1024**3, max_files=2000)
            self.assertEqual(len(picked), 250)
            self.assertEqual(picked[0]["rel_path"], "2026/IMG_0249.JPG")
            self.assertEqual(picked[-1]["rel_path"], "2026/IMG_0000.JPG")
            # Respects max_bytes cap cleanly
            picked_cap = db.select_pending_items("alice", max_bytes=25 * 1024 * 1024, max_files=2000)
            self.assertEqual(len(picked_cap), 5)
            self.assertEqual([r["rel_path"] for r in picked_cap], [f"2026/IMG_{249 - k:04d}.JPG" for k in range(5)])
            db.close()

    def test_mediastore_push_preserves_date_modified_and_datetaken(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)
            src = root / "sample.jpg"
            src.write_bytes(b"jpeg-bytes-1234")
            orig_ts = 1396159034
            os.utime(src, (orig_ts, orig_ts))

            seen_cmds: list[str] = []

            def fake_shell(_serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                seen_cmds.append(cmd)
                if cmd.startswith("stat -c %s"):
                    return 0, str(src.stat().st_size), ""
                if "MediaStoreIO write" in cmd:
                    return 0, f"OK {src.stat().st_size}", ""
                return 0, "", ""

            def fake_run(args, timeout=30, serial=None, redact_on_error=False, stdin_text=None):
                return subprocess.CompletedProcess(["adb", *args], 0, "", "")

            with patch.object(adb, "_ensure_mediastore_helper"), \
                 patch.object(adb, "_shell", side_effect=fake_shell), \
                 patch.object(adb, "_run", side_effect=fake_run), \
                 patch.object(adb, "_mediastore_query", side_effect=[[{"_id": "77"}], [{"datetaken": "NULL"}]]), \
                 patch("time.sleep"):
                adb.push_file("S1", "/storage/emulated/10/DCIM/PixelSync_bob", src, "sample.jpg", android_user_id=10)

            insert_cmds = [c for c in seen_cmds if c.startswith("content insert")]
            update_cmds = [c for c in seen_cmds if c.startswith("content update")]
            scan_cmds = [c for c in seen_cmds if "MEDIA_SCANNER_SCAN_FILE" in c]
            self.assertEqual(len(insert_cmds), 1)
            self.assertIn(f"date_modified:l:{orig_ts}", insert_cmds[0])
            self.assertIn(f"datetaken:l:{orig_ts * 1000}", insert_cmds[0])
            self.assertEqual(len(scan_cmds), 1)
            self.assertTrue(any(f"date_modified:l:{orig_ts}" in c and f"datetaken:l:{orig_ts * 1000}" in c for c in update_cmds))

    def test_native_delete_from_device_fallback_strictly_gated_and_never_taps_trash(self) -> None:
        import xml.etree.ElementTree as ET

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            pkg = "com.google.android.apps.photos"
            # 1) When Account Menu shows '正在备份' (still backing up), fallback MUST NOT run!
            xml_home = ET.fromstring(f'<hierarchy><node package="{pkg}" resource-id="{pkg}:id/selected_account_disc" bounds="[1200,100][1400,260]"/></hierarchy>')
            xml_menu_busy = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" text="{acc.google_email}" bounds="[100,50][500,90]"/>'
                f'<node package="{pkg}" text="正在备份 5 项内容" bounds="[100,100][500,200]"/>'
                f'<node package="{pkg}" text="释放此设备的空间" bounds="[100,400][500,500]"/>'
                f'</hierarchy>'
            )
            xml_nothing = ET.fromstring(f'<hierarchy><node package="{pkg}" text="没有可释放的空间" bounds="[100,100][500,200]"/></hierarchy>')

            with patch.object(adb, "ensure_profile_active", return_value=(True, "user_10_ready")), \
                 patch.object(adb, "_ensure_photos_ready", return_value=xml_home), \
                 patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "set_display_power", return_value=True), \
                 patch.object(adb, "_shell", return_value=(0, "", "")), \
                 patch.object(adb, "_dump_ui_xml", side_effect=[xml_menu_busy, xml_nothing]), \
                 patch.object(adb, "_native_delete_from_device_in_camera") as mock_fb, \
                 patch("time.sleep"):
                res_busy = adb.trigger_native_free_up_space("S1", acc)
            self.assertEqual(res_busy["outcome"], "nothing_to_free_up")
            mock_fb.assert_not_called()

            # 2) Happy path: Backup complete -> Camera -> select end_checkmark -> overflow -> 从设备中删除 -> freed_ok (never move_to_trash!)
            tapped_cmds: list[str] = []

            def rec_shell(_serial: str, cmd: str, timeout: int = 30, redact_on_error: bool = False):
                tapped_cmds.append(cmd)
                return 0, "", ""

            xml_col_home = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" text="已完成备份" bounds="[100,100][300,200]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/tab_collections" text="合集" bounds="[500,2100][700,2300]"/>'
                f'</hierarchy>'
            )
            xml_col = ET.fromstring(
                f'<hierarchy><node package="{pkg}" text="相机" bounds="[100,1600][300,1750]"/></hierarchy>'
            )
            xml_cam_items = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/local_folders_standard_title" text="相机" bounds="[200,150][600,240]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/autobackup_folder_switch_icon" checked="true" bounds="[1200,300][1400,500]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/end_checkmark" content-desc="选择" bounds="[1250,550][1420,710]"/>'
                f'</hierarchy>'
            )
            xml_selected = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/action_mode_close_button" bounds="[0,112][196,280]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/move_to_trash" bounds="[1146,112][1314,280]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/actionbar_overflow" bounds="[1314,112][1440,280]"/>'
                f'</hierarchy>'
            )
            xml_overflow = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/title" text="从设备中删除" bounds="[796,183][1370,267]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/title" text="移至文件夹" bounds="[796,351][1370,435]"/>'
                f'</hierarchy>'
            )
            xml_confirm = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" text="要从设备中删除吗？该内容会保留在您的 Google 账号中。" bounds="[100,1000][1300,1200]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/delete_confirmation_button" text="从设备中删除" clickable="true" bounds="[800,1300][1200,1450]"/>'
                f'</hierarchy>'
            )
            xml_cam_empty = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/local_folders_standard_title" text="相机" bounds="[200,150][600,240]"/>'
                f'</hierarchy>'
            )

            with patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "_get_screen_size", return_value=(1440, 2560)), \
                 patch.object(adb, "_shell", side_effect=rec_shell), \
                 patch.object(
                     adb,
                     "_dump_ui_xml",
                     side_effect=[xml_col_home, xml_col, xml_cam_items, xml_cam_items, xml_selected, xml_overflow, xml_confirm, xml_cam_empty, xml_cam_empty],
                 ), \
                 patch("time.sleep"):
                fb_ok = adb._native_delete_from_device_in_camera("S1", acc, root / "ui.xml", expected_fg_uid=10)
            self.assertEqual(fb_ok["outcome"], "freed_ok")
            # Assert move_to_trash center (1230, 196) was NEVER tapped!
            self.assertNotIn("input tap 1230 196", tapped_cmds)
            self.assertIn("input tap 1377 196", tapped_cmds)  # actionbar_overflow center
            self.assertIn("input tap 1083 225", tapped_cmds)  # 从设备中删除 menu item
            self.assertIn("input tap 1000 1375", tapped_cmds)  # delete_confirmation_button

            # 3) Fail-closed when '从设备中删除' is NOT offered (unbacked-up item selected)
            xml_overflow_no_del = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/title" text="移至文件夹" bounds="[796,351][1370,435]"/>'
                f'</hierarchy>'
            )
            with patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "_get_screen_size", return_value=(1440, 2560)), \
                 patch.object(adb, "_shell", return_value=(0, "", "")), \
                 patch.object(
                     adb,
                     "_dump_ui_xml",
                     side_effect=[xml_col_home, xml_col, xml_cam_items, xml_cam_items, xml_selected, xml_overflow_no_del, xml_selected],
                 ), \
                 patch("time.sleep"):
                fb_safe = adb._native_delete_from_device_in_camera("S1", acc, root / "ui.xml", expected_fg_uid=10)
            self.assertEqual(fb_safe["outcome"], "nothing_to_free_up")

    def test_sliding_window_5gb_pool_refill_and_turn_drain(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc1 = _make_account(root, "alice", uid=0, transport="adb")
            acc2 = _make_account(root, "bob", uid=10, transport="adb")
            for a in (acc1, acc2):
                (a.source_root / "2026").mkdir(parents=True, exist_ok=True)
            # Create 3 real source files on acc1 (each 10 MB simulated via small bytes + mocked output sizes, or real 1 KB files with small pool thresholds)
            f_old = acc1.source_root / "2026" / "IMG_1.JPG"
            f_new1 = acc1.source_root / "2026" / "IMG_2.JPG"
            f_new2 = acc1.source_root / "2026" / "IMG_3.JPG"
            f_old.write_bytes(b"a" * 2048)
            f_new1.write_bytes(b"b" * 2048)
            f_new2.write_bytes(b"c" * 2048)
            (acc2.source_root / "2026" / "IMG_Y.JPG").write_bytes(b"y" * 2048)

            cfg = replace(
                _make_test_config(root, (acc1, acc2)),
                test_limit=0,
                batch_max_bytes=5000,       # 5 KB simulated 5 GB pool
                batch_max_files=100,
                pool_refill_min_bytes=1500, # 1.5 KB simulated refill threshold
                account_turn_hours=12.0,
            )
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "2026/IMG_1.JPG", "photo", 2048, 1700000100.0)
            disp.db.upsert_discovered("alice", "2026/IMG_2.JPG", "photo", 2048, 1700000200.0)
            disp.db.upsert_discovered("alice", "2026/IMG_3.JPG", "photo", 2048, 1700000300.0)
            disp.db.upsert_discovered("bob", "2026/IMG_Y.JPG", "photo", 2048, 1700000400.0)
            disp.db.commit()

            # Simulate an active on_device batch with 1 item (2048B) -> deficit 2952B >= 1500B -> MUST top up with newest IMG_3!
            id1 = disp.db.conn.execute("SELECT id FROM items WHERE rel_path='2026/IMG_1.JPG'").fetchone()["id"]
            disp.db.create_batch("alice-POOL1", "alice")
            disp.db.mark_item_staged(id1, "alice-POOL1", "2026_IMG_1_aa.jpg", 2048)
            disp.db.mark_batch_items_on_device_by_output("alice-POOL1", ["2026_IMG_1_aa.jpg"])
            disp.db.update_batch("alice-POOL1", status="on_device", item_count=1, total_bytes=2048, pushed_at=time.time() - 10)
            disp.db.set_kv("turn_account", "alice")
            disp.db.set_kv("turn_started_at", str(time.time() - 600))

            class DummyET:
                def __enter__(self): return self
                def __exit__(self, *a): return False

            pushed_calls: list[str] = []

            def fake_push(_serial, _dir, _local, remote_name, android_user_id=0, replace_existing=False):
                pushed_calls.append(remote_name)

            dev_info = DeviceInfo(
                serial="S1", state="ready", model="Pixel XL", device="marlin", android_release="10",
                free_mb=12000, battery_level=100, battery_temp_c=24.0, plugged=True, wifi_connected=True, current_user_id=0,
            )
            with patch("exiftool.ExifToolHelper", return_value=DummyET()), \
                 patch.object(disp.adb, "ensure_profile_active", return_value=(True, "user_0_ready")), \
                 patch.object(disp.adb, "list_device_sync_files", return_value={"2026_IMG_1_aa.jpg"}), \
                 patch.object(disp.adb, "push_file", side_effect=fake_push), \
                 patch.object(disp.adb, "verify_pushed_hashes", return_value=[]), \
                 patch.object(disp.adb, "register_media_batch"), \
                 patch.object(disp.adb, "nudge_photos_foreground"), \
                 patch.object(disp.adb, "get_photos_tx_bytes", return_value=1000):
                disp._monitor_on_device_batch("S1", dev_info, acc1, disp.db.get_active_batch())

            # IMG_3 (newest, 2048B) should have been topped up into the same pool -> 2 on_device items (~4096B <= 5000B)!
            self.assertEqual(len(pushed_calls), 1)
            self.assertIn("IMG_3", pushed_calls[0])
            on_dev = disp.db.get_batch_items("alice-POOL1", statuses=("on_device",))
            self.assertEqual(len(on_dev), 2)

            # Now simulate turn elapsed (13h > 12h) with bob pending -> MUST NOT refill IMG_2 (drains cleanly)!
            disp.db.set_kv("turn_started_at", str(time.time() - 13 * 3600))
            draining, reason = disp._should_drain_pool(acc1, disp.db.get_active_batch(), time.time())
            self.assertTrue(draining)
            self.assertIn("turn_elapsed", reason)
            disp.db.close()

    def test_sticky_account_turn_and_active_tx_prevents_false_stuck(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc1 = _make_account(root, "alice", uid=0, transport="adb")
            acc2 = _make_account(root, "bob", uid=10, transport="adb")
            cfg = replace(
                _make_test_config(root, (acc1, acc2)),
                test_limit=0,
                account_turn_hours=12.0,
                max_stuck_freeup_attempts=2,
            )
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "2026/IMG_1.JPG", "photo", 1000, 1700000100.0)
            disp.db.upsert_discovered("bob", "2026/IMG_2.JPG", "photo", 1000, 1700000200.0)
            disp.db.commit()

            # 1) Sticky turn stays on alice even after last_served_account='alice' while within 12h turn!
            self.assertEqual(disp._pick_next_account().name, "alice")
            disp.db.set_kv("last_served_account", "alice")
            self.assertEqual(disp._pick_next_account().name, "alice")

            # 2) Once 12h turn expires and bob has pending items -> rotates cleanly to bob!
            disp.db.set_kv("turn_started_at", str(time.time() - 13 * 3600))
            self.assertEqual(disp._pick_next_account().name, "bob")

            # 3) Active TX traffic during nothing_to_free_up does NOT increment freeup_attempts!
            id2 = disp.db.conn.execute("SELECT id FROM items WHERE account='bob'").fetchone()["id"]
            disp.db.create_batch("bob-B500", "bob")
            disp.db.mark_item_staged(id2, "bob-B500", "IMG_2_aa.jpg", 1000)
            disp.db.mark_batch_items_on_device_by_output("bob-B500", ["IMG_2_aa.jpg"])
            disp.db.update_batch(
                "bob-B500",
                status="on_device",
                item_count=1,
                total_bytes=1000,
                pushed_at=time.time() - 2000,
                last_freeup_at=time.time() - 2000,
                freeup_attempts=1,
            )
            disp._tx_active_since_freeup = True
            disp._last_tx_sample_ts = time.time()
            dev_info = DeviceInfo(
                serial="S1", state="ready", model="Pixel XL", device="marlin", android_release="10",
                free_mb=12000, battery_level=100, battery_temp_c=24.0, plugged=True, wifi_connected=True, current_user_id=10,
            )
            with patch.object(disp.adb, "list_device_sync_files", return_value={"IMG_2_aa.jpg"}), \
                 patch.object(disp.adb, "trigger_native_free_up_space", return_value={"outcome": "nothing_to_free_up", "detail": "still uploading"}):
                disp._monitor_on_device_batch("S1", dev_info, acc2, disp.db.get_active_batch())
            b = disp.db.get_active_batch()
            self.assertEqual(b["status"], "on_device")
            self.assertEqual(b["freeup_attempts"], 1)
            disp.db.close()

    def test_lan_api_server_multi_account_auth_and_end_to_end_flow(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from dataclasses import replace

        from app.api_server import _is_lan_ip, create_api_server

        # 1) LAN IP helper checks (IPv4, IPv4-mapped IPv6, public IP rejected)
        self.assertTrue(_is_lan_ip("192.168.1.10"))
        self.assertTrue(_is_lan_ip("::ffff:192.168.1.10"))
        self.assertTrue(_is_lan_ip("127.0.0.1"))
        self.assertFalse(_is_lan_ip("8.8.8.8"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc1 = _make_account(root, "alice", uid=0, transport="adb", google_email="alice@example.com")
            acc2 = _make_account(root, "bob", uid=10, transport="adb", google_email="bob@example.com")
            cfg = replace(
                _make_test_config(root, (acc1, acc2)),
                api_enabled=True,
                api_host="127.0.0.1",
                api_port=0,  # OS-assigned ephemeral port
                api_token="shared-secret-token-xyz",
                api_lan_only=True,
            )
            db = ProgressDB(cfg.db_path)
            db.upsert_discovered("alice", "2026/IMG_9001.JPG", "photo", 12345, 1700000100.0)
            db.commit()
            db.close()

            srv = create_api_server(cfg)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            def req(method: str, path: str, body: dict | None = None, token: str | None = "shared-secret-token-xyz"):
                headers = {}
                if token is not None:
                    headers["Authorization"] = f"Bearer {token}"
                data = None
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    data = json.dumps(body).encode("utf-8")
                r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                # 2) Missing/wrong token rejected with 401
                code_noauth, _ = req("GET", "/api/v1/status?with_device=0", token=None)
                self.assertEqual(code_noauth, 401)
                code_bad, _ = req("GET", "/api/v1/status?with_device=0", token="wrong")
                self.assertEqual(code_bad, 401)

                # 3) Shared token accesses status with BOTH Google emails & zero PIN exposure
                code_st, st = req("GET", "/api/v1/status?with_device=0")
                self.assertEqual(code_st, 200)
                self.assertTrue(st["ok"])
                emails = {a["name"]: a["google_email"] for a in st["accounts"]}
                self.assertEqual(emails, {"alice": "alice@example.com", "bob": "bob@example.com"})
                self.assertNotIn("pin", json.dumps(st).lower())

                # 4) Cross-account email mismatch on POST /api/v1/inventory MUST fail-closed (400)!
                inv_bad = {
                    "account": "alice",
                    "google_email": "bob@example.com",
                    "exported_at": _fresh_iso(),
                    "total": 0,
                    "items": [],
                }
                code_mis, _ = req("POST", "/api/v1/inventory?apply=0", body=inv_bad)
                self.assertEqual(code_mis, 400)

                # 5) Valid inventory upload -> dry-run preview -> import-apply -> plan-cleanup!
                inv_ok = {
                    "account": "alice",
                    "google_email": "alice@example.com",
                    "exported_at": _fresh_iso(),
                    "total": 1,
                    "items": [
                        {
                            "mediaKey": "MK1",
                            "dedupKey": "DK1",
                            "fileName": "IMG_9001.JPG",
                            "size": 12345,
                            "timestamp": 1700000100000,
                            "resWidth": 4032,
                            "resHeight": 3024,
                            "isLivePhoto": False,
                            "isOriginalQuality": True,
                            "takesUpSpace": False,
                            "isOwned": True,
                        }
                    ],
                }
                code_up, up = req("POST", "/api/v1/inventory?apply=0&with_plan=1", body=inv_ok)
                self.assertEqual(code_up, 200)
                self.assertEqual(up["import_result"]["total_skipped"], 1)
                self.assertEqual(up["import_result"]["applied_skipped"], 0)
                self.assertIn("plan", up)
                self.assertEqual(up["cleanup_summary"]["total_to_trash"], 0)

                code_ap, ap = req("POST", "/api/v1/import-apply", body={"account": "alice", "google_email": "alice@example.com"})
                self.assertEqual(code_ap, 200)
                self.assertEqual(ap["import_result"]["applied_skipped"], 1)

                code_pl, pl = req("POST", "/api/v1/plan-cleanup", body={"account": "alice", "google_email": "alice@example.com"})
                self.assertEqual(code_pl, 200)
                self.assertEqual(pl["plan"]["google_email"], "alice@example.com")
                self.assertEqual(pl["summary"]["total_to_trash"], 0)
                self.assertIn("reclaim_plan", pl)

                # 5b) Server-side inventory-prune removes trashed mediaKeys cleanly without full rescan!
                code_pr, pr = req(
                    "POST",
                    "/api/v1/inventory-prune",
                    body={"account": "alice", "google_email": "alice@example.com", "media_keys": ["MK1"]},
                )
                self.assertEqual(code_pr, 200)
                self.assertEqual(pr["pruned"], 1)
                self.assertEqual(pr["remaining_total"], 0)
            finally:
                srv.shutdown()
                srv.server_close()

        # 6) Refuses unauthenticated server when API_LAN_ONLY=false (fail-closed!)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_unsafe = replace(
                _make_test_config(root, (_make_account(root),)),
                api_enabled=True,
                api_token="",
                api_lan_only=False,
            )
            with self.assertRaises(ValueError):
                create_api_server(cfg_unsafe)

    def test_freeup_recognizes_in_progress_screen_and_waits_for_completion(self) -> None:
        """Regression: Google Photos can enter '正在释放此设备的空间' progress screen directly without a confirm button."""
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb", google_email="bob@example.com")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            xml_home = ET.fromstring(
                '<hierarchy><node package="com.google.android.apps.photos" '
                'resource-id="com.google.android.apps.photos:id/selected_account_disc" '
                'content-desc="bob@example.com" clickable="true" bounds="[1200,100][1400,260]"/></hierarchy>'
            )
            xml_menu = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" text="bob@example.com" bounds="[0,0][100,100]"/>'
                '<node package="com.google.android.apps.photos" '
                'resource-id="com.google.android.apps.photos:id/og_bento_card_title" '
                'text="释放此设备的空间" clickable="true" bounds="[100,1800][800,1920]"/>'
                '</hierarchy>'
            )
            xml_prog_0 = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/title" '
                'text="正在释放此设备的空间" clickable="false" bounds="[84,996][1356,1174]"/>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/free_up_space_progress_text" '
                'text="已完成 0%，共 1.23 GB" clickable="false" bounds="[84,1174][1356,1332]"/>'
                '</hierarchy>'
            )
            xml_prog_50 = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/title" '
                'text="正在释放此设备的空间" clickable="false" bounds="[84,996][1356,1174]"/>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/free_up_space_progress_text" '
                'text="已完成 50%，共 1.23 GB" clickable="false" bounds="[84,1174][1356,1332]"/>'
                '</hierarchy>'
            )
            xml_done = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/free_up_space_completed_title" '
                'text="已释放 1.23 GB" clickable="false" bounds="[84,996][1356,1174]"/>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/done_button" '
                'text="完成" clickable="true" bounds="[400,1600][900,1720]"/>'
                '</hierarchy>'
            )
            dumps = iter([xml_home, xml_menu, xml_prog_0, xml_prog_50, xml_done])
            with patch.object(adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(adb, "_apply_low_heat_display"), \
                 patch.object(adb, "_shell", return_value=(0, "", "")), \
                 patch.object(adb, "_launch_app", return_value=True), \
                 patch.object(adb, "set_display_power", return_value=True), \
                 patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "_dump_ui_xml", side_effect=lambda *a, **k: next(dumps)), \
                 patch("time.sleep"):
                res = adb.trigger_native_free_up_space("S1", acc)
            self.assertEqual(res["outcome"], "freed_ok")

    def test_freeup_progress_screen_returns_to_home_completes_cleanly(self) -> None:
        """Regression: if Free up progress screen returns cleanly to Photos home tabs, hand off to settle as freed_ok."""
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb", google_email="bob@example.com")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            xml_home = ET.fromstring(
                '<hierarchy><node package="com.google.android.apps.photos" '
                'resource-id="com.google.android.apps.photos:id/selected_account_disc" '
                'content-desc="bob@example.com" clickable="true" bounds="[1200,100][1400,260]"/></hierarchy>'
            )
            xml_menu = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" text="bob@example.com" bounds="[0,0][100,100]"/>'
                '<node package="com.google.android.apps.photos" '
                'resource-id="com.google.android.apps.photos:id/og_bento_card_title" '
                'text="释放此设备的空间" clickable="true" bounds="[100,1800][800,1920]"/>'
                '</hierarchy>'
            )
            xml_prog = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/free_up_space_progress_text" '
                'text="已完成 10%，共 1.23 GB" clickable="false" bounds="[84,1174][1356,1332]"/>'
                '</hierarchy>'
            )
            xml_back_home = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/tab_photos" '
                'text="照片" clickable="true" bounds="[100,2100][300,2250]"/>'
                '</hierarchy>'
            )
            dumps = iter([xml_home, xml_menu, xml_prog, xml_back_home])
            with patch.object(adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(adb, "_apply_low_heat_display"), \
                 patch.object(adb, "_shell", return_value=(0, "", "")), \
                 patch.object(adb, "_launch_app", return_value=True), \
                 patch.object(adb, "set_display_power", return_value=True), \
                 patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "_dump_ui_xml", side_effect=lambda *a, **k: next(dumps)), \
                 patch("time.sleep"):
                res = adb.trigger_native_free_up_space("S1", acc)
            self.assertEqual(res["outcome"], "freed_ok")

    def test_verify_motion_photo_allows_small_xmp_compaction_when_video_sha_matches(self) -> None:
        """Regression: HEIC XMP rewrite can compact ~1-2 KB of existing XMP padding while keeping full video SHA-256 intact."""
        from app.muxer_wrap import verify_motion_photo

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_vid = root / "IMG_3552.MOV"
            vid_bytes = b"ftypqt  " + (b"\xAB" * 50000)
            src_vid.write_bytes(vid_bytes)
            src_img_size = 1_742_687

            # Case 1: Benign -1320 B XMP compaction with exact video SHA-256 -> PASS
            out_ok = root / "ok.heic"
            img_compacted = b"\x00" * (src_img_size - 1320)
            out_ok.write_bytes(img_compacted + vid_bytes)

            class FakeET:
                def get_metadata(self, _paths):
                    return [
                        {
                            "XMP:MotionPhoto": 1,
                            "XMP:DirectoryItemMime": ["image/heic", "video/quicktime"],
                            "XMP:DirectoryItemLength": [0, len(vid_bytes)],
                        }
                    ]

            info = verify_motion_photo(FakeET(), out_ok, src_img_size=src_img_size, src_vid_size=len(vid_bytes), src_vid_path=src_vid)
            self.assertEqual(info["MotionPhoto"], "1")
            self.assertEqual(info["VerifiedVideoBytes"], len(vid_bytes))

            # Case 2: Genuine >64 KB image truncation -> STILL REJECTED
            out_trunc = root / "trunc.heic"
            out_trunc.write_bytes((b"\x00" * (src_img_size - 100_000)) + vid_bytes)
            with self.assertRaises(RuntimeError):
                verify_motion_photo(FakeET(), out_trunc, src_img_size=src_img_size, src_vid_size=len(vid_bytes), src_vid_path=src_vid)

    def test_freeup_retries_transient_ui_dump_and_uses_clear_task(self) -> None:
        """Regression: _ensure_photos_ready uses --activity-clear-task and transient None UI dumps retry cleanly."""
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb", google_email="bob@example.com")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            xml_stale_sub = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/close_button" '
                'clickable="true" bounds="[14,98][182,266]"/>'
                '<node package="com.google.android.apps.photos" resource-id="com.google.android.apps.photos:id/free_up_button" '
                'text="释放 2.22 GB 空间" clickable="true" bounds="[100,1800][900,1920]"/>'
                '</hierarchy>'
            )
            xml_home = ET.fromstring(
                '<hierarchy><node package="com.google.android.apps.photos" '
                'resource-id="com.google.android.apps.photos:id/selected_account_disc" '
                'content-desc="bob@example.com" clickable="true" bounds="[1200,100][1400,260]"/></hierarchy>'
            )
            xml_menu = ET.fromstring(
                '<hierarchy>'
                '<node package="com.google.android.apps.photos" text="bob@example.com" bounds="[0,0][100,100]"/>'
                '<node package="com.google.android.apps.photos" text="释放此设备的空间" clickable="true" bounds="[100,1800][800,1920]"/>'
                '</hierarchy>'
            )
            xml_none = ET.fromstring(
                '<hierarchy><node package="com.google.android.apps.photos" text="没有可释放的空间" bounds="[100,500][900,700]"/></hierarchy>'
            )
            # First dump after closing subscreen returns None (animation), second succeeds;
            # First dump after tapping avatar returns None (drawer animation), second succeeds.
            dumps = iter([xml_stale_sub, None, xml_home, None, xml_menu, xml_none])
            launch_kwargs: list[dict] = []

            def fake_launch(serial, pkg, android_user_id=0, clear_task=False):
                launch_kwargs.append({"uid": android_user_id, "clear_task": clear_task})
                return True

            with patch.object(adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(adb, "_shell", return_value=(0, "", "")), \
                 patch.object(adb, "_launch_app", side_effect=fake_launch), \
                 patch.object(adb, "set_display_power", return_value=True), \
                 patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "_dump_ui_xml", side_effect=lambda *a, **k: next(dumps)), \
                 patch("time.sleep"):
                res = adb.trigger_native_free_up_space("S1", acc)
            self.assertEqual(res["outcome"], "nothing_to_free_up")
            self.assertTrue(launch_kwargs and launch_kwargs[0]["clear_task"])

    def test_telegram_notifier_persists_cooldown_across_restarts(self) -> None:
        from dataclasses import replace
        from app.notifier import TelegramNotifier

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = replace(
                _make_test_config(root, (_make_account(root),)),
                tg_enabled=True,
                tg_relay_url="http://127.0.0.1:8877/v1/send",
            )
            db = ProgressDB(cfg.db_path)
            calls: list[str] = []

            class FakeResp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False

            def fake_urlopen(req, timeout=10):
                calls.append(req.full_url)
                return FakeResp()

            now_val = [1_798_200_000.0]
            with patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                 patch("app.notifier.time.time", side_effect=lambda: now_val[0]):
                n1 = TelegramNotifier(cfg, db=db)
                self.assertTrue(n1.send("first", dedup_key="wipe_guard_b1", cooldown_sec=43200))
                self.assertFalse(n1.send("dup same proc", dedup_key="wipe_guard_b1", cooldown_sec=43200))
                # Simulate container restart (fresh TelegramNotifier backed by same SQLite db)
                now_val[0] += 3600.0
                n2 = TelegramNotifier(cfg, db=db)
                self.assertFalse(n2.send("dup after restart", dedup_key="wipe_guard_b1", cooldown_sec=43200))
                # After 12h cooldown expires, delivery is allowed again
                now_val[0] += 40000.0
                self.assertTrue(n2.send("after cooldown", dedup_key="wipe_guard_b1", cooldown_sec=43200))
            self.assertEqual(len(calls), 2)
            db.close()

    def test_mediastore_batch_sha256_and_batch_push_single_jvm(self) -> None:
        """Performance: multiple User 10 files use single-JVM MediaStoreIO batch-write & batch-sha256."""
        from app.adb_ctrl import sha256_file

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            f1 = root / "a.heic"
            f2 = root / "b.jpg"
            f1.write_bytes(b"hello-heic-1")
            f2.write_bytes(b"hello-jpg-2")
            sha1 = sha256_file(f1)
            sha2 = sha256_file(f2)

            stdin_calls: list[tuple[str, str]] = []

            def fake_stdin(serial, shell_cmd, stdin_text, timeout=30, redact_on_error=False):
                stdin_calls.append((shell_cmd, stdin_text))
                if "batch-write" in shell_cmd:
                    return 0, f"OK\ta.heic\t{f1.stat().st_size}\tcontent://media/external/images/media/101\nOK\tb.jpg\t{f2.stat().st_size}\tcontent://media/external/images/media/102\n", ""
                if "batch-fix-dates" in shell_cmd:
                    return 0, "OK\ta.heic\nOK\tb.jpg\n", ""
                if "batch-sha256" in shell_cmd:
                    return 0, f"OK\ta.heic\t{sha1}\nOK\tb.jpg\t{sha2}\n", ""
                return 0, "", ""

            fake_run_res = type("R", (), {"returncode": 0, "stdout": "2 files pushed", "stderr": ""})()
            with patch.object(adb, "_ensure_mediastore_helper"), \
                 patch.object(adb, "_shell", return_value=(0, "", "")), \
                 patch.object(adb, "_run", return_value=fake_run_res), \
                 patch.object(adb, "_shell_cmd_stdin", side_effect=fake_stdin), \
                 patch.object(adb, "_mediastore_list_published_map", return_value={
                     "a.heic": ("content://media/external/images/media", "101"),
                     "b.jpg": ("content://media/external/images/media", "102"),
                 }), \
                 patch("time.sleep"):
                ok_names, fail_map = adb.push_files_batch("S1", acc.device_sync_dir, [(f1, "a.heic"), (f2, "b.jpg")], android_user_id=10, account_label="bob")
                mismatched = adb.verify_pushed_hashes("S1", acc.device_sync_dir, {"a.heic": sha1, "b.jpg": sha2}, android_user_id=10)

            self.assertEqual(ok_names, ["a.heic", "b.jpg"])
            self.assertEqual(fail_map, {})
            self.assertEqual(mismatched, [])
            ops = [cmd for cmd, _ in stdin_calls]
            self.assertTrue(any("batch-write 10" in c for c in ops))
            self.assertTrue(any("batch-fix-dates 10" in c for c in ops))
            self.assertTrue(any("batch-sha256 10" in c for c in ops))

    def test_camera_fallback_isolates_unbacked_up_day_group_and_deletes_backed_up(self) -> None:
        """Regression: 1 unbacked-up day group (e.g. 0.10s MOV) must NOT block deleting subsequent backed-up day groups."""
        import xml.etree.ElementTree as ET
        pkg = "com.google.android.apps.photos"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb", google_email="bob@example.com")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)

            xml_home = ET.fromstring(f'<hierarchy><node package="{pkg}" resource-id="{pkg}:id/tab_collections" text="合集" clickable="true" bounds="[500,2100][800,2300]"/></hierarchy>')
            xml_col = ET.fromstring(f'<hierarchy><node package="{pkg}" text="相机" clickable="true" bounds="[100,1500][400,1800]"/></hierarchy>')
            xml_two_groups = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/local_folders_standard_title" text="相机" bounds="[100,100][400,200]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/end_checkmark" bounds="[1300,400][1400,500]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/end_checkmark" bounds="[1300,800][1400,900]"/>'
                f'</hierarchy>'
            )
            xml_sel = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/action_mode_close_button" clickable="true" bounds="[20,100][140,220]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/actionbar_overflow" clickable="true" bounds="[1320,100][1430,220]"/>'
                f'</hierarchy>'
            )
            xml_ov = ET.fromstring(f'<hierarchy><node package="{pkg}" resource-id="{pkg}:id/title" text="从设备中删除" clickable="true" bounds="[800,180][1360,260]"/></hierarchy>')
            xml_unbacked_dlg = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" resource-id="{pkg}:id/message" text="部分内容尚未备份。要从设备中永久删除吗？" bounds="[100,1000][1300,1200]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/delete_confirmation_button" text="从设备中删除" clickable="true" bounds="[800,1300][1200,1450]"/>'
                f'</hierarchy>'
            )
            xml_safe_dlg = ET.fromstring(
                f'<hierarchy>'
                f'<node package="{pkg}" text="从设备中删除？这些照片会保留在您的 Google 账号中" bounds="[100,1000][1300,1200]"/>'
                f'<node package="{pkg}" resource-id="{pkg}:id/delete_confirmation_button" text="从设备中删除" clickable="true" bounds="[800,1300][1200,1450]"/>'
                f'</hierarchy>'
            )
            xml_empty = ET.fromstring(f'<hierarchy><node package="{pkg}" resource-id="{pkg}:id/local_folders_standard_title" text="相机" bounds="[100,100][400,200]"/></hierarchy>')

            taps: list[str] = []

            def rec_shell(serial, cmd, timeout=30, redact_on_error=False):
                if cmd.startswith("input "):
                    taps.append(cmd)
                return 0, "", ""

            dumps = iter([
                xml_home, xml_col, xml_two_groups,
                xml_two_groups, xml_sel, xml_ov, xml_unbacked_dlg, xml_sel,
                xml_two_groups, xml_sel, xml_ov, xml_unbacked_dlg, xml_sel,
                xml_two_groups, xml_sel, xml_ov, xml_safe_dlg, xml_empty,
                xml_empty,
            ])
            with patch.object(adb, "get_current_user", return_value=10), \
                 patch.object(adb, "_get_screen_size", return_value=(1440, 2560)), \
                 patch.object(adb, "_shell", side_effect=rec_shell), \
                 patch.object(adb, "_dump_ui_xml", side_effect=lambda *a, **k: next(dumps)), \
                 patch("time.sleep"):
                res = adb._native_delete_from_device_in_camera("S1", acc, root / "ui.xml", expected_fg_uid=10)
            self.assertEqual(res["outcome"], "freed_ok")
            self.assertEqual(taps.count("input tap 1000 1375"), 1)

    def test_stage_item_rejects_sub_300ms_unbackuppable_video_fragment(self) -> None:
        """Regression: tiny standalone <0.30s videos (e.g. 0.10s MOV) are rejected before pushing to Pixel 1."""
        from app.muxer_wrap import stage_item

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            tiny_mov = src / "IMG_3626.MOV"
            tiny_mov.write_bytes(b"0" * 180_000)

            class FakeETShort:
                def get_metadata(self, _paths):
                    return [{"QuickTime:Duration": 0.10}]

            from app.muxer_wrap import SkippableMediaError
            with self.assertRaises(SkippableMediaError):
                stage_item(FakeETShort(), src, root / "work", root / "stage", "video", "IMG_3626.MOV")

            class FakeETOk:
                def get_metadata(self, _paths):
                    return [{"QuickTime:Duration": 1.25}]

            out_name, out_sz, _ = stage_item(FakeETOk(), src, root / "work", root / "stage", "video", "IMG_3626.MOV")
            self.assertEqual(out_sz, 180_000)
            self.assertTrue((root / "stage" / out_name).is_file())

    def test_import_cloud_skips_tz_shifted_and_exif_verified_exact_free_originals(self) -> None:
        """Exact (stem, size, media_kind) free originals with timezone-shifted mtime or EXIF capture time must skip."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice")
            (acc.source_root / "2024").mkdir(parents=True, exist_ok=True)
            drifted_file = acc.source_root / "2024" / "IMG_2002.JPG"
            drifted_file.write_bytes(b"x" * 2_000_000)
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)

            # 1) PNG screenshot with exact 16h (57600s) timezone shift between UTC-8 cloud & UTC+8 NAS mtime
            db.upsert_discovered("alice", "2020/IMG_2001.PNG", "photo", 768752, 1581000000.0)
            # 2) JPG whose mtime drifted 5 days later on copy, but EXIF DateTimeOriginal matches cloud exactly
            db.upsert_discovered("alice", "2024/IMG_2002.JPG", "photo", 2_000_000, 1730432000.0)
            # 3) Byte-identical quota-consuming item -> must NOT skip, must report quota_sha1_dedup_blocked
            db.upsert_discovered("alice", "2024/IMG_2003.JPG", "photo", 3_000_000, 1730500000.0)
            # 4) Different photo 1 year later with same stem & size (no EXIF match) -> must NOT skip
            db.upsert_discovered("alice", "2025/IMG_2001.PNG", "photo", 768752, 1612536000.0)
            db.commit()

            # 2024-10-27 12:00:00 +08:00 == 1730001600
            exif_ts_ms = int(
                datetime(2024, 10, 27, 12, 0, 0, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000
            )
            cloud = {
                "account": "alice",
                "google_email": "owner@example.com",
                "exported_at": _fresh_iso(),
                "items": [
                    {
                        "mediaKey": "mk_tz",
                        "dedupKey": "dk_tz",
                        "fileName": "IMG_2001.PNG",
                        "timestamp": int((1581000000.0 + 57600.0) * 1000),
                        "timezoneOffset": -28800000,
                        "size": 768752,
                        "isLivePhoto": False,
                        "takesUpSpace": False,
                        "isOriginalQuality": True,
                        "isOwned": True,
                    },
                    {
                        "mediaKey": "mk_exif",
                        "dedupKey": "dk_exif",
                        "fileName": "IMG_2002.JPG",
                        "timestamp": exif_ts_ms,
                        "timezoneOffset": 28800000,
                        "size": 2_000_000,
                        "isLivePhoto": False,
                        "takesUpSpace": False,
                        "isOriginalQuality": True,
                        "isOwned": True,
                    },
                    {
                        "mediaKey": "mk_quota",
                        "dedupKey": "dk_quota",
                        "fileName": "IMG_2003.JPG",
                        "timestamp": 1730500000000,
                        "timezoneOffset": 28800000,
                        "size": 3_000_000,
                        "isLivePhoto": False,
                        "takesUpSpace": True,
                        "isOriginalQuality": True,
                        "isOwned": True,
                    },
                ],
            }
            inv = root / "cloud.json"
            inv.write_text(json.dumps(cloud), encoding="utf-8")

            class FakeExifHelper:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def get_tags(self, paths, tags=None, params=None):
                    return [
                        {
                            "SourceFile": str(drifted_file),
                            "EXIF:DateTimeOriginal": "2024:10:27 12:00:00",
                        }
                    ]

            with patch("app.cloud_sync.exiftool.ExifToolHelper", FakeExifHelper):
                res = import_cloud_inventory(cfg, db, acc, inv, skip_quota_consuming=False, apply=True)

            self.assertEqual(res["skip_cloud_exact"], 2)
            self.assertEqual(res["quota_sha1_dedup_blocked"], 1)
            self.assertEqual(res["quota_sha1_dedup_blocked_bytes"], 3_000_000)
            self.assertEqual(res["keep_new"], 1)
            rows = {
                r["rel_path"]: (r["status"], r["error_msg"])
                for r in db.conn.execute("SELECT rel_path, status, error_msg FROM items").fetchall()
            }
            self.assertEqual(rows["2020/IMG_2001.PNG"], ("skipped_cloud", "cloud_exact_stem_size_tz"))
            self.assertEqual(rows["2024/IMG_2002.JPG"], ("skipped_cloud", "cloud_exact_stem_size_exif"))
            self.assertEqual(rows["2024/IMG_2003.JPG"][0], "pending")
            self.assertEqual(rows["2025/IMG_2001.PNG"][0], "pending")
            db.close()

    def test_nonblocking_cleanup_failure_quarantines_stragglers_and_rotates(self) -> None:
        """Production ADB mode: cleanup failure NEVER stalls the pipeline or blocks sibling account rotation."""
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc1 = _make_account(root, "alice", uid=0, transport="adb")
            acc2 = _make_account(root, "bob", uid=10, transport="adb")
            acc1.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = replace(
                _make_test_config(root, (acc1, acc2)),
                test_limit=0,
                account_turn_hours=12.0,
                max_stuck_freeup_attempts=6,
            )
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "2020/IMG_1982.MOV", "video", 190_000, 1584600000.0)
            disp.db.upsert_discovered("bob", "2026/IMG_9001.JPG", "photo", 1000, 1730000000.0)
            disp.db.commit()

            id1 = disp.db.conn.execute("SELECT id FROM items WHERE account='alice'").fetchone()["id"]
            disp.db.create_batch("alice-B900", "alice")
            disp.db.mark_item_staged(id1, "alice-B900", "IMG_1982_deadbeef.mov", 190_000)
            disp.db.mark_batch_items_on_device_by_output("alice-B900", ["IMG_1982_deadbeef.mov"])
            disp.db.update_batch(
                "alice-B900",
                status="on_device",
                item_count=1,
                total_bytes=190_000,
                pushed_at=time.time() - 5000,
                last_freeup_at=time.time() - 5000,
                freeup_attempts=1,
            )
            # Mark alice turn as elapsed -> draining=True -> tight 2-attempt non-blocking cap!
            disp.db.set_kv("turn_account", "alice")
            disp.db.set_kv("turn_started_at", str(time.time() - 15 * 3600))
            disp._last_tx_sample_ts = time.time()

            dev_info = DeviceInfo(
                serial="S1", state="ready", model="Pixel XL", device="marlin", android_release="10",
                free_mb=12000, battery_level=100, battery_temp_c=24.0, plugged=True, wifi_connected=True, current_user_id=0,
            )
            evicted_calls: list[list[str]] = []

            def fake_delete(serial, sync_dir, names, android_user_id=0):
                evicted_calls.append(list(names))
                return list(names), []

            with patch.object(disp.adb, "list_device_sync_files", return_value={"IMG_1982_deadbeef.mov"}), \
                 patch.object(disp.adb, "trigger_native_free_up_space", return_value={"outcome": "nothing_to_free_up", "detail": "blocked"}), \
                 patch.object(disp.adb, "delete_device_sync_files", side_effect=fake_delete):
                disp._monitor_on_device_batch("S1", dev_info, acc1, disp.db.get_active_batch())

            # Batch must be finalized (NOT stuck!), item marked failed (NEVER backed_up!), temp evicted, bob ready next!
            self.assertIsNone(disp.db.get_active_batch())
            b_row = disp.db.conn.execute("SELECT status FROM batches WHERE batch_id='alice-B900'").fetchone()
            self.assertEqual(b_row["status"], "completed")
            i_row = disp.db.conn.execute("SELECT status, error_msg FROM items WHERE id=?", (id1,)).fetchone()
            self.assertEqual(i_row["status"], "failed")
            self.assertIn("freeup_failed_quarantined", i_row["error_msg"])
            self.assertEqual(evicted_calls, [["IMG_1982_deadbeef.mov"]])
            self.assertEqual(disp._pick_next_account().name, "bob")

            # Residual gate in production ADB mode must evict untracked temp files & return True (never block!)
            with patch.object(disp.adb, "trigger_native_free_up_space", return_value={"outcome": "nothing_to_free_up", "detail": "noop"}), \
                 patch.object(disp.adb, "list_device_sync_files", return_value={"stray_leftover.mov"}), \
                 patch.object(disp.adb, "delete_device_sync_files", side_effect=fake_delete):
                can_proceed = disp._handle_residual_gate("S1", acc1, 1, acc1.device_sync_dir)
            self.assertTrue(can_proceed)
            self.assertIn(["stray_leftover.mov"], evicted_calls)
            disp.db.close()

    def test_plan_quota_reclaim_verifies_nas_disk_and_requeues_safely(self) -> None:
        """Option 1A: Quota Reclaim strictly verifies NAS :ro disk files, respects dedupKey disjointness, and requeues."""
        from app.cloud_sync import plan_quota_reclaim, requeue_quota_reclaim_items

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb", google_email="owner@example.com")
            (acc.source_root / "2024").mkdir(parents=True, exist_ok=True)
            f_ok = acc.source_root / "2024" / "IMG_8001.JPG"
            f_ok.write_bytes(b"a" * 2_500_000)
            f_pend = acc.source_root / "2024" / "IMG_8002.JPG"
            f_pend.write_bytes(b"b" * 1_800_000)
            # IMG_8003 is in DB but missing on NAS disk -> MUST NOT be included in reclaim plan!
            cfg = _make_test_config(root, (acc,))
            db = ProgressDB(cfg.db_path)

            db.upsert_discovered("alice", "2024/IMG_8001.JPG", "photo", 2_500_000, 1730000100.0)
            db.upsert_discovered("alice", "2024/IMG_8002.JPG", "photo", 1_800_000, 1730000200.0)
            db.upsert_discovered("alice", "2024/IMG_8003.JPG", "photo", 1_900_000, 1730000300.0)
            db.conn.execute("UPDATE items SET status='backed_up' WHERE rel_path='2024/IMG_8001.JPG'")
            db.commit()

            cloud = {
                "account": "alice",
                "google_email": "owner@example.com",
                "exported_at": _fresh_iso(),
                "items": [
                    # 1) Verified backed_up on NAS -> include in reclaim plan + requeue!
                    {"mediaKey": "mk1", "dedupKey": "dk1", "fileName": "IMG_8001.JPG", "timestamp": 1730000100000, "size": 2_500_000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    # 2) Verified pending on NAS -> include in reclaim plan (already pending)!
                    {"mediaKey": "mk2", "dedupKey": "dk2", "fileName": "IMG_8002.JPG", "timestamp": 1730000200000, "size": 1_800_000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    # 3) Missing on NAS disk -> fail-closed exclude!
                    {"mediaKey": "mk3", "dedupKey": "dk3", "fileName": "IMG_8003.JPG", "timestamp": 1730000300000, "size": 1_900_000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    # 4) Cloud-only (not on NAS) -> fail-closed exclude!
                    {"mediaKey": "mk4", "dedupKey": "dk4", "fileName": "IMG_9999.JPG", "timestamp": 1730000400000, "size": 2_000_000, "isLivePhoto": False, "takesUpSpace": True, "isOriginalQuality": True, "isOwned": True},
                    # 5) Already free -> exclude!
                    {"mediaKey": "mk5", "dedupKey": "dk5", "fileName": "IMG_8005.JPG", "timestamp": 1730000500000, "size": 2_000_000, "isLivePhoto": False, "takesUpSpace": False, "isOriginalQuality": True, "isOwned": True},
                ],
            }
            inv = root / "cloud.json"
            inv.write_text(json.dumps(cloud), encoding="utf-8")

            res = plan_quota_reclaim(cfg, db, acc, inv, root / "cleanup")
            plan = res["plan"]
            self.assertEqual(plan["plan_kind"], "quota_reclaim")
            self.assertEqual(set(plan["trash_media_keys"]), {"mk1", "mk2"})
            self.assertEqual(plan["summary"]["total_to_trash"], 2)
            self.assertEqual(plan["summary"]["reclaim_quota_bytes"], 2_500_000 + 1_800_000)
            self.assertEqual(plan["summary"]["skipped_unverified_nas"], 1)
            self.assertEqual(plan["summary"]["skipped_no_nas_match"], 1)

            rq = requeue_quota_reclaim_items(db, acc, plan["requeue_item_ids"])
            self.assertEqual(rq["requeued"], 1)  # IMG_8001 backed_up -> pending
            self.assertEqual(rq["already_pending"], 1)  # IMG_8002 stays pending
            st1 = db.conn.execute("SELECT status FROM items WHERE rel_path='2024/IMG_8001.JPG'").fetchone()["status"]
            self.assertEqual(st1, "pending")
            db.close()

    def test_production_vanished_files_requeue_nonblocking_and_preserve_survivors(self) -> None:
        """Production mode (test_limit=0): files vanished outside freeup (e.g. cloud Trash sync during Quota Reclaim)
        must requeue safely to pending (NEVER backed_up) and let surviving files continue without sticking."""
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = replace(_make_test_config(root, (acc,)), test_limit=0)
            disp = Dispatcher(cfg)

            disp.db.upsert_discovered("alice", "2026/IMG_V1.JPG", "photo", 1000, 1730000100.0)
            disp.db.upsert_discovered("alice", "2026/IMG_S2.JPG", "photo", 2000, 1730000200.0)
            disp.db.commit()
            rows = disp.db.conn.execute("SELECT id, rel_path FROM items ORDER BY id").fetchall()
            id_v1, id_s2 = rows[0]["id"], rows[1]["id"]

            disp.db.create_batch("alice-B999", "alice")
            disp.db.mark_item_staged(id_v1, "alice-B999", "IMG_V1_aa.jpg", 1000)
            disp.db.mark_item_staged(id_s2, "alice-B999", "IMG_S2_bb.jpg", 2000)
            disp.db.mark_batch_items_on_device_by_output("alice-B999", ["IMG_V1_aa.jpg", "IMG_S2_bb.jpg"])
            disp.db.update_batch(
                "alice-B999",
                status="stuck",
                item_count=2,
                total_bytes=3000,
                pushed_at=time.time() - 3600,
                last_freeup_at=time.time() - 10,
                freeup_executed_at=None,
                note="vanished_outside_freeup_window(1)",
            )
            (acc.staging_dir / "IMG_V1_aa.jpg").write_bytes(b"v")
            (acc.staging_dir / "IMG_S2_bb.jpg").write_bytes(b"s")

            dev_info = DeviceInfo(
                serial="S1", state="ready", model="Pixel XL", device="marlin", android_release="10",
                free_mb=12000, battery_level=100, battery_temp_c=24.0, plugged=True, wifi_connected=True, current_user_id=0,
            )
            disp._last_tx_sample_ts = time.time()
            # Only IMG_S2_bb.jpg remains on device; IMG_V1_aa.jpg vanished outside freeup window!
            with patch.object(disp.adb, "list_device_sync_files", return_value={"IMG_S2_bb.jpg"}):
                disp._monitor_on_device_batch("S1", dev_info, acc, disp.db.get_active_batch())

            # IMG_V1 must be safely requeued to pending (NOT backed_up!), staging cleaned, batch un-stuck -> on_device!
            st_v1 = disp.db.conn.execute("SELECT status, batch_id FROM items WHERE id=?", (id_v1,)).fetchone()
            st_s2 = disp.db.conn.execute("SELECT status, batch_id FROM items WHERE id=?", (id_s2,)).fetchone()
            b_row = disp.db.get_active_batch()
            self.assertEqual(st_v1["status"], "pending")
            self.assertIsNone(st_v1["batch_id"])
            self.assertEqual(st_s2["status"], "on_device")
            self.assertEqual(b_row["status"], "on_device")
            self.assertEqual(b_row["item_count"], 1)
            self.assertFalse((acc.staging_dir / "IMG_V1_aa.jpg").exists())
            self.assertTrue((acc.staging_dir / "IMG_S2_bb.jpg").exists())
            disp.db.close()

    def test_mediastore_batch_push_and_sha256_use_shell_cmd_stdin(self) -> None:
        """Regression: User 10 batch-write / batch-fix-dates / batch-sha256 MUST pass stdin via _shell_cmd_stdin."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "bob", uid=10, transport="adb")
            cfg = _make_test_config(root, (acc,))
            adb = AdbController(cfg)
            adb._helper_ready.add("S1")

            f1 = root / "a.jpg"
            f2 = root / "b.jpg"
            f1.write_bytes(b"hello-world-1")
            f2.write_bytes(b"hello-world-2")
            from app.adb_ctrl import sha256_file
            h1, h2 = sha256_file(f1), sha256_file(f2)

            stdin_calls: list[tuple[str, str]] = []

            def fake_run(args, timeout=30, serial=None, redact_on_error=False, stdin_text=None):
                cmd_str = " ".join(args)
                if args[:2] == ["shell", "-T"] and len(args) >= 3:
                    stdin_calls.append((args[2], stdin_text or ""))
                    if "batch-write" in args[2]:
                        return subprocess.CompletedProcess(
                            args, 0,
                            stdout=f"OK\ta.jpg\t{f1.stat().st_size}\tcontent://media/external/images/media/101\nOK\tb.jpg\t{f2.stat().st_size}\tcontent://media/external/images/media/102\n",
                            stderr="",
                        )
                    if "batch-fix-dates" in args[2]:
                        return subprocess.CompletedProcess(args, 0, stdout="OK\ta.jpg\nOK\tb.jpg\n", stderr="")
                    if "batch-sha256" in args[2]:
                        return subprocess.CompletedProcess(args, 0, stdout=f"OK\ta.jpg\t{h1}\nOK\tb.jpg\t{h2}\n", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch.object(adb, "_run", side_effect=fake_run), \
                 patch.object(adb, "_mediastore_list_published_map", return_value={
                     "a.jpg": ("content://media/external/images/media", "101"),
                     "b.jpg": ("content://media/external/images/media", "102"),
                 }):
                ok_names, fail_map = adb.push_files_batch(
                    "S1",
                    acc.device_sync_dir,
                    [(f1, "a.jpg"), (f2, "b.jpg")],
                    android_user_id=10,
                    chunk_files=25,
                    account_label="bob",
                )
                mismatched = adb.verify_pushed_hashes(
                    "S1",
                    acc.device_sync_dir,
                    {"a.jpg": h1, "b.jpg": h2},
                    android_user_id=10,
                )

            self.assertEqual(ok_names, ["a.jpg", "b.jpg"])
            self.assertEqual(fail_map, {})
            self.assertEqual(mismatched, [])
            cmds_seen = [c for c, _ in stdin_calls]
            self.assertTrue(any("batch-write 10" in c for c in cmds_seen))
            self.assertTrue(any("batch-fix-dates 10" in c for c in cmds_seen))
            self.assertTrue(any("batch-sha256 10" in c for c in cmds_seen))

            # Single-item ERR during batch-sha256 MUST mark ONLY that item mismatched (targeted re-push), not abort all!
            def fake_run_one_err(args, timeout=30, serial=None, redact_on_error=False, stdin_text=None):
                if args[:2] == ["shell", "-T"] and len(args) >= 3 and "batch-sha256" in args[2]:
                    return subprocess.CompletedProcess(args, 0, stdout=f"OK\ta.jpg\t{h1}\nERR\tb.jpg\tFileNotFoundException\n", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch.object(adb, "_run", side_effect=fake_run_one_err), \
                 patch.object(adb, "_mediastore_list_published_map", return_value={
                     "a.jpg": ("content://media/external/images/media", "101"),
                     "b.jpg": ("content://media/external/images/media", "102"),
                 }):
                mismatched_one = adb.verify_pushed_hashes(
                    "S1", acc.device_sync_dir, {"a.jpg": h1, "b.jpg": h2}, android_user_id=10
                )
            self.assertEqual(mismatched_one, ["b.jpg"])

    def test_self_healing_watchdogs_poison_pill_empty_stuck_and_stalled_photos_kick(self) -> None:
        """Production self-healing: poison-pill push isolation, empty stuck cleanup, ADB heal, and Photos restart."""
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            cfg = replace(_make_test_config(root, (acc,)), test_limit=0, max_stuck_freeup_attempts=6)
            disp = Dispatcher(cfg)

            # 1) ADB offline streak >= 3 triggers self_heal_adb_connection
            with patch.object(disp.adb, "find_target_device", return_value=(None, "offline", "offline")), \
                 patch.object(disp.adb, "self_heal_adb_connection") as mock_heal:
                disp._step()
                disp._step()
                self.assertEqual(mock_heal.call_count, 0)
                disp._step()
                self.assertEqual(mock_heal.call_count, 1)

            # 2) Single bad file failing ONCE during push is isolated IMMEDIATELY; good file succeeds in the SAME tick!
            disp.db.upsert_discovered("alice", "2026/good.jpg", "photo", 10, 1730000001.0)
            disp.db.upsert_discovered("alice", "2026/bad.jpg", "photo", 10, 1730000002.0)
            disp.db.upsert_discovered("alice", "2026/bad_sha.jpg", "photo", 10, 1730000003.0)
            disp.db.commit()
            rows = disp.db.conn.execute("SELECT id, rel_path FROM items ORDER BY id").fetchall()
            id_good, id_bad, id_bad_sha = rows[0]["id"], rows[1]["id"], rows[2]["id"]
            disp.db.create_batch("alice-BP", "alice")
            disp.db.mark_item_staged(id_good, "alice-BP", "good.jpg", 10)
            disp.db.mark_item_staged(id_bad, "alice-BP", "bad.jpg", 10)
            disp.db.mark_item_staged(id_bad_sha, "alice-BP", "bad_sha.jpg", 10)
            disp.db.update_batch("alice-BP", status="staged", item_count=3, total_bytes=30)
            (acc.staging_dir / "good.jpg").write_bytes(b"0123456789")
            (acc.staging_dir / "bad.jpg").write_bytes(b"abcdefghij")
            (acc.staging_dir / "bad_sha.jpg").write_bytes(b"klmnopqrst")

            # Single call: bad.jpg fails push once -> isolated immediately; bad_sha.jpg fails SHA-256 retry -> isolated immediately;
            # good.jpg transitions cleanly to on_device in ONE single tick with ZERO blocking!
            with patch.object(disp.adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(disp.adb, "list_device_sync_files", return_value=set()), \
                 patch.object(disp.adb, "push_files_batch", return_value=(["good.jpg", "bad_sha.jpg"], {"bad.jpg": "MediaStore rejected corrupt MIME"})), \
                 patch.object(disp.adb, "_shell", return_value=(1, "", "mock_repush_err")), \
                 patch.object(disp.adb, "verify_pushed_hashes", side_effect=[["bad_sha.jpg"], ["bad_sha.jpg"]]), \
                 patch.object(disp.adb, "delete_device_sync_files", return_value=(["bad_sha.jpg"], [])) as mock_del_bad, \
                 patch.object(disp.adb, "register_media_batch"), \
                 patch.object(disp.adb, "nudge_photos_foreground"), \
                 patch.object(disp.adb, "get_photos_tx_bytes", return_value=0):
                disp._push_batch_via_adb("S1", acc, disp.db.get_active_batch())

            st_bad = disp.db.conn.execute("SELECT status, error_msg FROM items WHERE id=?", (id_bad,)).fetchone()
            st_bad_sha = disp.db.conn.execute("SELECT status, error_msg FROM items WHERE id=?", (id_bad_sha,)).fetchone()
            st_good = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (id_good,)).fetchone()
            self.assertEqual(st_bad["status"], "failed")
            self.assertIn("adb_push_item_isolated", st_bad["error_msg"])
            self.assertEqual(st_bad_sha["status"], "failed")
            self.assertIn("sha256_mismatch_isolated", st_bad_sha["error_msg"])
            self.assertEqual(st_good["status"], "on_device")
            self.assertEqual(mock_del_bad.call_count, 1)

            # 3) Stalled Google Photos (nothing_to_free_up on attempt 1 with zero TX) calls restart_photos_and_rescan!
            disp.db.update_batch("alice-BP", pushed_at=time.time() - 3600, last_freeup_at=time.time() - 3600, freeup_attempts=0)
            disp._last_tx_sample_ts = time.time()
            dev_info = DeviceInfo(
                serial="S1", state="ready", model="Pixel XL", device="marlin", android_release="10",
                free_mb=12000, battery_level=100, battery_temp_c=24.0, plugged=True, wifi_connected=True, current_user_id=0,
            )
            with patch.object(disp.adb, "list_device_sync_files", return_value={"good.jpg"}), \
                 patch.object(disp.adb, "trigger_native_free_up_space", return_value={"outcome": "nothing_to_free_up", "detail": "stalled"}), \
                 patch.object(disp.adb, "restart_photos_and_rescan") as mock_kick:
                disp._monitor_on_device_batch("S1", dev_info, acc, disp.db.get_active_batch())
            self.assertEqual(mock_kick.call_count, 1)

            # 4) Failed sliding-window refill (5 times) MUST requeue ONLY staged refill items and leave on_device pool intact!
            disp.db.upsert_discovered("alice", "2026/refill_fail.jpg", "photo", 10, 1730000099.0)
            disp.db.commit()
            id_rf = disp.db.conn.execute("SELECT id FROM items WHERE rel_path='2026/refill_fail.jpg'").fetchone()["id"]
            disp.db.mark_item_staged(id_rf, "alice-BP", "refill_fail.jpg", 10)
            (acc.staging_dir / "refill_fail.jpg").write_bytes(b"1234567890")
            with patch.object(disp.adb, "ensure_profile_active", return_value=(True, "ok")), \
                 patch.object(disp.adb, "list_device_sync_files", return_value={"good.jpg"}), \
                 patch.object(disp.adb, "push_file", side_effect=RuntimeError("device offline")):
                for _ in range(5):
                    disp._push_batch_via_adb("S1", acc, disp.db.get_active_batch(), is_refill=True)
            # Refill staged item must be back to pending (no infinite refill loop), while good.jpg stays on_device!
            st_rf = disp.db.conn.execute("SELECT status, batch_id FROM items WHERE id=?", (id_rf,)).fetchone()
            st_gd = disp.db.conn.execute("SELECT status FROM items WHERE id=?", (id_good,)).fetchone()
            self.assertEqual(st_rf["status"], "pending")
            self.assertIsNone(st_rf["batch_id"])
            self.assertEqual(st_gd["status"], "on_device")
            self.assertEqual(len(disp.db.get_batch_items("alice-BP", statuses=("staged",))), 0)
            disp.db.close()

    def test_skippable_tiny_video_is_silently_ignored_not_failed_and_not_requeued(self) -> None:
        from app.muxer_wrap import SkippableMediaError

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            acc.source_root.mkdir(parents=True, exist_ok=True)
            acc.staging_dir.mkdir(parents=True, exist_ok=True)
            (acc.source_root / "2026").mkdir(parents=True, exist_ok=True)
            (acc.source_root / "2026/tiny.mov").write_bytes(b"tiny")
            (acc.source_root / "2026/good.jpg").write_bytes(b"good-photo-bytes")

            cfg = _make_test_config(root, (acc,))
            disp = Dispatcher(cfg)
            disp.db.upsert_discovered("alice", "2026/tiny.mov", "video", 4, 1730000002.0)
            disp.db.upsert_discovered("alice", "2026/good.jpg", "photo", 16, 1730000001.0)
            disp.db.commit()

            def fake_stage_item(**kwargs):
                if kwargs["rel_path"].endswith("tiny.mov"):
                    raise SkippableMediaError("Video duration 0.12s < 0.30s; Google Photos cannot back up sub-300ms clips")
                tmp = acc.staging_dir / ".good.jpg.1.tmp"
                tmp.write_bytes(b"good-photo-bytes")
                return ("good.jpg", 16, {"tmp_path": str(tmp)})

            class FakeET:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            with patch("app.dispatcher.stage_item", side_effect=fake_stage_item), \
                 patch("app.dispatcher.exiftool.ExifToolHelper", return_value=FakeET()), \
                 patch.object(disp.notifier, "send") as mock_notify:
                bid = disp.prepare_batch(acc, max_bytes=1024 * 1024, max_files=10)

            self.assertIsNotNone(bid)
            self.assertEqual(mock_notify.call_count, 0)
            tiny_row = disp.db.conn.execute("SELECT status, batch_id FROM items WHERE rel_path='2026/tiny.mov'").fetchone()
            self.assertEqual(tiny_row["status"], "skipped_ignored")
            self.assertIsNone(tiny_row["batch_id"])
            self.assertEqual(disp.db.get_failed_items("alice"), [])
            # Unchanged re-discovery (even with mtime drift) MUST NOT re-queue the ignored clip
            res_same = disp.db.upsert_discovered("alice", "2026/tiny.mov", "video", 4, 1730099999.0)
            self.assertEqual(res_same, "unchanged")
            self.assertEqual(disp.db.retry_failed("alice"), 0)
            # Only if the file genuinely changes size does it re-queue
            res_changed = disp.db.upsert_discovered("alice", "2026/tiny.mov", "video", 4096, 1730099999.0)
            self.assertEqual(res_changed, "requeued")
            disp.db.close()

    def test_recent_30d_nas_deletion_sync_strict_bounds_and_safety_guards(self) -> None:
        from app.cloud_sync import find_recent_nas_deleted_items

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = _make_account(root, "alice", uid=0, transport="adb")
            src_dir = acc.source_root / "MobileBackup" / "iPhone" / "2026" / "12"
            src_dir.mkdir(parents=True, exist_ok=True)
            acc_cfg = AccountProfile(
                name=acc.name,
                enabled=True,
                source_root=acc.source_root,
                source_subdirs=("MobileBackup",),
                staging_dir=acc.staging_dir,
                android_user_id=0,
                profile_kind="primary",
                profile_label="Owner",
                pin_env="",
                transport="adb",
                device_sync_dir=acc.device_sync_dir,
                google_email="alice@example.com",
            )
            cfg = _make_test_config(root, (acc_cfg,))
            db = ProgressDB(cfg.db_path)
            now = 1798600000.0
            recent_ts = now - 5 * 86400.0
            old_ts = now - 45 * 86400.0

            # Keep 1 healthy existing file on NAS so mount health check passes
            keep_file = src_dir / "IMG_KEEP.JPG"
            keep_file.write_bytes(b"keep-bytes")
            # Live Photo with HEIC deleted but paired MOV STILL on NAS -> MUST fail closed (NOT deleted)
            partial_mov = src_dir / "IMG_PARTIAL.MOV"
            partial_mov.write_bytes(b"mov-still-here")

            def _ins(rel: str, itype: str, st: str, mtime: float, upd: float, out_name: str | None, pv_rel: str | None = None) -> int:
                db.conn.execute(
                    "INSERT INTO items(account, rel_path, item_type, has_motion, size, mtime, paired_video_rel, paired_video_size, "
                    "status, output_name, output_size, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("alice", rel, itype, 1 if itype == "live_photo" else 0, 1024, mtime, pv_rel, 2048 if pv_rel else 0, st, out_name, 1024, upd, upd),
                )
                return int(db.conn.execute("SELECT last_insert_rowid()").fetchone()[0])

            _ins("MobileBackup/iPhone/2026/12/IMG_KEEP.JPG", "photo", "backed_up", recent_ts, recent_ts, "iPhone_2026_12_IMG_KEEP_1111111111111111.jpg")
            id_gone = _ins("MobileBackup/iPhone/2026/12/Screenshot_TEMP.PNG", "photo", "backed_up", recent_ts, recent_ts, "iPhone_2026_12_Screenshot_TEMP_2222222222222222.png")
            # Old photo (>30d mtime) uploaded today -> MUST be excluded!
            _ins("MobileBackup/iPhone/2026/12/IMG_OLD_CAPTURE.JPG", "photo", "backed_up", old_ts, recent_ts, "iPhone_2026_12_IMG_OLD_CAPTURE_3333333333333333.jpg")
            # Recent photo uploaded >30d ago -> MUST be excluded!
            _ins("MobileBackup/iPhone/2026/12/IMG_OLD_UPLOAD.JPG", "photo", "backed_up", recent_ts, old_ts, "iPhone_2026_12_IMG_OLD_UPLOAD_4444444444444444.jpg")
            # skipped_cloud (not uploaded by us) -> MUST be excluded!
            _ins("MobileBackup/iPhone/2026/12/IMG_SKIP_CLOUD.JPG", "photo", "skipped_cloud", recent_ts, recent_ts, "iPhone_2026_12_IMG_SKIP_CLOUD_5555555555555555.jpg")
            # Live Photo with paired MOV still present -> MUST be excluded!
            _ins(
                "MobileBackup/iPhone/2026/12/IMG_PARTIAL.HEIC",
                "live_photo",
                "backed_up",
                recent_ts,
                recent_ts,
                "iPhone_2026_12_IMG_PARTIAL_6666666666666666.heic",
                pv_rel="MobileBackup/iPhone/2026/12/IMG_PARTIAL.MOV",
            )
            db.commit()

            det = find_recent_nas_deleted_items(cfg, db, acc_cfg, window_days=30, now=now)
            self.assertTrue(det["ok"], det)
            self.assertEqual([c["item_id"] for c in det["candidates"]], [id_gone])

            # Deleting the paired MOV too now makes the Live Photo eligible
            partial_mov.unlink()
            det2 = find_recent_nas_deleted_items(cfg, db, acc_cfg, window_days=30, now=now)
            self.assertTrue(det2["ok"])
            self.assertEqual(len(det2["candidates"]), 2)

            # Circuit breaker: >=20 recent items with >50% vanished simultaneously MUST fail closed!
            for idx in range(22):
                _ins(
                    f"MobileBackup/iPhone/2026/12/IMG_MASS_{idx:02d}.JPG",
                    "photo",
                    "backed_up",
                    recent_ts,
                    recent_ts,
                    f"iPhone_2026_12_IMG_MASS_{idx:02d}_{idx:016x}.jpg",
                )
            db.commit()
            det_cb = find_recent_nas_deleted_items(cfg, db, acc_cfg, window_days=30, now=now)
            self.assertFalse(det_cb["ok"])
            self.assertIn("circuit_breaker_too_many_missing", det_cb["error"])
            self.assertEqual(det_cb["candidates"], [])

            # Unmounted / empty source dir MUST fail closed!
            keep_file.unlink()
            det_unmount = find_recent_nas_deleted_items(cfg, db, acc_cfg, window_days=30, now=now)
            self.assertFalse(det_unmount["ok"])
            db.close()

    def test_nas_deletion_sync_api_plan_ack_restore_and_requeue_on_nas_return(self) -> None:
        from dataclasses import replace
        import threading
        import urllib.request
        from app.api_server import create_api_server

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acc = AccountProfile(
                name="alice",
                enabled=True,
                source_root=root / "src" / "alice",
                source_subdirs=("MobileBackup",),
                staging_dir=root / "staging" / "alice",
                android_user_id=0,
                profile_kind="primary",
                profile_label="Owner",
                pin_env="",
                transport="adb",
                device_sync_dir="/sdcard/DCIM/PixelSync_alice",
                google_email="alice@example.com",
            )
            src_dir = acc.source_root / "MobileBackup" / "Screenshots"
            src_dir.mkdir(parents=True, exist_ok=True)
            (src_dir / "keep.jpg").write_bytes(b"still-here")

            cfg = replace(_make_test_config(root, (acc,)), api_enabled=True, api_host="127.0.0.1", api_port=0, api_token="tok-del", api_lan_only=True)
            db = ProgressDB(cfg.db_path)
            now = time.time()
            recent_ts = now - 2 * 86400.0

            def _ins(rel: str, out_name: str, sz: int = 2048) -> int:
                db.conn.execute(
                    "INSERT INTO items(account, rel_path, item_type, has_motion, size, mtime, status, output_name, output_size, created_at, updated_at) "
                    "VALUES('alice', ?, 'photo', 0, ?, ?, 'backed_up', ?, ?, ?, ?)",
                    (rel, sz, recent_ts, out_name, sz, recent_ts, recent_ts),
                )
                return int(db.conn.execute("SELECT last_insert_rowid()").fetchone()[0])

            _ins("MobileBackup/Screenshots/keep.jpg", "Screenshots_keep_0000000000000001.jpg")
            id_match = _ins("MobileBackup/Screenshots/tmp1.png", "Screenshots_tmp1_aaaa1111bbbb2222.png")
            id_paid = _ins("MobileBackup/Screenshots/paid.png", "Screenshots_paid_cccc3333dddd4444.png")
            id_dk_col = _ins("MobileBackup/Screenshots/col.png", "Screenshots_col_eeee5555ffff6666.png")
            id_gone = _ins("MobileBackup/Screenshots/already_gone.png", "Screenshots_already_gone_7777888899990000.png")
            db.commit()
            db.close()

            server = create_api_server(cfg)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                def req(method: str, path: str, body: dict | None = None):
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    headers = {"Authorization": "Bearer tok-del"}
                    if data is not None:
                        headers["Content-Type"] = "application/json"
                    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                # 1) /api/v1/status reports 4 recent NAS-deleted candidates
                code, st = req("GET", "/api/v1/status?with_device=0")
                self.assertEqual(code, 200)
                self.assertEqual(st["accounts"][0]["nas_deleted_pending_count"], 4)

                # 2) /api/v1/nas-deletions-candidates lists all 4 live
                code, cands = req("POST", "/api/v1/nas-deletions-candidates", {"account": "alice", "google_email": "alice@example.com"})
                self.assertEqual(code, 200)
                self.assertEqual(len(cands["candidates"]), 4)

                # 3) /api/v1/plan-nas-deletions enforces exact output_name + takesUpSpace=False + isOwned=True + dedupKey disjointness!
                slice_items = [
                    # Exact pixel-uploaded match -> SHOULD TRASH
                    {"mediaKey": "mk_ok", "dedupKey": "dk_ok=", "fileName": "Screenshots_tmp1_aaaa1111bbbb2222.png", "timestamp": int(recent_ts * 1000), "size": 2048, "takesUpSpace": False, "isOwned": True},
                    # Paid copy (takesUpSpace=True) -> MUST NOT TRASH
                    {"mediaKey": "mk_paid", "dedupKey": "dk_paid=", "fileName": "Screenshots_paid_cccc3333dddd4444.png", "timestamp": int(recent_ts * 1000), "size": 2048, "takesUpSpace": True, "isOwned": True},
                    # DedupKey collision with a non-owned partner-shared item -> MUST NOT TRASH!
                    {"mediaKey": "mk_col", "dedupKey": "dk_shared=", "fileName": "Screenshots_col_eeee5555ffff6666.png", "timestamp": int(recent_ts * 1000), "size": 2048, "takesUpSpace": False, "isOwned": True},
                    {"mediaKey": "mk_partner", "dedupKey": "dk_shared", "fileName": "partner.png", "timestamp": int(recent_ts * 1000), "size": 2048, "takesUpSpace": False, "isOwned": False},
                ]
                code, plan_resp = req(
                    "POST",
                    "/api/v1/plan-nas-deletions",
                    {
                        "account": "alice",
                        "google_email": "alice@example.com",
                        "items": slice_items,
                        "slice_complete_until_ms": (now - 35 * 86400.0) * 1000.0,
                    },
                )
                self.assertEqual(code, 200)
                plan = plan_resp["plan"]
                self.assertEqual(plan["plan_kind"], "nas_deletions")
                self.assertEqual(plan["trash_media_keys"], ["mk_ok"])
                self.assertEqual(plan["ack_item_ids"], [id_match])
                self.assertEqual(plan["already_gone_item_ids"], [id_gone])
                self.assertEqual(plan["summary"]["skipped_dedup_collision"], 1)

                # 4) Ack trashed + already_gone items -> pending count drops from 4 to 2
                code, ack_resp = req(
                    "POST",
                    "/api/v1/nas-deletions-ack",
                    {"account": "alice", "google_email": "alice@example.com", "item_ids": [id_match, id_gone]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(ack_resp["acked"], 2)
                _, st2 = req("GET", "/api/v1/status?with_device=0")
                self.assertEqual(st2["accounts"][0]["nas_deleted_pending_count"], 2)

                # 5) Undo / restore reverts id_match from nas_deleted_trashed back to backed_up
                code, rest_resp = req(
                    "POST",
                    "/api/v1/nas-deletions-restore",
                    {"account": "alice", "google_email": "alice@example.com", "item_ids": [id_match]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(rest_resp["restored"], 1)
                _, st3 = req("GET", "/api/v1/status?with_device=0")
                self.assertEqual(st3["accounts"][0]["nas_deleted_pending_count"], 3)

                # 6) If a nas_deleted_trashed file is later restored onto NAS (e.g. from #recycle), upsert_discovered re-queues it!
                db2 = ProgressDB(cfg.db_path)
                res_re = db2.upsert_discovered("alice", "MobileBackup/Screenshots/already_gone.png", "photo", 2048, recent_ts)
                self.assertEqual(res_re, "requeued")
                row_re = db2.conn.execute("SELECT status FROM items WHERE id=?", (id_gone,)).fetchone()
                self.assertEqual(row_re["status"], "pending")
                db2.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
