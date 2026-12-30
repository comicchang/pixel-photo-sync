from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import exiftool

from app.config import AccountProfile, Config
from app.db import ProgressDB

log = logging.getLogger("cloud_sync")

OUR_FLAT_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+_)?(IMG_\d+|MVIMG_\d{8}_\d{6}|PXL_\d{8}_\d+|DSC\d+|VID_\d{8}_\d{6}|[A-Za-z0-9._-]+)_[0-9a-f]{6,16}$",
    re.IGNORECASE,
)
DUP_SUFFIX_RE = re.compile(r"(?:\s*\(\d+\)|\.live)$", re.IGNORECASE)
CAMERA_STEM_RE = re.compile(
    r"(MVIMG_\d{8}_\d{6}(?:_(?:BURST\d+(?:_COVER)?|COVER|\d{1,4}(?![0-9a-f])))?"
    r"|IMG_\d{8}_\d{6}(?:_(?:BURST\d+(?:_COVER)?|COVER|\d{1,4}(?![0-9a-f])))?"
    r"|VID_\d{8}_\d{6}(?:_(?:BURST\d+(?:_COVER)?|COVER|\d{1,4}(?![0-9a-f])))?"
    r"|PXL_\d{8}_\d+(?:\.[A-Za-z0-9]+)?"
    r"|DSC_?\d{8}_\d{6}(?:_(?:BURST\d+(?:_COVER)?|COVER|\d{1,4}(?![0-9a-f])))?"
    r"|IMG_E?\d+(?:_(?:BURST\d+(?:_COVER)?|COVER|\d{1,4}(?![0-9a-f])))?"
    r"|DSC_?\d+(?:_(?:BURST\d+(?:_COVER)?|COVER|\d{1,4}(?![0-9a-f])))?"
    r"|Screenshot_[0-9-]+)",
    re.IGNORECASE,
)
GENERIC_FALLBACK_STEMS = {"", "media", "sync", "image", "photo", "video"}
PIXEL_SYNC_OUTPUT_RE = re.compile(r"_[0-9a-f]{10,16}\.[a-z0-9]+$", re.IGNORECASE)


def extract_canonical_stem(filename: str) -> str:
    """
    Normalize both original filenames (IMG_3010.HEIC, IMG_3010(1).HEIC) and our staged
    flat filenames (iPhone_2023_09_IMG_3010_eb926f1234.heic) into a comparable canonical stem
    while keeping distinct burst frame numbers (IMG_3010 vs IMG_3011) strictly separate.
    """
    p = Path(filename)
    stem = DUP_SUFFIX_RE.sub("", p.stem.strip()).strip()
    m_cam = CAMERA_STEM_RE.search(stem)
    if m_cam:
        return m_cam.group(1).lower()
    m_flat = OUR_FLAT_RE.match(stem)
    if m_flat:
        stem = m_flat.group(1)
    stem = DUP_SUFFIX_RE.sub("", stem).strip()
    return stem.lower()


def _normalize_ts_sec(raw_ts: Any) -> float | None:
    if raw_ts is None:
        return None
    try:
        val = float(raw_ts)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    if val > 1e14:
        val = val / 1e6
    elif val > 1e11:
        val = val / 1000.0
    # Sanity range: 1995-01-01 to 2040-01-01
    if not (788918400.0 <= val <= 2208988800.0):
        return None
    return val


def _dims_match_strict(w1: int | None, h1: int | None, w2: int | None, h2: int | None) -> bool:
    """Fail-closed dimension check: both sides MUST have valid dimensions matching (or 90-deg rotated)."""
    if not w1 or not h1 or not w2 or not h2:
        return False
    return (w1 == w2 and h1 == h2) or (w1 == h2 and h1 == w2)


def _normalize_raw_cloud_items(items: list[Any]) -> tuple[list[dict[str, Any]], set[str]]:
    normalized: list[dict[str, Any]] = []
    non_owned_dedup_keys: set[str] = set()
    seen_media_keys: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("Corrupt cloud inventory: encountered non-object item entry")
        # Fail-closed ownership: ONLY accept explicitly owned items (isOwned === True),
        # while recording non-owned dedupKeys so XwAOJf never collateral-trashes partner-shared copies!
        if it.get("isOwned") is not True:
            dk_ro = str(it.get("dedupKey") or "").strip().rstrip("=")
            if dk_ro:
                non_owned_dedup_keys.add(dk_ro)
            continue
        mk = str(it.get("mediaKey") or "").strip()
        if mk:
            if mk in seen_media_keys:
                raise ValueError(f"Corrupt cloud inventory: duplicate mediaKey {mk!r}")
            seen_media_keys.add(mk)
        fname = str(it.get("fileName") or it.get("filename") or "").strip()
        ts = _normalize_ts_sec(it.get("timestamp"))
        created = _normalize_ts_sec(it.get("creationTimestamp"))
        tz_offset_ms = it.get("timezoneOffset")
        try:
            tz_offset_sec = int(tz_offset_ms) // 1000 if tz_offset_ms is not None else None
        except (TypeError, ValueError):
            tz_offset_sec = None
        dur_ms = it.get("duration")
        try:
            dur_ms_f = float(dur_ms) if dur_ms is not None else None
        except (TypeError, ValueError):
            dur_ms_f = None
        ext = Path(fname).suffix.lower()
        is_live = it.get("isLivePhoto") is True
        is_video = (not is_live) and (
            (ext in (".mov", ".mp4", ".m4v", ".3gp"))
            or (dur_ms_f is not None and dur_ms_f > 0 and ext not in (".gif", ".webp", ".heic", ".jpg", ".jpeg", ".png"))
        )
        dedup = str(it.get("dedupKey") or "").strip()
        normalized.append(
            {
                "mediaKey": mk,
                "dedupKey": dedup,
                "dedupKeyNoPad": dedup.rstrip("="),
                "fileName": fname,
                "ext": ext,
                "stem": extract_canonical_stem(fname) if fname else "",
                "timestamp": ts,
                "timezoneOffsetSec": tz_offset_sec,
                "creationTimestamp": created,
                "resWidth": int(it["resWidth"]) if it.get("resWidth") else None,
                "resHeight": int(it["resHeight"]) if it.get("resHeight") else None,
                "size": int(it["size"]) if it.get("size") else None,
                "duration_ms": dur_ms_f,
                "isLivePhoto": is_live,
                "isVideo": is_video,
                "takesUpSpace": it.get("takesUpSpace"),
                "isOriginalQuality": it.get("isOriginalQuality"),
                "isFavorite": it.get("isFavorite") is True,
                "isOwned": True,
            }
        )
    return normalized, non_owned_dedup_keys


