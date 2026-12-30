from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

import exiftool

from app.config import AccountProfile, Config
from app.db import ProgressDB

log = logging.getLogger("scanner")

SKIP_DIRS = {
    "@eaDir",
    "#recycle",
    "#snapshot",
    "@Recently-Snapshot",
    ".SynologyWorkingDirectory",
    ".stfolder",
    ".stversions",
    ".sync",
    "@tmp",
    "lost+found",
}
SKIP_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}

LIVE_IMAGE_EXTS = {".heic", ".heif", ".jpg", ".jpeg"}
ALL_IMAGE_EXTS = LIVE_IMAGE_EXTS | {".png", ".gif", ".webp", ".dng"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".3gp"}
ALL_MEDIA_EXTS = ALL_IMAGE_EXTS | VIDEO_EXTS


def _extract_content_id(meta: dict[str, Any]) -> str:
    for key in (
        "MakerNotes:ContentIdentifier",
        "Apple:ContentIdentifier",
        "QuickTime:ContentIdentifier",
        "Keys:ContentIdentifier",
        "EXIF:ContentIdentifier",
        "ContentIdentifier",
        "MakerNotes:MediaGroupUUID",
        "QuickTime:MediaGroupUUID",
    ):
        val = meta.get(key)
        if val:
            return str(val).strip().upper()
    return ""


def _extract_duration(meta: dict[str, Any]) -> float:
    for key in ("QuickTime:Duration", "Composite:Duration", "Duration", "TrackDuration"):
        val = meta.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                pass
    return -1.0


def _is_already_motion_photo(meta: dict[str, Any]) -> bool:
    for key in (
        "XMP:MotionPhoto",
        "XMP-GCamera:MotionPhoto",
        "MotionPhoto",
        "XMP:MicroVideo",
        "XMP-GCamera:MicroVideo",
        "MicroVideo",
    ):
        val = meta.get(key)
        if str(val).strip() in ("1", "True", "true"):
            return True
    return False


def _load_known_signatures(
    db: ProgressDB, account: str
) -> tuple[dict[str, tuple[int, float]], dict[str, tuple[str, str]], dict[str, tuple[str, str]], set[str]]:
    known: dict[str, tuple[int, float]] = {}
    # paired_video_rel -> (image_rel_path, image_status)
    paired_videos: dict[str, tuple[str, str]] = {}
    # image_rel_path -> (paired_video_rel, image_status)
    img_to_paired_info: dict[str, tuple[str, str]] = {}
    in_flight_rels: set[str] = set()
    for row in db.conn.execute(
        "SELECT rel_path, size, mtime, paired_video_rel, paired_video_size, paired_video_mtime, status "
        "FROM items WHERE account = ?",
        (account,),
    ).fetchall():
        # Exclude 'missing' / 'nas_deleted_trashed' rows from `known` so if a deleted file is restored on NAS, scan re-queues it!
        if row["status"] not in ("missing", "nas_deleted_trashed"):
            known[row["rel_path"]] = (int(row["size"]), float(row["mtime"]))
        if row["status"] in ("staged", "on_device"):
            in_flight_rels.add(row["rel_path"])
        if row["paired_video_rel"]:
            paired_videos[row["paired_video_rel"]] = (row["rel_path"], row["status"])
            img_to_paired_info[row["rel_path"]] = (row["paired_video_rel"], row["status"])
            if row["status"] not in ("missing", "nas_deleted_trashed"):
                known[row["paired_video_rel"]] = (
                    int(row["paired_video_size"] or 0),
                    float(row["paired_video_mtime"] or 0.0),
                )
    return known, paired_videos, img_to_paired_info, in_flight_rels


