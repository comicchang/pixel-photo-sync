from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import exiftool

from app.adb_ctrl import AdbController
from app.cloud_sync import (
    find_recent_nas_deleted_items,
    import_cloud_inventory,
    plan_cloud_cleanup,
    plan_quota_reclaim,
    requeue_quota_reclaim_items,
)
from app.config import Config
from app.db import ProgressDB
from app.muxer_wrap import stage_item
from app.scanner import scan_account, scan_all_accounts


def _fmt_size(n: int) -> str:
    gb = n / (1024**3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    return f"{n / (1024**2):.1f} MB"


def cmd_status(cfg: Config, db: ProgressDB) -> None:
    print("=== Pixel Photo Sync (Multi-Account / Multi-Profile) ===")
    print(f"Global paused  : {db.is_paused()}")
    print(f"Test limit     : {cfg.test_limit} (per account)")
    turn_acc = db.get_kv("turn_account", "") or "(none)"
    turn_start = float(db.get_kv("turn_started_at", "0") or 0.0)
    turn_elapsed = f"{(time.time() - turn_start) / 3600.0:.1f}h" if turn_start > 0 and turn_acc != "(none)" else "-"
    turn_cap = f"{cfg.account_turn_hours:.1f}h" if cfg.account_turn_hours > 0 else "until-empty"
    print(
        f"Pool / Turn    : target={_fmt_size(cfg.batch_max_bytes)} (refill>={_fmt_size(cfg.pool_refill_min_bytes)}) | "
        f"turn={turn_acc} ({turn_elapsed}/{turn_cap}) | last={db.get_kv('last_served_account', '(none)')}"
    )

    for acc in cfg.accounts:
        s = db.get_account_summary(acc.name)
        pin_set = "YES" if acc.get_pin() else "NO"
        print(
            f"\n--- Account: {acc.name} "
            f"[enabled={acc.enabled} paused={s['paused']} user={acc.android_user_id}({acc.profile_kind}) "
            f"transport={acc.transport} pin={pin_set}] ---"
        )
        print(f"  Source       : {acc.source_root} ({', '.join(acc.source_subdirs) or '*'})")
        print(f"  Last scan    : {s['last_scan_at'] or 'never'} | test_completed={s['test_completed']} | has_motion={s['has_motion_count']}")
        for st in ("pending", "staged", "on_device", "backed_up", "skipped_cloud", "failed", "missing"):
            info = s["by_status"].get(st, {"count": 0, "src_bytes": 0})
            if st == "missing" and info["count"] == 0:
                continue
            print(f"  {st:<13}: {info['count']:>6}  (src {_fmt_size(info['src_bytes'])})")
        type_str = ", ".join(f"{k}={v}" for k, v in sorted(s["by_type"].items()))
        print(f"  Types        : {type_str or '(none)'}")
        staged_count = 0
        staged_bytes = 0
        if acc.staging_dir.exists():
            for p in acc.staging_dir.iterdir():
                if p.name.startswith("."):
                    continue
                try:
                    if p.is_file():
                        staged_bytes += p.stat().st_size
                        staged_count += 1
                except OSError:
                    continue
        print(f"  Staging      : {staged_count} file(s), {_fmt_size(staged_bytes)}")
        nas_del = find_recent_nas_deleted_items(cfg, db, acc)
        if nas_del.get("ok") and nas_del.get("candidates"):
            print(
                f"  NAS-del({nas_del['window_days']}d) : {len(nas_del['candidates']):>6}  "
                f"({_fmt_size(int(nas_del['total_bytes']))}) [waiting userscript sync]"
            )

    active = db.get_active_batch()
    print("\n--- Active Batch ---")
    if active:
        print(
            f"  [{active['account']}] {active['batch_id']} status={active['status']} "
            f"items={active['item_count']} size={_fmt_size(int(active['total_bytes'] or 0))} "
            f"freeup_attempts={active['freeup_attempts']} note={active['note']}"
        )
    else:
        print("  (none)")

    adb = AdbController(cfg)
    serial, state, detail = adb.find_target_device()
    print(f"\n--- Pixel 1 USB-ADB ({cfg.adb_server_socket or 'local USB'}) ---")
    print(f"  State  : {state} ({detail})")
    if state == "ready" and serial:
        di = adb.get_device_info(serial)
        print(
            f"  Device : {di.model} ({di.device}, Android {di.android_release}) | "
            f"CurUser: {di.current_user_id} | Free: {di.free_mb} MB | "
            f"Bat: {di.battery_level}% ({di.battery_temp_c:.1f}C) | Wi-Fi: {di.wifi_connected}"
        )


def _assert_not_inside_sources(cfg: Config, out_dir: Path, block_work_dir: bool = False) -> None:
    resolved_out = out_dir.resolve()
    protected: list[tuple[str, Path]] = [("staging_root", cfg.staging_root.resolve())]
    if block_work_dir:
        protected.append(("work_dir", cfg.work_dir.resolve()))
    for acc in cfg.accounts:
        protected.append((f"source_root({acc.name})", acc.source_root.resolve()))
        protected.append((f"staging_dir({acc.name})", acc.staging_dir.resolve()))
    for label, root in protected:
        if resolved_out == root or resolved_out.is_relative_to(root):
            raise ValueError(f"Refusing --out-dir inside protected {label}: {resolved_out}")


def _positive_int(val: str) -> int:
    n = int(val)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def cmd_test_mux(cfg: Config, db: ProgressDB, account_name: str, limit: int, out_dir: str) -> None:
    acc = cfg.get_account(account_name)
    target = Path(out_dir)
    _assert_not_inside_sources(cfg, target, block_work_dir=False)
    if db.count_pending(acc.name) == 0:
        print(f"No pending rows for {acc.name}, scanning first...")
        scan_res = scan_account(cfg, acc, db)
        if not scan_res.get("ok", False):
            print(f"Scan failed for {acc.name}: {scan_res.get('errors')}", file=sys.stderr)
            sys.exit(1)
    rows = db.select_pending_items(
        account=acc.name,
        max_bytes=200 * 1024 * 1024,
        max_files=limit,
        curated_test_limit=limit,
    )
    if not rows:
        print(f"No pending items found for {acc.name}.")
        return
    target.mkdir(parents=True, exist_ok=True)
    results = []
    with exiftool.ExifToolHelper() as et:
        for r in rows:
            fname, fsize, meta = stage_item(
                et=et,
                source_root=acc.source_root,
                work_dir=cfg.work_dir,
                staging_dir=target,
                item_type=r["item_type"],
                rel_path=r["rel_path"],
                paired_video_rel=r["paired_video_rel"],
            )
            results.append(
                {
                    "account": acc.name,
                    "type": r["item_type"],
                    "source": r["rel_path"],
                    "paired_video": r["paired_video_rel"],
                    "output": str(target / fname),
                    "output_size": fsize,
                    "verify": meta,
                }
            )
    print(json.dumps(results, indent=2, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(prog="pixel-sync", description="Manage multi-account Pixel 1 Photo Backup pipeline")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="Show per-account progress, staging and Pixel 1 USB-ADB status")
    sub.add_parser("inspect-profiles", help="Inspect Android users / Work Profiles & storage permissions on connected Pixel 1")

    p_scan = sub.add_parser("scan", help="Scan sources immediately")
    p_scan.add_argument("--account", default=None)
    p_scan.add_argument("--force", action="store_true", help="Re-probe all directories with ExifTool")

    p_fail = sub.add_parser("failed", help="List failed/missing items")
    p_fail.add_argument("--account", default=None)
    p_fail.add_argument("--limit", type=_positive_int, default=50)

    p_retry = sub.add_parser("retry-failed", help="Reset failed items to pending (excludes missing source files)")
    p_retry.add_argument("--account", default=None)

    p_pause = sub.add_parser("pause", help="Pause globally or for a single account")
    p_pause.add_argument("--account", default=None)

    p_resume = sub.add_parser("resume", help="Resume globally or for a single account")
    p_resume.add_argument("--account", default=None)

    p_fu = sub.add_parser("freeup-now", help="Switch to account profile and trigger native Free up space immediately")
    p_fu.add_argument("--account", required=True)
    p_fu.add_argument("--force", action="store_true", help="Run even if an active batch is currently preparing/pushing")

    p_ab = sub.add_parser("abandon-batch", help="Safely abandon a stuck/blocked active batch and return non-backed-up items to pending")
    p_ab.add_argument("--batch-id", required=True)
    p_ab.add_argument("--reason", default="manual_abandon")

    p_rt = sub.add_parser("reset-test", help="Reset test_completed flag for an account")
    p_rt.add_argument("--account", required=True)

    p_tm = sub.add_parser("test-mux", help="Dry-run MotionPhoto2 mux & XMP verification on real NAS samples")
    p_tm.add_argument("--account", required=True)
    p_tm.add_argument("--limit", type=_positive_int, default=5)
    p_tm.add_argument("--out-dir", default="/work/verify_samples")

    p_ic = sub.add_parser("import-cloud", help="Import Google Photos cloud inventory JSON to auto-skip already backed-up items")
    p_ic.add_argument("--account", required=True)
    p_ic.add_argument("--file", required=True)
    p_ic.add_argument("--skip-quota-consuming", action="store_true")
    p_ic.add_argument("--apply", action="store_true")

    p_us = sub.add_parser("unskip-cloud", help="Reset skipped_cloud items back to pending")
    p_us.add_argument("--account", default=None)

    p_pc = sub.add_parser("plan-cleanup", help="Generate safe cloud cleanup plan (replace static w/ Live + dedup -> 60-day Trash)")
    p_pc.add_argument("--account", required=True)
    p_pc.add_argument("--file", required=True)
    p_pc.add_argument("--out-dir", default="/data/cleanup")

    p_qr = sub.add_parser("plan-quota-reclaim", help="Generate NAS-verified Quota Reclaim plan (trash old quota copies -> re-upload via Pixel 1)")
    p_qr.add_argument("--account", required=True)
    p_qr.add_argument("--file", default=None)
    p_qr.add_argument("--out-dir", default="/data/cleanup")

    p_rq = sub.add_parser("requeue-quota", help="Requeue verified NAS items from latest quota reclaim plan back to pending")
    p_rq.add_argument("--account", required=True)
    p_rq.add_argument("--plan", default=None)

    p_nd = sub.add_parser("nas-deletions", help="List recent (<=30d) pixel-uploaded items deleted on NAS (read-only)")
    p_nd.add_argument("--account", required=True)
    p_nd.add_argument("--days", type=_positive_int, default=None)

    args = parser.parse_args()
    cfg = Config.from_env()
    db = ProgressDB(cfg.db_path)
    try:
        if args.cmd == "status":
            cmd_status(cfg, db)
        elif args.cmd == "inspect-profiles":
            adb = AdbController(cfg)
            serial, state, detail = adb.find_target_device()
            if state != "ready" or not serial:
                print(f"Device not ready: {state} ({detail})", file=sys.stderr)
                sys.exit(1)
            print(json.dumps(adb.inspect_profiles(serial), indent=2, ensure_ascii=False))
        elif args.cmd == "scan":
            if args.account:
                res = scan_account(cfg, cfg.get_account(args.account), db, force_rescan=args.force)
                print(json.dumps(res, indent=2))
                if not res.get("ok", False):
                    sys.exit(1)
            else:
                res = scan_all_accounts(cfg, db, force_rescan=args.force)
                print(json.dumps(res, indent=2))
                if any(not v.get("ok", False) for v in res.values()):
                    sys.exit(1)
        elif args.cmd == "failed":
            if args.account:
                cfg.get_account(args.account)
            rows = db.get_failed_items(account=args.account, limit=args.limit)
            if not rows:
                print("No failed items.")
            for r in rows:
                print(f"[{r['id']}] [{r['account']}] ({r['item_type']}, retries={r['retry_count']}) {r['rel_path']}\n    err: {r['error_msg']}")
        elif args.cmd == "retry-failed":
            if args.account:
                cfg.get_account(args.account)
            n = db.retry_failed(account=args.account)
            print(f"Reset {n} failed item(s) to pending.")
        elif args.cmd == "pause":
            if args.account:
                cfg.get_account(args.account)
            db.set_paused(True, account=args.account)
            print(f"Paused ({args.account or 'global'}).")
        elif args.cmd == "resume":
            if args.account:
                cfg.get_account(args.account)
            db.set_paused(False, account=args.account)
            if args.account:
                print(f"Resumed ({args.account}).")
            else:
                still_paused = [a.name for a in cfg.accounts if db.get_kv(f"{a.name}:paused", "0") == "1"]
                if still_paused:
                    print(f"Resumed (global). Note: per-account pause still active for {still_paused}; pass --account to resume them.")
                else:
                    print("Resumed (global).")
        elif args.cmd == "reset-test":
            cfg.get_account(args.account)
            db.set_kv(f"{args.account}:test_completed", "0")
            print(f"{args.account}:test_completed reset to 0.")
        elif args.cmd == "freeup-now":
            acc = cfg.get_account(args.account)
            if not acc.enabled and not args.force:
                print(f"Refusing freeup-now for disabled account {acc.name}. Pass --force to override.", file=sys.stderr)
                sys.exit(1)
            active = db.get_active_batch()
            if active and not args.force:
                print(
                    f"Refusing freeup-now for {acc.name}: active batch {active['batch_id']} belongs to {active['account']} (status={active['status']}). Pass --force to override.",
                    file=sys.stderr,
                )
                sys.exit(1)
            adb = AdbController(cfg)
            serial, state, detail = adb.find_target_device()
            if state != "ready" or not serial:
                print(f"Device not ready: {state} ({detail})", file=sys.stderr)
                sys.exit(1)
            print(json.dumps(adb.trigger_native_free_up_space(serial, acc), indent=2, ensure_ascii=False))
        elif args.cmd == "abandon-batch":
            res = db.abandon_batch(args.batch_id, reason=args.reason)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "test-mux":
            cmd_test_mux(cfg, db, args.account, args.limit, args.out_dir)
        elif args.cmd == "import-cloud":
            acc = cfg.get_account(args.account)
            res = import_cloud_inventory(
                cfg=cfg,
                db=db,
                acc=acc,
                inventory_path=Path(args.file),
                skip_quota_consuming=args.skip_quota_consuming,
                apply=args.apply,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "unskip-cloud":
            if args.account:
                cfg.get_account(args.account)
            n = db.unskip_cloud(account=args.account)
            print(f"Reset {n} skipped_cloud item(s) back to pending.")
        elif args.cmd == "plan-cleanup":
            acc = cfg.get_account(args.account)
            out_path = Path(args.out_dir)
            _assert_not_inside_sources(cfg, out_path, block_work_dir=True)
            res = plan_cloud_cleanup(
                account_name=args.account,
                inventory_path=Path(args.file),
                out_dir=out_path,
                expected_email=acc.google_email,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "plan-quota-reclaim":
            acc = cfg.get_account(args.account)
            out_path = Path(args.out_dir)
            _assert_not_inside_sources(cfg, out_path, block_work_dir=True)
            inv_file = Path(args.file) if args.file else (cfg.data_dir / f"cloud_inventory_{acc.name}_latest.json")
            res = plan_quota_reclaim(
                cfg=cfg,
                db=db,
                acc=acc,
                inventory_path=inv_file,
                out_dir=out_path,
            )
            print(json.dumps({"plan_path": res["plan_path"], "latest_path": res["latest_path"], "summary": res["summary"]}, indent=2, ensure_ascii=False))
        elif args.cmd == "requeue-quota":
            acc = cfg.get_account(args.account)
            plan_file = Path(args.plan) if args.plan else (cfg.data_dir / "cleanup" / f"quota_reclaim_plan_{acc.name}_latest.json")
            plan_obj = json.loads(plan_file.read_text(encoding="utf-8"))
            if str(plan_obj.get("account") or "") != acc.name:
                raise ValueError(f"Plan account mismatch: {plan_obj.get('account')!r} != {acc.name!r}")
            res = requeue_quota_reclaim_items(db, acc, list(plan_obj.get("requeue_item_ids") or []))
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "nas-deletions":
            acc = cfg.get_account(args.account)
            res = find_recent_nas_deleted_items(cfg, db, acc, window_days=args.days)
            print(json.dumps(res, indent=2, ensure_ascii=False))
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)
    finally:
        db.close()


if __name__ == "__main__":
    main()