def _load_cloud_inventory(
    inventory_path: Path,
    expected_account: str,
    expected_email: str,
    max_age_days: float = 7.0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw = json.loads(inventory_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise ValueError(
            "Unsupported cloud inventory JSON format: bare list is rejected (must include {'account', 'google_email', 'exported_at', 'items'})"
        )
    meta = {k: v for k, v in raw.items() if k != "items"}
    items = raw["items"]
    if raw.get("total") is not None and int(raw["total"]) != len(items):
        raise ValueError(f"Truncated cloud inventory: header total={raw['total']} != actual items={len(items)}")
    inv_acc = str(raw.get("account") or "").strip()
    if not inv_acc or inv_acc != expected_account:
        raise ValueError(
            f"Account mismatch! Inventory file has account={inv_acc!r} but CLI requested --account={expected_account!r}"
        )
    exp_email = str(expected_email or "").strip()
    if not exp_email or "@" not in exp_email:
        raise ValueError(
            f"Fail-closed: account {expected_account!r} MUST configure a valid google_email in profiles.json before cloud import/cleanup!"
        )
    inv_email = str(raw.get("google_email") or "").strip()
    if not inv_email or inv_email.lower() != exp_email.lower():
        raise ValueError(
            f"Google email mismatch! Inventory google_email={inv_email!r} != configured {exp_email!r} for account={expected_account!r}"
        )
    exported_at = str(raw.get("exported_at") or "").strip()
    if not exported_at:
        raise ValueError("Fail-closed: cloud inventory is missing required 'exported_at' timestamp!")
    try:
        dt_exp = datetime.fromisoformat(exported_at.replace("Z", "+00:00"))
        if dt_exp.tzinfo is None:
            raise ValueError("exported_at must include timezone (e.g. Z or +00:00)")
        exp_ts = dt_exp.timestamp()
    except ValueError as exc:
        raise ValueError(f"Invalid 'exported_at' ISO timestamp in inventory: {exported_at!r}") from exc
    age_days = (time.time() - exp_ts) / 86400.0
    if age_days < -0.5 or age_days > max_age_days:
        raise ValueError(
            f"Fail-closed: cloud inventory is stale/out-of-range ({age_days:.1f} days old, allowed <= {max_age_days} days); re-export before use!"
        )

    normalized, non_owned_dedup_keys = _normalize_raw_cloud_items(items)
    meta["non_owned_dedup_keys"] = non_owned_dedup_keys
    return meta, normalized


def _is_tz_boundary_delta(dt: float, tol_sec: float = 60.0) -> bool:
    """True when |dt| <= tol_sec, or <= 24h within ±tol_sec of a 30-minute timezone offset."""
    adt = abs(dt)
    if adt <= tol_sec:
        return True
    if adt > 86400.0 + tol_sec:
        return False
    rem = adt % 1800.0
    return rem <= tol_sec or (1800.0 - rem) <= tol_sec


def _parse_exif_datetime(val: Any, tz_offset_sec: int | None = None) -> float | None:
    if not val:
        return None
    s = str(val).strip()
    for fmt in ("%Y:%m:%d %H:%M:%S%z", "%Y:%m:%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                if tz_offset_sec is not None:
                    dt = dt.replace(tzinfo=timezone(timedelta(seconds=tz_offset_sec)))
                else:
                    dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def import_cloud_inventory(
    cfg: Config,
    db: ProgressDB,
    acc: AccountProfile,
    inventory_path: Path,
    skip_quota_consuming: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    """
    Compare Google Photos cloud inventory against local pending items for `acc`.
    - Local Live Photos / native Android Motion Photos (DB `has_motion=1`):
      skipped ONLY when cloud has matching stem + taken time (±10s) + isLivePhoto=True
      (and takesUpSpace=False unless skip_quota_consuming=True).
    - Normal photos/videos:
      skipped ONLY when cloud has matching stem + exact byte size + matching media kind (photo vs video)
      + taken time within ±60s (and takesUpSpace=False unless skip_quota_consuming=True).
    - Uses atomic UPDATE guarded by original (size, mtime) snapshot to avoid clobbering concurrent changes.
    """
    inv_meta, cloud_items = _load_cloud_inventory(
        inventory_path, expected_account=acc.name, expected_email=acc.google_email
    )

    by_stem_size: dict[tuple[str, int, bool], list[dict[str, Any]]] = defaultdict(list)
    by_stem_live: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_stem_static: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for ci in cloud_items:
        # Empty-mediaKey entries are NEVER trusted as cloud backup proof for skip!
        if not ci["mediaKey"] or not ci["stem"] or ci["stem"] in GENERIC_FALLBACK_STEMS:
            continue
        if ci["size"] and not ci["isLivePhoto"]:
            by_stem_size[(ci["stem"], ci["size"], ci["isVideo"])].append(ci)
        if ci["isLivePhoto"]:
            by_stem_live[ci["stem"]].append(ci)
        elif not ci["isVideo"]:
            by_stem_static[ci["stem"]].append(ci)

    # Include BOTH 'pending' and existing 'skipped_cloud' rows so stale/wrong skips self-heal back to pending!
    candidate_rows = db.conn.execute(
        "SELECT id, status, rel_path, item_type, has_motion, size, mtime, paired_video_rel, paired_video_size, paired_video_mtime "
        "FROM items WHERE account=? AND status IN ('pending', 'skipped_cloud')",
        (acc.name,),
    ).fetchall()

    def quota_and_quality_ok(ci: dict[str, Any]) -> bool:
        # Fail-closed quality: NEVER skip local original for a compressed/unknown-quality cloud copy!
        if ci["isOriginalQuality"] is not True:
            return False
        if skip_quota_consuming:
            return True
        return ci["takesUpSpace"] is False

    skip_decisions: list[tuple[int, str, int, float, int, float]] = []  # (id, reason, size, mtime, pv_size, pv_mtime)
    unskip_ids: list[int] = []
    stats = {
        "account": acc.name,
        "google_email": inv_meta.get("google_email", ""),
        "apply": apply,
        "skip_quota_consuming": skip_quota_consuming,
        "cloud_owned_total": len(cloud_items),
        "local_pending_checked": sum(1 for r in candidate_rows if r["status"] == "pending"),
        "local_skipped_reverified": sum(1 for r in candidate_rows if r["status"] == "skipped_cloud"),
        "skip_cloud_live": 0,
        "skip_cloud_exact": 0,
        "requeued_from_skipped": 0,
        "keep_to_replace_static": 0,
        "keep_to_reclaim_quota": 0,
        "quota_sha1_dedup_blocked": 0,
        "quota_sha1_dedup_blocked_bytes": 0,
        "keep_new": 0,
        "saved_bytes": 0,
        "applied_skipped": 0,
    }

    need_exif_rows: list[tuple[Any, list[dict[str, Any]]]] = []
    need_exif_exact_rows: list[tuple[Any, list[dict[str, Any]]]] = []

    for row in candidate_rows:
        is_prev_skipped = row["status"] == "skipped_cloud"
        stem = extract_canonical_stem(row["rel_path"])
        if not stem or stem in GENERIC_FALLBACK_STEMS:
            if is_prev_skipped:
                unskip_ids.append(row["id"])
            else:
                stats["keep_new"] += 1
            continue
        local_size = int(row["size"])
        local_pv_size = int(row["paired_video_size"] or 0)
        local_pv_mtime = float(row["paired_video_mtime"] or 0.0)
        local_total_size = local_size + local_pv_size
        local_mtime = float(row["mtime"])
        local_motion = (row["item_type"] == "live_photo") or bool(row["has_motion"])
        local_is_video = row["item_type"] == "video"

        if local_motion:
            live_cands = by_stem_live.get(stem, [])
            if live_cands:
                # Require cloud size >= still image size (covers both iOS native Live and MotionPhoto2) + original quality
                close = [
                    c
                    for c in live_cands
                    if c["timestamp"] is not None
                    and abs(c["timestamp"] - local_mtime) <= 10.0
                    and c["size"] is not None
                    and c["size"] >= local_size
                ]
                if close:
                    if any(quota_and_quality_ok(c) for c in close):
                        if not is_prev_skipped:
                            skip_decisions.append((row["id"], "cloud_live_zero_quota", local_size, local_mtime, local_pv_size, local_pv_mtime))
                            stats["skip_cloud_live"] += 1
                            stats["saved_bytes"] += local_total_size
                    else:
                        if is_prev_skipped:
                            unskip_ids.append(row["id"])
                        else:
                            stats["keep_to_reclaim_quota"] += 1
                    continue
                need_exif_rows.append((row, live_cands))
                continue

            if is_prev_skipped:
                unskip_ids.append(row["id"])
                continue
            static_cands = by_stem_static.get(stem, [])
            if any(c["timestamp"] is not None and abs(c["timestamp"] - local_mtime) <= 86400.0 for c in static_cands):
                stats["keep_to_replace_static"] += 1
            else:
                stats["keep_new"] += 1
            continue

        # Normal photo or video: require stem + exact byte size + same media kind + timestamp
        # (within ±60s or half-hour timezone offset within ±24h), with EXIF DateTimeOriginal fallback
        # for mtime-drifted copies (e.g. AirDrop/re-saved files).
        size_cands = by_stem_size.get((stem, local_size, local_is_video), [])
        time_matched = [
            c
            for c in size_cands
            if c["timestamp"] is not None and _is_tz_boundary_delta(c["timestamp"] - local_mtime, tol_sec=60.0)
        ]
        if time_matched:
            if any(quota_and_quality_ok(c) for c in time_matched):
                if not is_prev_skipped:
                    reason = (
                        "cloud_exact_stem_size_time"
                        if any(abs(c["timestamp"] - local_mtime) <= 60.0 for c in time_matched if quota_and_quality_ok(c))
                        else "cloud_exact_stem_size_tz"
                    )
                    skip_decisions.append((row["id"], reason, local_size, local_mtime, local_pv_size, local_pv_mtime))
                    stats["skip_cloud_exact"] += 1
                    stats["saved_bytes"] += local_size
            else:
                if is_prev_skipped:
                    unskip_ids.append(row["id"])
                else:
                    stats["keep_to_reclaim_quota"] += 1
                    if any(c["takesUpSpace"] is True for c in time_matched):
                        stats["quota_sha1_dedup_blocked"] += 1
                        stats["quota_sha1_dedup_blocked_bytes"] += local_size
            continue

        if size_cands:
            need_exif_exact_rows.append((row, size_cands))
            continue

        if is_prev_skipped:
            unskip_ids.append(row["id"])
        else:
            stats["keep_new"] += 1

    # Second pass: resolve timestamp differences using EXIF DateTimeOriginal / QuickTime CreateDate
    if need_exif_rows or need_exif_exact_rows:
        all_exif_rows = [r for r, _ in need_exif_rows] + [r for r, _ in need_exif_exact_rows]
        existing_paths = list(
            dict.fromkeys(
                str(acc.source_root / r["rel_path"]) for r in all_exif_rows if (acc.source_root / r["rel_path"]).exists()
            )
        )
        exif_raw_map: dict[str, tuple[Any, str | None]] = {}
        if existing_paths:
            try:
                with exiftool.ExifToolHelper() as et:
                    for i in range(0, len(existing_paths), 80):
                        chunk = existing_paths[i : i + 80]
                        try:
                            metas = et.get_tags(chunk, tags=["DateTimeOriginal", "CreateDate", "OffsetTimeOriginal"], params=["-fast"])
                        except Exception as chunk_exc:
                            log.warning("EXIF batch chunk failed (%s); falling back per-file so 1 bad file never blocks the rest.", chunk_exc)
                            metas = []
                            for single_p in chunk:
                                try:
                                    metas.extend(et.get_tags([single_p], tags=["DateTimeOriginal", "CreateDate", "OffsetTimeOriginal"], params=["-fast"]))
                                except Exception:
                                    continue
                        for m in metas:
                            sf = m.get("SourceFile")
                            raw_dt = m.get("EXIF:DateTimeOriginal") or m.get("QuickTime:CreateDate") or m.get("EXIF:CreateDate")
                            off = m.get("EXIF:OffsetTimeOriginal")
                            if sf and raw_dt:
                                exif_raw_map[sf] = (raw_dt, str(off).strip() if off else None)
            except Exception as exc:
                log.warning("EXIF timestamp verification skipped due to error: %s", exc)

        def _parse_with_optional_offset(raw_dt: Any, offset_str: str | None, fallback_tz: int | None) -> float | None:
            if offset_str and isinstance(raw_dt, str) and not re.search(r"[+-]\d{2}:?\d{2}$", raw_dt.strip()):
                parsed = _parse_exif_datetime(f"{raw_dt.strip()}{offset_str}", tz_offset_sec=fallback_tz)
                if parsed is not None:
                    return parsed
            return _parse_exif_datetime(raw_dt, tz_offset_sec=fallback_tz)

        for row, live_cands in need_exif_rows:
            is_prev_skipped = row["status"] == "skipped_cloud"
            local_size = int(row["size"])
            sf = str(acc.source_root / row["rel_path"])
            raw_entry = exif_raw_map.get(sf)
            matched = []
            if raw_entry:
                raw_dt, off_str = raw_entry
                for c in live_cands:
                    if c["size"] is None or c["size"] < local_size:
                        continue
                    ts_val = _parse_with_optional_offset(raw_dt, off_str, c["timezoneOffsetSec"])
                    if ts_val is not None and c["timestamp"] is not None and abs(c["timestamp"] - ts_val) <= 10.0:
                        matched.append(c)
            if matched:
                if any(quota_and_quality_ok(c) for c in matched):
                    if not is_prev_skipped:
                        skip_decisions.append(
                            (
                                row["id"],
                                "cloud_live_exif_verified",
                                local_size,
                                float(row["mtime"]),
                                int(row["paired_video_size"] or 0),
                                float(row["paired_video_mtime"] or 0.0),
                            )
                        )
                        stats["skip_cloud_live"] += 1
                        stats["saved_bytes"] += local_size + int(row["paired_video_size"] or 0)
                else:
                    if is_prev_skipped:
                        unskip_ids.append(row["id"])
                    else:
                        stats["keep_to_reclaim_quota"] += 1
            else:
                if is_prev_skipped:
                    unskip_ids.append(row["id"])
                else:
                    stats["keep_new"] += 1

        for row, size_cands in need_exif_exact_rows:
            is_prev_skipped = row["status"] == "skipped_cloud"
            local_size = int(row["size"])
            local_is_video = row["item_type"] == "video"
            sf = str(acc.source_root / row["rel_path"])
            raw_entry = exif_raw_map.get(sf)
            matched = []
            if raw_entry:
                raw_dt, off_str = raw_entry
                for c in size_cands:
                    if c["timestamp"] is None:
                        continue
                    ts_candidates = [_parse_with_optional_offset(raw_dt, off_str, c["timezoneOffsetSec"])]
                    if local_is_video:
                        # QuickTime CreateDate is UTC by specification, though some devices write local time
                        ts_candidates.append(_parse_exif_datetime(raw_dt, tz_offset_sec=0))
                    if any(tv is not None and abs(c["timestamp"] - tv) <= 60.0 for tv in ts_candidates):
                        matched.append(c)
            if matched:
                if any(quota_and_quality_ok(c) for c in matched):
                    if not is_prev_skipped:
                        skip_decisions.append(
                            (
                                row["id"],
                                "cloud_exact_stem_size_exif",
                                local_size,
                                float(row["mtime"]),
                                int(row["paired_video_size"] or 0),
                                float(row["paired_video_mtime"] or 0.0),
                            )
                        )
                        stats["skip_cloud_exact"] += 1
                        stats["saved_bytes"] += local_size
                else:
                    if is_prev_skipped:
                        unskip_ids.append(row["id"])
                    else:
                        stats["keep_to_reclaim_quota"] += 1
                        if any(c["takesUpSpace"] is True for c in matched):
                            stats["quota_sha1_dedup_blocked"] += 1
                            stats["quota_sha1_dedup_blocked_bytes"] += local_size
            else:
                if is_prev_skipped:
                    unskip_ids.append(row["id"])
                else:
                    stats["keep_new"] += 1

    if apply and (skip_decisions or unskip_ids):
        now = time.time()
        applied = 0
        for item_id, reason, exp_size, exp_mtime, exp_pv_size, exp_pv_mtime in skip_decisions:
            cur = db.conn.execute(
                "UPDATE items SET status='skipped_cloud', error_msg=?, updated_at=? "
                "WHERE id=? AND status='pending' AND size=? AND ABS(mtime - ?) < 1.5 "
                "AND COALESCE(paired_video_size, 0)=? AND ABS(COALESCE(paired_video_mtime, 0.0) - ?) < 1.5",
                (reason, now, item_id, exp_size, exp_mtime, exp_pv_size, exp_pv_mtime),
            )
            applied += cur.rowcount
        requeued = 0
        for item_id in unskip_ids:
            cur = db.conn.execute(
                "UPDATE items SET status='pending', error_msg=NULL, updated_at=? WHERE id=? AND status='skipped_cloud'",
                (now, item_id),
            )
            requeued += cur.rowcount
        db.conn.commit()
        stats["applied_skipped"] = applied
        stats["requeued_from_skipped"] = requeued
    else:
        stats["requeued_from_skipped"] = len(unskip_ids)

    stats["total_skipped"] = stats["applied_skipped"] if apply else (stats["skip_cloud_live"] + stats["skip_cloud_exact"])
    return stats


def _quality_safe_to_trash(keeper: dict[str, Any], cand: dict[str, Any]) -> bool:
    """Fail-closed quality guard: ONLY allow auto-trash if keeper is explicitly Original OR cand is explicitly non-Original."""
    return (keeper["isOriginalQuality"] is True) or (cand["isOriginalQuality"] is False)


def _item_rank(ci: dict[str, Any]) -> tuple[int, int, int, int, int, float]:
    """
    Higher tuple wins and is KEPT during deduplication.
    Priority: LivePhoto > OriginalQuality > ZeroQuota > LargerSize > Favorite > NewerUpload.
    Note: album membership is NOT returned by lcxiM/EWgK9e RPCs; review album mode MUST be used to inspect album items.
    """
    return (
        1 if ci["isLivePhoto"] else 0,
        1 if ci["isOriginalQuality"] is True else 0,
        1 if ci["takesUpSpace"] is False else 0,
        int(ci["size"] or 0),
        1 if ci["isFavorite"] else 0,
        float(ci["creationTimestamp"] or 0.0),
    )


def plan_cloud_cleanup(
    account_name: str,
    inventory_path: Path,
    out_dir: Path,
    expected_email: str,
) -> dict[str, Any]:
    """
    Generate a strict, fail-closed cloud cleanup plan (moves redundant items to 60-day Trash, NEVER permanent delete):
      1) replace_static_with_live: same stem + same taken time (±2.5s) + strict dims match -> keep Live, trash older static
         (ONLY when kept Live is zero-quota OR both are explicitly paid; unknown quota/newer edits -> manual_review_only)
      2) orphan_live_mov: short <=4.5s .MOV (<30MB, size>0) sharing stem + taken time (±2.5s) with a Live Photo -> trash short MOV
      3) reclaim_quota_dup: same stem + same time (±2.5s) + strict dims match + same kind -> keep zero-quota, trash paid
         (NEVER trades an Original-quality paid item for a non-Original compressed item!)
      4) early_exact_dup: exact duplicate copies requiring BOTH strict dims match AND equal byte size -> keep best 1 copy
    Safety invariants:
      - Strict Burst Guard: distinct canonical stems (IMG_3010 vs IMG_3011, IMG_YYYYMMDD_HHMMSS, _BURSTxxx) are NEVER grouped.
      - Strict Keeper-DedupKey Disjointness: computed across ALL owned items (including unclustered/empty-mediaKey items).
      - 1:1 Parity: `trash_media_keys` (for album review) and `trash_dedup_keys` (for trash) have identical length & order.
    """
    inv_meta, all_owned_items = _load_cloud_inventory(
        inventory_path, expected_account=account_name, expected_email=expected_email
    )
    # Preserve dedupKeys of owned empty-mediaKey items AND non-owned (partner-shared) items
    extra_protected_dedup_keys = {
        ci["dedupKeyNoPad"] for ci in all_owned_items if not ci["mediaKey"] and ci["dedupKeyNoPad"]
    } | set(inv_meta.get("non_owned_dedup_keys") or set())
    cloud_items = [ci for ci in all_owned_items if ci["mediaKey"]]

    by_stem: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ci in cloud_items:
        if ci["stem"] and ci["stem"] not in GENERIC_FALLBACK_STEMS and ci["timestamp"] is not None:
            by_stem[ci["stem"]].append(ci)

    actions: list[dict[str, Any]] = []
    manual_review: list[dict[str, Any]] = []
    trashed_media_keys: set[str] = set()
    kept_dedup_keys: set[str] = set()
    counts = {
        "replace_static_with_live": 0,
        "orphan_live_mov": 0,
        "reclaim_quota_dup": 0,
        "early_exact_dup": 0,
        "manual_review_only": 0,
    }

    def _record_trash_or_manual(reason: str, stem: str, keeper: dict[str, Any], cand: dict[str, Any]) -> None:
        if cand["mediaKey"] == keeper["mediaKey"] or cand["mediaKey"] in trashed_media_keys:
            return
        if keeper["dedupKeyNoPad"]:
            kept_dedup_keys.add(keeper["dedupKeyNoPad"])

        # Protect favorited items from automatic trash
        if cand.get("isFavorite"):
            counts["manual_review_only"] += 1
            manual_review.append(
                {
                    "reason": f"{reason} (protected_favorite)",
                    "stem": stem,
                    "keep": _brief(keeper),
                    "candidate": _brief(cand),
                }
            )
            return

        # Unified fail-closed original-quality guard across ALL 4 cleanup rules
        if not _quality_safe_to_trash(keeper, cand):
            counts["manual_review_only"] += 1
            manual_review.append(
                {
                    "reason": f"{reason} (would_downgrade_or_unknown_quality)",
                    "stem": stem,
                    "keep": _brief(keeper),
                    "candidate": _brief(cand),
                }
            )
            return

        # Hard invariant (fail-closed on BOTH sides): never auto-trash if EITHER keeper or candidate lacks dedupKey
        # or if they share the same dedupKey!
        if not cand["dedupKeyNoPad"] or not keeper["dedupKeyNoPad"] or (cand["dedupKeyNoPad"] == keeper["dedupKeyNoPad"]):
            counts["manual_review_only"] += 1
            manual_review.append(
                {
                    "reason": f"{reason} (shared_or_missing_dedupKey)",
                    "stem": stem,
                    "keep": _brief(keeper),
                    "candidate": _brief(cand),
                }
            )
            return

        counts[reason] += 1
        trashed_media_keys.add(cand["mediaKey"])
        actions.append({"reason": reason, "stem": stem, "keep": _brief(keeper), "trash": _brief(cand)})

    for stem, stem_items in by_stem.items():
        if len(stem_items) < 2:
            continue
        stem_items.sort(key=lambda x: x["timestamp"] or 0.0)
        clusters: list[list[dict[str, Any]]] = []
        for ci in stem_items:
            if not clusters or abs((ci["timestamp"] or 0.0) - (clusters[-1][0]["timestamp"] or 0.0)) > 2.5:
                clusters.append([ci])
            else:
                clusters[-1].append(ci)

        for cluster in clusters:
            if len(cluster) < 2:
                continue

            lives = [c for c in cluster if c["isLivePhoto"]]
            statics = [c for c in cluster if not c["isLivePhoto"] and not c["isVideo"]]
            videos = [c for c in cluster if c["isVideo"] and not c["isLivePhoto"]]

            if lives:
                lives_sorted = sorted(lives, key=_item_rank, reverse=True)
                best_live = lives_sorted[0]
                if best_live["dedupKeyNoPad"]:
                    kept_dedup_keys.add(best_live["dedupKeyNoPad"])

                for dup_live in lives_sorted[1:]:
                    if not _dims_match_strict(best_live["resWidth"], best_live["resHeight"], dup_live["resWidth"], dup_live["resHeight"]):
                        continue
                    if best_live["takesUpSpace"] is False and dup_live["takesUpSpace"] is True:
                        if dup_live["isOriginalQuality"] is True and best_live["isOriginalQuality"] is not True:
                            counts["manual_review_only"] += 1
                            manual_review.append({"reason": "would_replace_original_with_non_original", "stem": stem, "keep": _brief(best_live), "candidate": _brief(dup_live)})
                        elif (
                            dup_live["creationTimestamp"] is None
                            or best_live["creationTimestamp"] is None
                            or dup_live["creationTimestamp"] >= best_live["creationTimestamp"]
                        ):
                            counts["manual_review_only"] += 1
                            manual_review.append({"reason": "reclaim_paid_not_older_than_free_needs_review", "stem": stem, "keep": _brief(best_live), "candidate": _brief(dup_live)})
                        else:
                            _record_trash_or_manual("reclaim_quota_dup", stem, best_live, dup_live)
                    elif best_live["size"] and dup_live["size"] and best_live["size"] == dup_live["size"]:
                        _record_trash_or_manual("early_exact_dup", stem, best_live, dup_live)
                    else:
                        counts["manual_review_only"] += 1
                        manual_review.append({"reason": "dup_live_diff_size", "stem": stem, "keep": _brief(best_live), "candidate": _brief(dup_live)})

                for st in statics:
                    if abs((best_live["timestamp"] or 0.0) - (st["timestamp"] or 0.0)) > 2.5:
                        continue
                    if not _dims_match_strict(best_live["resWidth"], best_live["resHeight"], st["resWidth"], st["resHeight"]):
                        continue
                    # Fail-closed quota check: ONLY auto-replace if Live is explicitly zero-quota OR BOTH are explicitly paid!
                    # Unknown quota (takesUpSpace is None) on either side MUST go to manual_review_only.
                    if not (
                        best_live["takesUpSpace"] is False
                        or (best_live["takesUpSpace"] is True and st["takesUpSpace"] is True)
                    ):
                        counts["manual_review_only"] += 1
                        manual_review.append({"reason": "live_quota_not_strictly_better_than_static", "stem": stem, "keep": _brief(best_live), "candidate": _brief(st)})
                        continue
                    # Upload-order guard: only auto-replace static items uploaded BEFORE the Live Photo
                    # (protects newly edited static exports created after the Live Photo!)
                    if (
                        st["creationTimestamp"] is None
                        or best_live["creationTimestamp"] is None
                        or st["creationTimestamp"] >= best_live["creationTimestamp"]
                    ):
                        counts["manual_review_only"] += 1
                        manual_review.append({"reason": "static_not_older_than_live_needs_review", "stem": stem, "keep": _brief(best_live), "candidate": _brief(st)})
                        continue
                    _record_trash_or_manual("replace_static_with_live", stem, best_live, st)

                for vid in videos:
                    if abs((best_live["timestamp"] or 0.0) - (vid["timestamp"] or 0.0)) > 2.5:
                        continue
                    dur_ms = vid["duration_ms"]
                    sz = int(vid["size"] or 0)
                    if vid["ext"] == ".mov" and dur_ms is not None and 0 < dur_ms <= 4500:
                        if 0 < sz < 30 * 1024 * 1024:
                            _record_trash_or_manual("orphan_live_mov", stem, best_live, vid)
                        else:
                            counts["manual_review_only"] += 1
                            manual_review.append(
                                {
                                    "reason": "orphan_live_mov_unknown_or_large_size",
                                    "stem": stem,
                                    "keep": _brief(best_live),
                                    "candidate": _brief(vid),
                                }
                            )
                continue

            if len(statics) >= 2:
                _dedup_same_kind(statics, stem, _record_trash_or_manual, manual_review, counts, kept_dedup_keys)
            if len(videos) >= 2:
                _dedup_same_kind(videos, stem, _record_trash_or_manual, manual_review, counts, kept_dedup_keys, check_duration=True)

    # Complete library-wide disjointness check + prevent candidate-candidate duplicate dedupKeys
    all_non_trashed_dedup_keys = set(kept_dedup_keys) | extra_protected_dedup_keys
    for ci in cloud_items:
        if ci["mediaKey"] not in trashed_media_keys and ci["dedupKeyNoPad"]:
            all_non_trashed_dedup_keys.add(ci["dedupKeyNoPad"])

    seen_trash_dedup_keys: set[str] = set()
    safe_actions: list[dict[str, Any]] = []
    for a in actions:
        dk_nopad = a["trash"]["dedupKey"].rstrip("=")
        if dk_nopad in all_non_trashed_dedup_keys or dk_nopad in seen_trash_dedup_keys:
            counts[a["reason"]] -= 1
            counts["manual_review_only"] += 1
            manual_review.append({"reason": f"{a['reason']} (global_keeper_or_dup_dedup_collision)", "stem": a["stem"], "keep": a["keep"], "candidate": a["trash"]})
        else:
            seen_trash_dedup_keys.add(dk_nopad)
            safe_actions.append(a)
    actions = safe_actions

    total_trash_bytes = sum(int(a["trash"].get("size") or 0) for a in actions)
    reclaim_quota_bytes = sum(int(a["trash"].get("size") or 0) for a in actions if a["trash"].get("takesUpSpace") is True)

    out_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
    plan_path = out_dir / f"cleanup_plan_{account_name}_{ts_tag}.json"
    report_path = out_dir / f"cleanup_report_{account_name}_{ts_tag}.md"

    trash_media_keys = [a["trash"]["mediaKey"] for a in actions]
    trash_dedup_keys = [a["trash"]["dedupKey"] for a in actions]
    if not (len(trash_media_keys) == len(trash_dedup_keys) == len(actions)):
        raise RuntimeError("Internal parity error between trash_media_keys, trash_dedup_keys, and actions")

    plan_obj = {
        "account": account_name,
        "google_email": str(inv_meta.get("google_email") or "").strip(),
        "inventory_exported_at": inv_meta.get("exported_at", ""),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "generated_epoch": int(time.time()),
        "max_age_days": 7,
        "cloud_items_scanned": len(cloud_items),
        "summary": {
            "total_to_trash": len(actions),
            "manual_review_only": len(manual_review),
            "by_reason": counts,
            "total_trash_bytes": total_trash_bytes,
            "reclaim_quota_bytes": reclaim_quota_bytes,
        },
        "trash_media_keys": trash_media_keys,
        "trash_dedup_keys": trash_dedup_keys,
        "actions": actions,
        "manual_review": manual_review,
    }
    plan_tmp = plan_path.with_suffix(".json.tmp")
    plan_tmp.write_text(json.dumps(plan_obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(plan_tmp, plan_path)

    lines = [
        f"# Google Photos 云端安全清理计划（{account_name}）",
        "",
        "> ⚠️ **相册归属提示**：Google Photos 导出接口（`lcxiM`/`EWgK9e`）不返回相册归属信息。请务必先执行 `MODE=\"album\"` 生成待删复核相册并核查是否含手工整理的相册照片，再执行 `MODE=\"trash\"` 移入 60 天回收站。",
        "",
        f"- 目标 Google 账号：`{plan_obj['google_email']}`",
        f"- 生成时间：{plan_obj['generated_at']}（有效期 7 天）",
        f"- 清单导出时间：{plan_obj['inventory_exported_at'] or 'unknown'}",
        f"- 云端自有媒体扫描数：{len(cloud_items)}",
        f"- 待移入 60 天回收站总数：**{len(actions)}**（预计释放云端已占配额 **{reclaim_quota_bytes / (1024**3):.2f} GB**，总清理体积 {total_trash_bytes / (1024**3):.2f} GB）",
        f"- 需人工复核（未列入自动回收站）：**{len(manual_review)}**",
        "",
        "## 分类统计",
        "",
        "| 类别 | 数量 | 说明 |",
        "|---|---|---|",
        f"| `replace_static_with_live` | {counts['replace_static_with_live']} | 同时间同分辨率同编号已有新动态图，旧静态图进回收站 |",
        f"| `orphan_live_mov` | {counts['orphan_live_mov']} | 已被合并的孤立 ≤4.5s `.MOV` 碎片进回收站 |",
        f"| `reclaim_quota_dup` | {counts['reclaim_quota_dup']} | 同图已有零配额版，占空间旧版进回收站 |",
        f"| `early_exact_dup` | {counts['early_exact_dup']} | 精确同字节重复副本，保留最优 1 份 |",
        f"| `manual_review_only` | {counts['manual_review_only']} | 共享 dedupKey / 字节不同等边界项，仅报告不自动清理 |",
        "",
        "## 抽查对照表（前 30 条）",
        "",
        "| 类别 | 保留项 (KEEP) | 待移入回收站项 (TRASH) |",
        "|---|---|---|",
    ]
    for a in actions[:30]:
        k, t = a["keep"], a["trash"]
        k_str = f"`{k['fileName']}` ({'Live' if k['isLivePhoto'] else 'Static'}, quota={k['takesUpSpace']}, {k['size']}B)"
        t_str = f"`{t['fileName']}` ({'Live' if t['isLivePhoto'] else 'Static'}, quota={t['takesUpSpace']}, {t['size']}B)"
        lines.append(f"| `{a['reason']}` | {k_str} | {t_str} |")

    report_tmp = report_path.with_suffix(".md.tmp")
    report_tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(report_tmp, report_path)
    return {
        "plan_path": str(plan_path),
        "report_path": str(report_path),
        "summary": plan_obj["summary"],
    }


def plan_quota_reclaim(
    cfg: Config,
    db: ProgressDB,
    acc: AccountProfile,
    inventory_path: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """
    Build a fail-closed Quota Reclaim ("洗配额") plan for pre-Pixel quota-consuming (`takesUpSpace=True`)
    cloud copies that cannot be freed by simple Pixel 1 re-upload due to Google Photos SHA-1 deduplication.

    Safety invariants:
    1) Strict account + google_email + freshness + isOwned === True validation.
    2) ONLY targets `takesUpSpace=True` items whose exact byte-for-byte original is verified to EXIST ON DISK
       under NAS `:ro` `acc.source_root` right now (and paired MOV verified if Live Photo).
    3) NEVER trashes any `dedupKey` shared with non-owned/partner-shared or non-trashed cloud copies.
    4) Skips items that already have a `takesUpSpace=False, isOriginalQuality=True` copy in cloud
       (those are handled directly by `plan_cloud_cleanup` without needing re-upload).
    """
    inv_meta, cloud_items = _load_cloud_inventory(
        inventory_path, expected_account=acc.name, expected_email=acc.google_email
    )
    extra_protected_dedup_keys: set[str] = set(inv_meta.get("non_owned_dedup_keys") or set())

    free_orig_index: set[tuple[str, int, bool]] = set()
    for ci in cloud_items:
        if ci["takesUpSpace"] is False and ci["isOriginalQuality"] is True and ci["stem"] and ci["size"]:
            free_orig_index.add((ci["stem"], int(ci["size"]), bool(ci["isVideo"])))

    # Index all non-missing, non-ignored local DB rows for this account by canonical stem
    local_rows = db.conn.execute(
        "SELECT id, status, rel_path, item_type, has_motion, size, mtime, paired_video_rel, paired_video_size "
        "FROM items WHERE account=? AND status NOT IN ('missing', 'skipped_ignored', 'nas_deleted_trashed')",
        (acc.name,),
    ).fetchall()
    local_by_stem: dict[str, list[Any]] = defaultdict(list)
    for row in local_rows:
        st = extract_canonical_stem(row["rel_path"])
        if st and st not in GENERIC_FALLBACK_STEMS:
            local_by_stem[st].append(row)

    def _nas_verified_on_disk(row: Any) -> bool:
        p = acc.source_root / row["rel_path"]
        try:
            st = p.stat()
            if not p.is_file() or st.st_size != int(row["size"]):
                return False
            pv_rel = row["paired_video_rel"]
            if pv_rel:
                pv = acc.source_root / pv_rel
                pv_st = pv.stat()
                if not pv.is_file() or pv_st.st_size != int(row["paired_video_size"] or 0):
                    return False
            return True
        except OSError:
            return False

    raw_actions: list[dict[str, Any]] = []
    trashed_media_keys: set[str] = set()
    skipped_unverified_nas = 0
    skipped_already_free_dup = 0
    skipped_no_nas_match = 0

    for ci in cloud_items:
        if ci["takesUpSpace"] is not True:
            continue
        if not ci["mediaKey"] or not ci["dedupKey"] or not ci["stem"] or not ci["size"]:
            continue
        if ci["stem"] in GENERIC_FALLBACK_STEMS:
            continue
        if (ci["stem"], int(ci["size"]), bool(ci["isVideo"])) in free_orig_index:
            skipped_already_free_dup += 1
            continue

        cands = local_by_stem.get(ci["stem"], [])
        exact_matches: list[Any] = []
        for row in cands:
            local_is_video = row["item_type"] == "video"
            if ci["isVideo"] != local_is_video:
                continue
            r_size = int(row["size"])
            r_total = r_size + int(row["paired_video_size"] or 0)
            c_size = int(ci["size"])
            if r_size == c_size or (ci["isLivePhoto"] and r_total == c_size):
                exact_matches.append(row)

        if not exact_matches:
            skipped_no_nas_match += 1
            continue

        # Pick best timestamp match; fail-closed if multiple ambiguous rows or tiny file with unrelated timestamp
        chosen = None
        if ci["timestamp"] is not None:
            exact_matches.sort(key=lambda r: abs(ci["timestamp"] - float(r["mtime"])))
            best = exact_matches[0]
            dt = ci["timestamp"] - float(best["mtime"])
            if _is_tz_boundary_delta(dt, tol_sec=120.0) or (len(exact_matches) == 1 and int(ci["size"]) >= 50_000):
                chosen = best
        elif len(exact_matches) == 1 and int(ci["size"]) >= 50_000:
            chosen = exact_matches[0]

        if chosen is None:
            skipped_no_nas_match += 1
            continue

        if not _nas_verified_on_disk(chosen):
            skipped_unverified_nas += 1
            continue

        trashed_media_keys.add(ci["mediaKey"])
        raw_actions.append(
            {
                "reason": "reclaim_quota_nas_verified",
                "stem": ci["stem"],
                "nas_item_id": int(chosen["id"]),
                "nas_rel_path": str(chosen["rel_path"]),
                "nas_status": str(chosen["status"]),
                "nas_size": int(chosen["size"]),
                "trash": {
                    "mediaKey": ci["mediaKey"],
                    "dedupKey": ci["dedupKey"],
                    "fileName": ci["fileName"],
                    "timestamp": ci["timestamp"],
                    "size": ci["size"],
                    "isLivePhoto": ci["isLivePhoto"],
                    "takesUpSpace": True,
                    "isOriginalQuality": ci["isOriginalQuality"],
                },
            }
        )

    # Complete library-wide dedupKey disjointness check (never collateral-trash any non-selected or partner-shared copy)
    protected_dedup_keys = set(extra_protected_dedup_keys)
    for ci in cloud_items:
        if ci["mediaKey"] not in trashed_media_keys and ci["dedupKeyNoPad"]:
            protected_dedup_keys.add(ci["dedupKeyNoPad"])

    seen_trash_dk: set[str] = set()
    safe_actions: list[dict[str, Any]] = []
    skipped_dedup_collision = 0
    for a in raw_actions:
        dk_nopad = a["trash"]["dedupKey"].rstrip("=")
        if dk_nopad in protected_dedup_keys or dk_nopad in seen_trash_dk:
            skipped_dedup_collision += 1
            continue
        seen_trash_dk.add(dk_nopad)
        safe_actions.append(a)

    reclaim_bytes = sum(int(a["trash"].get("size") or 0) for a in safe_actions)
    trash_media_keys = [a["trash"]["mediaKey"] for a in safe_actions]
    trash_dedup_keys = [a["trash"]["dedupKey"] for a in safe_actions]
    requeue_item_ids = sorted({int(a["nas_item_id"]) for a in safe_actions})
    already_pushed_cnt = sum(1 for a in safe_actions if a["nas_status"] in ("backed_up", "skipped_cloud"))
    pending_cnt = sum(1 for a in safe_actions if a["nas_status"] == "pending")

    plan_obj: dict[str, Any] = {
        "plan_kind": "quota_reclaim",
        "account": acc.name,
        "google_email": str(inv_meta.get("google_email") or "").strip(),
        "inventory_exported_at": inv_meta.get("exported_at", ""),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "generated_epoch": int(time.time()),
        "max_age_days": 7,
        "cloud_items_scanned": len(cloud_items),
        "summary": {
            "total_to_trash": len(safe_actions),
            "manual_review_only": skipped_dedup_collision + skipped_unverified_nas,
            "by_reason": {"reclaim_quota_nas_verified": len(safe_actions)},
            "total_trash_bytes": reclaim_bytes,
            "reclaim_quota_bytes": reclaim_bytes,
            "already_pushed_sha1_deduped": already_pushed_cnt,
            "pending_will_sha1_dedup": pending_cnt,
            "skipped_already_free_dup": skipped_already_free_dup,
            "skipped_unverified_nas": skipped_unverified_nas,
            "skipped_no_nas_match": skipped_no_nas_match,
            "skipped_dedup_collision": skipped_dedup_collision,
            "requeue_item_count": len(requeue_item_ids),
        },
        "requeue_item_ids": requeue_item_ids,
        "trash_media_keys": trash_media_keys,
        "trash_dedup_keys": trash_dedup_keys,
        "actions": safe_actions,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
    plan_path = out_dir / f"quota_reclaim_plan_{acc.name}_{ts_tag}.json"
    latest_path = out_dir / f"quota_reclaim_plan_{acc.name}_latest.json"
    raw_json = json.dumps(plan_obj, indent=2, ensure_ascii=False)
    for target_p in (plan_path, latest_path):
        tmp_p = target_p.with_suffix(".json.tmp")
        tmp_p.write_text(raw_json, encoding="utf-8")
        os.replace(tmp_p, target_p)

    return {
        "plan_path": str(plan_path),
        "latest_path": str(latest_path),
        "summary": plan_obj["summary"],
        "plan": plan_obj,
    }


def requeue_quota_reclaim_items(
    db: ProgressDB,
    acc: AccountProfile,
    item_ids: list[int],
) -> dict[str, int]:
    """
    Reset verified local items from backed_up/skipped_cloud/failed back to pending so Pixel 1
    uploads fresh zero-quota (`takesUpSpace=False`) copies after old cloud copies were trashed.
    """
    clean_ids = sorted({int(x) for x in item_ids if isinstance(x, int) and x > 0})
    if not clean_ids:
        return {"requeued": 0, "already_pending": 0, "in_flight": 0, "total_requested": 0}

    now = time.time()
    requeued = 0
    already_pending = 0
    in_flight = 0
    for i in range(0, len(clean_ids), 200):
        chunk = clean_ids[i : i + 200]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.conn.execute(
            f"SELECT id, status FROM items WHERE account=? AND id IN ({placeholders})",
            [acc.name, *chunk],
        ).fetchall()
        for r in rows:
            st = r["status"]
            if st == "pending":
                already_pending += 1
            elif st in ("staged", "on_device"):
                in_flight += 1
            elif st in ("backed_up", "skipped_cloud", "failed"):
                cur = db.conn.execute(
                    "UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, "
                    "error_msg='requeued_for_quota_reclaim', updated_at=? "
                    "WHERE id=? AND account=? AND status IN ('backed_up', 'skipped_cloud', 'failed')",
                    (now, r["id"], acc.name),
                )
                requeued += cur.rowcount
    db.conn.commit()
    return {
        "requeued": requeued,
        "already_pending": already_pending,
        "in_flight": in_flight,
        "total_requested": len(clean_ids),
    }


def _verify_nas_mount_healthy_for_deletions(acc: AccountProfile, db: ProgressDB) -> tuple[bool, str]:
    """Fail-closed NAS mount health check before flagging any backed_up file as deleted on NAS."""
    try:
        if not acc.source_root.is_dir():
            return False, f"source_root_missing:{acc.source_root}"
        roots = [acc.source_root / sd for sd in acc.source_subdirs] if acc.source_subdirs else [acc.source_root]
        for r in roots:
            if not r.is_dir():
                return False, f"source_subdir_missing:{r}"
            has_entry = False
            for entry in r.iterdir():
                if not entry.name.startswith(".") and entry.name not in ("@eaDir", "#recycle"):
                    has_entry = True
                    break
            if not has_entry:
                return False, f"source_dir_empty:{r}"
    except OSError as exc:
        return False, f"source_io_error:{exc}"

    # Also verify at least one known historical library file exists on disk (when library has >= 2 known files)
    samples = db.conn.execute(
        "SELECT rel_path FROM items WHERE account=? AND status IN ('backed_up', 'skipped_cloud') "
        "ORDER BY mtime ASC LIMIT 10",
        (acc.name,),
    ).fetchall()
    samples_new = db.conn.execute(
        "SELECT rel_path FROM items WHERE account=? AND status IN ('backed_up', 'skipped_cloud') "
        "ORDER BY mtime DESC LIMIT 10",
        (acc.name,),
    ).fetchall()
    seen_paths: list[str] = []
    for r in (*samples, *samples_new):
        rp = str(r["rel_path"])
        if rp not in seen_paths:
            seen_paths.append(rp)
    if len(seen_paths) >= 2:
        any_present = False
        for rp in seen_paths:
            try:
                if (acc.source_root / rp).is_file():
                    any_present = True
                    break
            except OSError:
                return False, f"source_stat_error:{rp}"
        if not any_present:
            return False, "source_mount_no_known_files_visible"
    return True, ""


def find_recent_nas_deleted_items(
    cfg: Config,
    db: ProgressDB,
    acc: AccountProfile,
    window_days: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """
    Live NAS-disk check for recent (<= window_days) items that were uploaded by pixel-photo-sync
    (`status='backed_up'` with a cryptographic SHA-1 `output_name`) and subsequently deleted on NAS.
    Strictly excludes >window_days photos, `skipped_cloud` items, and partial Live Photo deletions,
    and fails closed on unhealthy mounts or >50% missing ratio (when >=20 recent items).
    """
    w_days = int(cfg.delete_sync_window_days if window_days is None else window_days)
    if w_days <= 0:
        return {
            "ok": True,
            "enabled": False,
            "window_days": 0,
            "total_recent_backed_up": 0,
            "candidates": [],
            "total_bytes": 0,
            "min_mtime_ms": None,
            "error": "",
        }

    healthy, err = _verify_nas_mount_healthy_for_deletions(acc, db)
    if not healthy:
        return {
            "ok": False,
            "enabled": True,
            "window_days": w_days,
            "total_recent_backed_up": 0,
            "candidates": [],
            "total_bytes": 0,
            "min_mtime_ms": None,
            "error": err,
        }

    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - float(w_days) * 86400.0
    rows = db.conn.execute(
        "SELECT id, rel_path, item_type, has_motion, size, mtime, paired_video_rel, paired_video_size, "
        "output_name, output_size, updated_at "
        "FROM items "
        "WHERE account=? AND status='backed_up' AND output_name IS NOT NULL AND output_name != '' "
        "AND mtime >= ? AND updated_at >= ? "
        "ORDER BY mtime DESC",
        (acc.name, cutoff, cutoff),
    ).fetchall()

    candidates: list[dict[str, Any]] = []
    total_checked = 0
    for row in rows:
        out_name = str(row["output_name"] or "").strip()
        if not PIXEL_SYNC_OUTPUT_RE.search(out_name):
            continue
        total_checked += 1
        main_path = acc.source_root / str(row["rel_path"])
        try:
            if main_path.exists():
                continue
            pv_rel = str(row["paired_video_rel"] or "").strip()
            if pv_rel and (acc.source_root / pv_rel).exists():
                # Fail-closed: paired Live Photo MOV still exists on NAS; do not delete cloud Motion Photo!
                continue
        except OSError as exc:
            return {
                "ok": False,
                "enabled": True,
                "window_days": w_days,
                "total_recent_backed_up": total_checked,
                "candidates": [],
                "total_bytes": 0,
                "min_mtime_ms": None,
                "error": f"source_io_error:{exc}",
            }

        out_sz = int(row["output_size"] or 0) or (int(row["size"] or 0) + int(row["paired_video_size"] or 0))
        candidates.append(
            {
                "item_id": int(row["id"]),
                "rel_path": str(row["rel_path"]),
                "item_type": str(row["item_type"]),
                "output_name": out_name,
                "output_size": out_sz,
                "mtime": float(row["mtime"]),
                "uploaded_at": float(row["updated_at"]),
            }
        )

    # Circuit breaker: refuse mass-delete if >50% of recent uploads vanished simultaneously (e.g. accidental folder move)
    if total_checked >= 20 and len(candidates) > total_checked * 0.50:
        return {
            "ok": False,
            "enabled": True,
            "window_days": w_days,
            "total_recent_backed_up": total_checked,
            "candidates": [],
            "total_bytes": 0,
            "min_mtime_ms": None,
            "error": f"circuit_breaker_too_many_missing({len(candidates)}/{total_checked})",
        }

    total_bytes = sum(int(c["output_size"]) for c in candidates)
    min_mtime_ms = int(min(c["mtime"] for c in candidates) * 1000) if candidates else None
    return {
        "ok": True,
        "enabled": True,
        "window_days": w_days,
        "total_recent_backed_up": total_checked,
        "candidates": candidates,
        "total_bytes": total_bytes,
        "min_mtime_ms": min_mtime_ms,
        "error": "",
    }


def plan_nas_deletions(
    cfg: Config,
    db: ProgressDB,
    acc: AccountProfile,
    cloud_slice_items: list[dict[str, Any]],
    out_dir: Path,
    window_days: int | None = None,
    slice_complete_until_ms: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """
    Match live recent-window NAS-deleted pixel-photo-sync uploads against a fresh recent cloud slice
    strictly by exact 64-bit SHA-1 `output_name`, `isOwned=True`, `takesUpSpace=False`, and
    complete `dedupKey` disjointness. Moves ONLY verified pixel-photo-sync copies to 60-day Trash.
    """
    exp_email = str(acc.google_email or "").strip()
    if not exp_email or "@" not in exp_email:
        raise ValueError(
            f"Fail-closed: account {acc.name!r} MUST configure a valid google_email in profiles.json before deletion sync!"
        )

    det = find_recent_nas_deleted_items(cfg, db, acc, window_days=window_days, now=now)
    if not det["ok"]:
        raise RuntimeError(f"Fail-closed NAS mount/safety check failed for {acc.name}: {det['error']}")

    normalized, non_owned_dedup_keys = _normalize_raw_cloud_items(cloud_slice_items)

    # Index owned zero-quota cloud items strictly by exact lowercase fileName
    free_by_fname: dict[str, list[dict[str, Any]]] = defaultdict(list)
    any_by_fname: set[str] = set()
    for ci in normalized:
        fn_key = ci["fileName"].strip().lower()
        if not fn_key:
            continue
        any_by_fname.add(fn_key)
        if ci["takesUpSpace"] is False and ci["mediaKey"] and ci["dedupKey"]:
            free_by_fname[fn_key].append(ci)

    raw_actions: list[dict[str, Any]] = []
    trashed_media_keys: set[str] = set()
    already_gone_item_ids: list[int] = []
    not_found_item_ids: list[int] = []
    skipped_ambiguous = 0

    for cand in det["candidates"]:
        fn_key = cand["output_name"].strip().lower()
        matches = free_by_fname.get(fn_key, [])
        if len(matches) == 1:
            ci = matches[0]
            trashed_media_keys.add(ci["mediaKey"])
            raw_actions.append(
                {
                    "reason": "nas_deleted_recent_pixel_upload",
                    "stem": extract_canonical_stem(cand["output_name"]),
                    "nas_item_id": cand["item_id"],
                    "nas_rel_path": cand["rel_path"],
                    "nas_mtime": cand["mtime"],
                    "trash": {
                        "mediaKey": ci["mediaKey"],
                        "dedupKey": ci["dedupKey"],
                        "fileName": ci["fileName"],
                        "timestamp": ci["timestamp"],
                        "size": ci["size"] or cand["output_size"],
                        "isLivePhoto": ci["isLivePhoto"],
                        "takesUpSpace": False,
                        "isOriginalQuality": ci["isOriginalQuality"],
                    },
                }
            )
        elif len(matches) > 1:
            skipped_ambiguous += 1
        else:
            not_found_item_ids.append(cand["item_id"])
            # Only classify as already_gone when the scanned slice fully covers this item's mtime (+24h margin)
            # AND no paid/other item with this exact output_name was seen.
            if (
                slice_complete_until_ms is not None
                and cand["mtime"] * 1000.0 >= float(slice_complete_until_ms) + 86400_000.0
                and fn_key not in any_by_fname
            ):
                already_gone_item_ids.append(cand["item_id"])

    # Full dedupKey disjointness check against all non-selected & non-owned items in slice
    protected_dedup_keys = set(non_owned_dedup_keys)
    for ci in normalized:
        if ci["mediaKey"] not in trashed_media_keys and ci["dedupKeyNoPad"]:
            protected_dedup_keys.add(ci["dedupKeyNoPad"])

    seen_trash_dk: set[str] = set()
    safe_actions: list[dict[str, Any]] = []
    skipped_dedup_collision = 0
    for a in raw_actions:
        dk_nopad = a["trash"]["dedupKey"].rstrip("=")
        if dk_nopad in protected_dedup_keys or dk_nopad in seen_trash_dk:
            skipped_dedup_collision += 1
            continue
        seen_trash_dk.add(dk_nopad)
        safe_actions.append(a)

    trash_bytes = sum(int(a["trash"].get("size") or 0) for a in safe_actions)
    trash_media_keys = [a["trash"]["mediaKey"] for a in safe_actions]
    trash_dedup_keys = [a["trash"]["dedupKey"] for a in safe_actions]
    ack_item_ids = sorted({int(a["nas_item_id"]) for a in safe_actions})

    plan_obj: dict[str, Any] = {
        "plan_kind": "nas_deletions",
        "account": acc.name,
        "google_email": exp_email,
        "window_days": det["window_days"],
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "generated_epoch": int(time.time() if now is None else now),
        "max_age_days": 1,
        "cloud_slice_scanned": len(normalized),
        "summary": {
            "total_to_trash": len(safe_actions),
            "manual_review_only": skipped_dedup_collision + skipped_ambiguous,
            "by_reason": {"nas_deleted_recent_pixel_upload": len(safe_actions)},
            "total_trash_bytes": trash_bytes,
            "reclaim_quota_bytes": 0,
            "nas_candidates_total": len(det["candidates"]),
            "already_gone_in_cloud": len(already_gone_item_ids),
            "not_found_in_slice": len(not_found_item_ids),
            "skipped_dedup_collision": skipped_dedup_collision,
            "skipped_ambiguous": skipped_ambiguous,
        },
        "ack_item_ids": ack_item_ids,
        "already_gone_item_ids": sorted(set(already_gone_item_ids)),
        "trash_media_keys": trash_media_keys,
        "trash_dedup_keys": trash_dedup_keys,
        "actions": safe_actions,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
    plan_path = out_dir / f"nas_deletions_plan_{acc.name}_{ts_tag}.json"
    latest_path = out_dir / f"nas_deletions_plan_{acc.name}_latest.json"
    raw_json = json.dumps(plan_obj, indent=2, ensure_ascii=False)
    for target_p in (plan_path, latest_path):
        tmp_p = target_p.with_suffix(".json.tmp")
        tmp_p.write_text(raw_json, encoding="utf-8")
        os.replace(tmp_p, target_p)

    return {
        "plan_path": str(plan_path),
        "latest_path": str(latest_path),
        "summary": plan_obj["summary"],
        "plan": plan_obj,
    }


def ack_nas_deleted_items(
    db: ProgressDB,
    acc: AccountProfile,
    item_ids: list[int],
    reason: str = "nas_deleted_cloud_trashed",
) -> dict[str, int]:
    """Mark verified NAS-deleted items as `nas_deleted_trashed` after cloud Trash (or verified cloud absence)."""
    clean_ids = sorted({int(x) for x in item_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0})
    if not clean_ids:
        return {"acked": 0, "total_requested": 0}
    now = time.time()
    acked = 0
    for i in range(0, len(clean_ids), 200):
        chunk = clean_ids[i : i + 200]
        placeholders = ",".join("?" for _ in chunk)
        cur = db.conn.execute(
            f"UPDATE items SET status='nas_deleted_trashed', error_msg=?, updated_at=? "
            f"WHERE account=? AND status='backed_up' AND id IN ({placeholders})",
            [reason[:240], now, acc.name, *chunk],
        )
        acked += cur.rowcount
    db.conn.commit()
    return {"acked": acked, "total_requested": len(clean_ids)}


def restore_nas_deleted_items(
    db: ProgressDB,
    acc: AccountProfile,
    item_ids: list[int],
) -> dict[str, int]:
    """Revert `nas_deleted_trashed` back to `backed_up` when user clicks Undo/Restore from Trash."""
    clean_ids = sorted({int(x) for x in item_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0})
    if not clean_ids:
        return {"restored": 0, "total_requested": 0}
    now = time.time()
    restored = 0
    for i in range(0, len(clean_ids), 200):
        chunk = clean_ids[i : i + 200]
        placeholders = ",".join("?" for _ in chunk)
        cur = db.conn.execute(
            f"UPDATE items SET status='backed_up', error_msg=NULL, updated_at=? "
            f"WHERE account=? AND status='nas_deleted_trashed' AND id IN ({placeholders})",
            [now, acc.name, *chunk],
        )
        restored += cur.rowcount
    db.conn.commit()
    return {"restored": restored, "total_requested": len(clean_ids)}


def _dedup_same_kind(
    items: list[dict[str, Any]],
    stem: str,
    record_fn: Any,
    manual_review: list[dict[str, Any]],
    counts: dict[str, int],
    kept_dedup_keys: set[str],
    check_duration: bool = False,
) -> None:
    ranked = sorted(items, key=_item_rank, reverse=True)
    kept: list[dict[str, Any]] = []
    for cand in ranked:
        matched_keeper = None
        for k in kept:
            if not _dims_match_strict(k["resWidth"], k["resHeight"], cand["resWidth"], cand["resHeight"]):
                continue
            if check_duration:
                if not k["duration_ms"] or not cand["duration_ms"]:
                    continue
                if abs(k["duration_ms"] - cand["duration_ms"]) > 1500:
                    continue
            matched_keeper = k
            break
        if matched_keeper is None:
            kept.append(cand)
            if cand["dedupKeyNoPad"]:
                kept_dedup_keys.add(cand["dedupKeyNoPad"])
            continue

        # Reclaiming paid quota when zero-quota equivalent exists is allowed ONLY when keeper does not
        # downgrade an Original-quality paid photo to a non-Original compressed copy;
        # otherwise require exact byte-size equality so edited variants are NEVER auto-trashed!
        if matched_keeper["takesUpSpace"] is False and cand["takesUpSpace"] is True:
            if cand["isOriginalQuality"] is True and matched_keeper["isOriginalQuality"] is not True:
                if matched_keeper["dedupKeyNoPad"]:
                    kept_dedup_keys.add(matched_keeper["dedupKeyNoPad"])
                if cand["dedupKeyNoPad"]:
                    kept_dedup_keys.add(cand["dedupKeyNoPad"])
                counts["manual_review_only"] += 1
                manual_review.append(
                    {
                        "reason": "would_replace_original_with_non_original",
                        "stem": stem,
                        "keep": _brief(matched_keeper),
                        "candidate": _brief(cand),
                    }
                )
            elif (
                cand["creationTimestamp"] is None
                or matched_keeper["creationTimestamp"] is None
                or cand["creationTimestamp"] >= matched_keeper["creationTimestamp"]
            ):
                if matched_keeper["dedupKeyNoPad"]:
                    kept_dedup_keys.add(matched_keeper["dedupKeyNoPad"])
                if cand["dedupKeyNoPad"]:
                    kept_dedup_keys.add(cand["dedupKeyNoPad"])
                counts["manual_review_only"] += 1
                manual_review.append(
                    {
                        "reason": "reclaim_paid_not_older_than_free_needs_review",
                        "stem": stem,
                        "keep": _brief(matched_keeper),
                        "candidate": _brief(cand),
                    }
                )
            else:
                record_fn("reclaim_quota_dup", stem, matched_keeper, cand)
        elif matched_keeper["size"] and cand["size"] and matched_keeper["size"] == cand["size"]:
            record_fn("early_exact_dup", stem, matched_keeper, cand)
        else:
            if matched_keeper["dedupKeyNoPad"]:
                kept_dedup_keys.add(matched_keeper["dedupKeyNoPad"])
            if cand["dedupKeyNoPad"]:
                kept_dedup_keys.add(cand["dedupKeyNoPad"])
            counts["manual_review_only"] += 1
            manual_review.append(
                {
                    "reason": "same_stem_diff_size_needs_review",
                    "stem": stem,
                    "keep": _brief(matched_keeper),
                    "candidate": _brief(cand),
                }
            )


def _brief(ci: dict[str, Any]) -> dict[str, Any]:
    return {
        "mediaKey": ci["mediaKey"],
        "dedupKey": ci["dedupKey"],
        "fileName": ci["fileName"],
        "timestamp": ci["timestamp"],
        "resWidth": ci["resWidth"],
        "resHeight": ci["resHeight"],
        "size": ci["size"],
        "duration_ms": ci["duration_ms"],
        "isLivePhoto": ci["isLivePhoto"],
        "takesUpSpace": ci["takesUpSpace"],
        "isOriginalQuality": ci["isOriginalQuality"],
    }