def _batch_exif(et: exiftool.ExifToolHelper, paths: list[str]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """
    Use -fast (NOT -fast2, which skips Apple MakerNotes:ContentIdentifier and QuickTime:Duration!).
    Marks missing responses or ExifTool Error entries as failed (fail-closed).
    """
    result: dict[str, dict[str, Any]] = {}
    failed: set[str] = set()
    chunk_size = 80
    tags = [
        "ContentIdentifier",
        "MediaGroupUUID",
        "Duration",
        "MotionPhoto",
        "MicroVideo",
    ]
    for i in range(0, len(paths), chunk_size):
        chunk = paths[i : i + chunk_size]
        try:
            metas = et.get_tags(chunk, tags=tags, params=["-n", "-fast"])
            seen_in_chunk: set[str] = set()
            for m in metas:
                sf = m.get("SourceFile")
                if not sf:
                    continue
                seen_in_chunk.add(sf)
                if m.get("ExifTool:Error") or m.get("Error"):
                    failed.add(sf)
                else:
                    result[sf] = m
            for p in chunk:
                if p not in seen_in_chunk:
                    failed.add(p)
        except Exception as exc:
            log.warning(
                "Batch exiftool failed for chunk of %d files (%s); falling back individually",
                len(chunk),
                exc,
            )
            for p in chunk:
                try:
                    ms = et.get_tags([p], tags=tags, params=["-n", "-fast"])
                    if ms and not (ms[0].get("ExifTool:Error") or ms[0].get("Error")):
                        result[p] = ms[0]
                    else:
                        failed.add(p)
                except Exception as inner:
                    log.warning("Exiftool failed for %s: %s", p, inner)
                    failed.add(p)
    return result, failed


def scan_account(cfg: Config, acc: AccountProfile, db: ProgressDB, force_rescan: bool = False) -> dict[str, Any]:
    scan_errors: list[str] = []
    stats: dict[str, Any] = {
        "ok": True,
        "scanned_dirs": 0,
        "inserted": 0,
        "requeued": 0,
        "live_pairs": 0,
        "native_motion": 0,
        "skipped_unstable": 0,
        "exif_deferred": 0,
        "errors": [],
    }
    known, known_paired_videos, img_to_paired_info, in_flight_rels = _load_known_signatures(db, acc.name)

    def _dir_has_real_entry(path: Path) -> bool:
        with os.scandir(path) as it:
            for entry in it:
                if entry.name.startswith(".") or entry.name in SKIP_DIRS or entry.name in SKIP_FILES:
                    continue
                return True
        return False

    roots: list[Path] = []
    if acc.source_subdirs:
        for sub in acc.source_subdirs:
            p = acc.source_root / sub
            if p.is_dir():
                try:
                    if _dir_has_real_entry(p):
                        roots.append(p)
                        continue
                except OSError as exc:
                    scan_errors.append(f"scandir_failed:{p}:{exc}")
                    continue
                msg = f"source_subdir_empty:{p}"
                scan_errors.append(msg)
                log.error("[%s] Configured source_subdir is empty/unmounted: %s", acc.name, p)
            else:
                msg = f"source_subdir_missing:{p}"
                scan_errors.append(msg)
                log.error("[%s] Configured source_subdir not found: %s", acc.name, p)
    else:
        if acc.source_root.is_dir():
            try:
                if _dir_has_real_entry(acc.source_root):
                    roots.append(acc.source_root)
            except OSError as exc:
                scan_errors.append(f"scandir_failed:{acc.source_root}:{exc}")
        if not roots:
            scan_errors.append(f"source_root_empty_or_missing:{acc.source_root}")
            log.error("[%s] Source root empty or unmounted: %s", acc.name, acc.source_root)

    if not roots:
        stats["ok"] = False
        stats["errors"] = scan_errors[:20]
        log.error("[%s] No mounted non-empty source directories found under %s (NAS unmounted?); aborting scan without updating last_scan_at", acc.name, acc.source_root)
        return stats

    def _on_walk_error(exc: OSError) -> None:
        scan_errors.append(f"walk_error:{exc}")
        log.error("[%s] os.walk error: %s", acc.name, exc)

    media_seen = 0
    with exiftool.ExifToolHelper() as et:
        for scan_root in roots:
            for dirpath, dirnames, filenames in os.walk(scan_root, onerror=_on_walk_error):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
                stats["scanned_dirs"] += 1

                media_files: list[tuple[str, Path, os.stat_result]] = []
                stat_failed_rels: set[str] = set()
                zero_size_rels: set[str] = set()
                dir_has_new_or_changed = force_rescan

                for fname in sorted(filenames):
                    if fname in SKIP_FILES or fname.startswith("._") or fname.endswith((".tmp", ".part")):
                        continue
                    ext = Path(fname).suffix.lower()
                    if ext not in ALL_MEDIA_EXTS:
                        continue
                    fpath = Path(dirpath) / fname
                    rel = fpath.relative_to(acc.source_root).as_posix()
                    try:
                        st = fpath.stat()
                    except OSError as exc:
                        stat_failed_rels.add(rel)
                        scan_errors.append(f"stat_error:{fpath}:{exc}")
                        log.error("[%s] stat failed for %s: %s", acc.name, fpath, exc)
                        continue
                    if st.st_size <= 0:
                        zero_size_rels.add(rel)
                        continue
                    media_seen += 1
                    media_files.append((rel, fpath, st))
                    sig = known.get(rel)
                    if sig is None or sig[0] != st.st_size or abs(sig[1] - st.st_mtime) >= 1.5:
                        dir_has_new_or_changed = True

                dir_rels = {e[0] for e in media_files}
                unavailable_rels = stat_failed_rels | zero_size_rels
                # Detect vanished paired MOVs OR vanished paired still images (symmetric!)
                if not dir_has_new_or_changed:
                    for rel, _, _ in media_files:
                        pinfo = img_to_paired_info.get(rel)
                        if pinfo and pinfo[0] not in dir_rels and pinfo[0] not in unavailable_rels:
                            dir_has_new_or_changed = True
                            break
                        vinfo = known_paired_videos.get(rel)
                        if (
                            vinfo
                            and vinfo[1] not in ("backed_up", "skipped_cloud", "staged", "on_device")
                            and vinfo[0] not in dir_rels
                            and vinfo[0] not in unavailable_rels
                        ):
                            dir_has_new_or_changed = True
                            break

                if not media_files or not dir_has_new_or_changed:
                    continue

                images: list[tuple[str, Path, os.stat_result]] = []
                videos: list[tuple[str, Path, os.stat_result]] = []
                for entry in media_files:
                    ext = entry[1].suffix.lower()
                    if ext in ALL_IMAGE_EXTS:
                        images.append(entry)
                    elif ext in VIDEO_EXTS:
                        videos.append(entry)

                live_img_candidates = [e for e in images if e[1].suffix.lower() in LIVE_IMAGE_EXTS]
                mov_candidates = [e for e in videos if e[1].suffix.lower() == ".mov"]

                # Probe EXIF for: (a) Live Photo pairing when both live images & .mov exist,
                # and (b) detecting native Android Motion Photos (e.g. Xiaomi MVIMG_*.jpg / HEIC)
                exif_map: dict[str, dict[str, Any]] = {}
                exif_failed: set[str] = set()
                to_probe: list[str] = []
                if live_img_candidates and mov_candidates:
                    for _, fpath, _ in live_img_candidates:
                        to_probe.append(str(fpath))
                    for _, fpath, _ in mov_candidates:
                        to_probe.append(str(fpath))
                elif live_img_candidates:
                    # Probe new/changed JPEG/HEIC images for embedded MotionPhoto XMP (e.g., Xiaomi MotionPhoto)
                    for rel, fpath, st in live_img_candidates:
                        sig = known.get(rel)
                        if force_rescan or sig is None or sig[0] != st.st_size or abs(sig[1] - st.st_mtime) >= 1.5:
                            to_probe.append(str(fpath))

                if to_probe:
                    to_probe = list(dict.fromkeys(to_probe))
                    exif_map, exif_failed = _batch_exif(et, to_probe)
                probed_set = set(to_probe)

                paired_mov_rels: set[str] = set()
                deferred_img_stems: set[str] = set()
                deferred_mov_rels: set[str] = set()
                mov_by_stem_map = {e[1].stem.lower(): e for e in mov_candidates}
                mov_by_cid: dict[str, list[tuple[str, Path, os.stat_result]]] = {}
                for e in mov_candidates:
                    cid = _extract_content_id(exif_map.get(str(e[1]), {}))
                    if cid:
                        mov_by_cid.setdefault(cid, []).append(e)

                def _is_unstable(mtime: float) -> bool:
                    # Use live clock; treat any future mtime or recently written file as unstable (fail-closed)
                    age = time.time() - mtime
                    return age < cfg.stability_seconds

                for img_rel, img_path, img_st in images:
                    sig = known.get(img_rel)
                    img_unchanged = (
                        sig is not None
                        and sig[0] == img_st.st_size
                        and abs(sig[1] - img_st.st_mtime) < 1.5
                    )
                    pinfo = img_to_paired_info.get(img_rel)
                    expected_mov = pinfo[0] if pinfo else None
                    prev_img_status = pinfo[1] if pinfo else ""
                    if img_rel in in_flight_rels:
                        # Active staged/on_device image: defer cleanly without calling upsert or splitting MOV!
                        if expected_mov:
                            deferred_mov_rels.add(expected_mov)
                        same_stem_mov = mov_by_stem_map.get(img_path.stem.lower())
                        if same_stem_mov:
                            deferred_mov_rels.add(same_stem_mov[0])
                        continue
                    if expected_mov and expected_mov in unavailable_rels:
                        # Transient stat() failure or 0-byte writing MOV: defer whole pair, NEVER degrade to static photo!
                        deferred_mov_rels.add(expected_mov)
                        continue
                    if str(img_path) in exif_failed:
                        # Defer unconditionally on transient exiftool error AND record scan error (fail-closed!)
                        stats["exif_deferred"] += 1
                        deferred_img_stems.add(img_path.stem.lower())
                        if expected_mov:
                            deferred_mov_rels.add(expected_mov)
                        scan_errors.append(f"exif_failed:{img_rel}")
                        continue
                    paired_mov_vanished = bool(expected_mov and expected_mov not in dir_rels)
                    # CRITICAL: Never call upsert with has_motion=False for an unchanged, unprobed image
                    # (unless its previously paired MOV vanished from disk, which must degrade cleanly to photo!)
                    if str(img_path) not in probed_set and not mov_candidates and img_unchanged and not paired_mov_vanished and not force_rescan:
                        continue
                    img_meta = exif_map.get(str(img_path), {})
                    img_cid = _extract_content_id(img_meta)
                    already_mp = _is_already_motion_photo(img_meta)

                    matched_mov: tuple[str, Path, os.stat_result] | None = None
                    if not already_mp and img_path.suffix.lower() in LIVE_IMAGE_EXTS:
                        cand = mov_by_stem_map.get(img_path.stem.lower())
                        if cand is not None and cand[0] not in paired_mov_rels:
                            if str(cand[1]) in exif_failed:
                                stats["exif_deferred"] += 1
                                deferred_img_stems.add(img_path.stem.lower())
                                deferred_mov_rels.add(cand[0])
                                scan_errors.append(f"exif_failed:paired_video:{cand[0]}")
                                continue
                            mov_meta = exif_map.get(str(cand[1]), {})
                            mov_cid = _extract_content_id(mov_meta)
                            mov_dur = _extract_duration(mov_meta)
                            if img_cid and mov_cid:
                                if img_cid == mov_cid:
                                    matched_mov = cand
                            elif not img_cid and not mov_cid:
                                # Strict fallback ONLY when neither file carries ContentIdentifier:
                                # require valid positive short duration <= 8s, < 30MB, and close mtime
                                if 0 < mov_dur <= 8.0 and cand[2].st_size < 30 * 1024 * 1024 and abs(img_st.st_mtime - cand[2].st_mtime) <= 10.0:
                                    matched_mov = cand

                        if matched_mov is None and img_cid and img_cid in mov_by_cid:
                            for cand in mov_by_cid[img_cid]:
                                if cand[0] not in paired_mov_rels:
                                    matched_mov = cand
                                    break

                    if matched_mov is not None:
                        mov_rel, _, mov_st = matched_mov
                        # If the MOV is already in-flight as a standalone video in an active batch, defer pairing until next scan
                        if mov_rel in in_flight_rels:
                            deferred_mov_rels.add(mov_rel)
                            continue
                        paired_mov_rels.add(mov_rel)
                        if _is_unstable(img_st.st_mtime) or _is_unstable(mov_st.st_mtime):
                            stats["skipped_unstable"] += 1
                            continue
                        act = db.upsert_discovered(
                            account=acc.name,
                            rel_path=img_rel,
                            item_type="live_photo",
                            has_motion=True,
                            size=img_st.st_size,
                            mtime=img_st.st_mtime,
                            paired_video_rel=mov_rel,
                            paired_video_size=mov_st.st_size,
                            paired_video_mtime=mov_st.st_mtime,
                        )
                        if act in ("inserted", "requeued"):
                            db.remove_orphan_paired_video(acc.name, mov_rel)
                            stats[act] += 1
                            stats["live_pairs"] += 1
                    else:
                        if expected_mov and expected_mov in dir_rels:
                            # Paired MOV is STILL on disk; never downgrade existing live_photo to static photo!
                            deferred_mov_rels.add(expected_mov)
                            scan_errors.append(f"paired_mov_unmatched:{img_rel}")
                            log.warning("[%s] Existing paired MOV %s still present but unmatched for %s; preserving live_photo", acc.name, expected_mov, img_rel)
                            continue
                        if expected_mov and prev_img_status in ("backed_up", "skipped_cloud") and img_unchanged:
                            # Already backed up / cloud-skipped as a live_photo and image unchanged; never downgrade to static!
                            continue
                        if _is_unstable(img_st.st_mtime):
                            stats["skipped_unstable"] += 1
                            continue
                        act = db.upsert_discovered(
                            account=acc.name,
                            rel_path=img_rel,
                            item_type="photo",
                            has_motion=already_mp,
                            size=img_st.st_size,
                            mtime=img_st.st_mtime,
                        )
                        if act in ("inserted", "requeued"):
                            stats[act] += 1
                            if already_mp:
                                stats["native_motion"] += 1

                for vid_rel, vid_path, vid_st in videos:
                    if vid_rel in paired_mov_rels or vid_rel in deferred_mov_rels or vid_rel in in_flight_rels:
                        continue
                    # If same-stem still image failed ExifTool in this scan, defer MOV too (never split Live Photo!)
                    if vid_path.suffix.lower() == ".mov" and vid_path.stem.lower() in deferred_img_stems:
                        stats["exif_deferred"] += 1
                        scan_errors.append(f"exif_failed:deferred_mov:{vid_rel}")
                        continue
                    pair_info = known_paired_videos.get(vid_rel)
                    if pair_info is not None:
                        paired_img_rel, paired_img_status = pair_info
                        if paired_img_rel in unavailable_rels:
                            # Transient stat() failure or 0-byte writing still image: defer MOV, never release as orphan!
                            continue
                        if paired_img_status in ("backed_up", "skipped_cloud", "staged", "on_device") or paired_img_rel in dir_rels:
                            continue
                        # Paired still image vanished before backup -> release orphaned MOV as standalone video!
                        db.clear_stale_paired_video(acc.name, vid_rel)
                    if str(vid_path) in exif_failed and live_img_candidates:
                        stats["exif_deferred"] += 1
                        scan_errors.append(f"exif_failed:{vid_rel}")
                        continue
                    if _is_unstable(vid_st.st_mtime):
                        stats["skipped_unstable"] += 1
                        continue
                    act = db.upsert_discovered(
                        account=acc.name,
                        rel_path=vid_rel,
                        item_type="video",
                        has_motion=False,
                        size=vid_st.st_size,
                        mtime=vid_st.st_mtime,
                    )
                    if act in ("inserted", "requeued"):
                        stats[act] += 1

                db.commit()

    if media_seen == 0 and known:
        scan_errors.append(f"no_media_seen_despite_existing_library:{acc.source_root}")
        log.error(
            "[%s] Scan walked %d dir(s) but saw 0 media files despite %d known library entries (broken mount / empty placeholder dir?); failing closed!",
            acc.name,
            stats["scanned_dirs"],
            len(known),
        )

    stats["media_seen"] = media_seen
    stats["ok"] = len(scan_errors) == 0
    stats["errors"] = scan_errors[:20]
    if stats["ok"]:
        db.set_kv(f"{acc.name}:last_scan_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    else:
        log.error(
            "[%s] Scan completed with %d error(s); NOT updating last_scan_at (fail-closed): %s",
            acc.name,
            len(scan_errors),
            scan_errors[:5],
        )
    log.info(
        "[%s] Scan done (ok=%s): dirs=%d media=%d inserted=%d requeued=%d live_pairs=%d native_motion=%d skipped_unstable=%d exif_deferred=%d errors=%d",
        acc.name,
        stats["ok"],
        stats["scanned_dirs"],
        media_seen,
        stats["inserted"],
        stats["requeued"],
        stats["live_pairs"],
        stats["native_motion"],
        stats["skipped_unstable"],
        stats["exif_deferred"],
        len(scan_errors),
    )
    return stats


def scan_all_accounts(cfg: Config, db: ProgressDB, force_rescan: bool = False) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for acc in cfg.enabled_accounts():
        try:
            out[acc.name] = scan_account(cfg, acc, db, force_rescan=force_rescan)
        except Exception as exc:
            try:
                db.conn.rollback()
            except Exception:
                pass
            log.exception("[%s] Unhandled exception during scan_account: %s", acc.name, exc)
            out[acc.name] = {"ok": False, "errors": [f"unhandled_scan_error:{exc}"]}
    return out
