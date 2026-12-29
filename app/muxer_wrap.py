from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import exiftool

log = logging.getLogger("muxer")

SAFE_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]+")


class SkippableMediaError(ValueError):
    """Expected unbackuppable media (e.g., sub-300ms video fragment skipped by Google Photos)."""


def _load_muxer_cls() -> Any:
    """Lazy import MotionPhoto2 Muxer so CLI commands unrelated to muxing remain usable."""
    if "/opt/motionphoto2" not in sys.path:
        sys.path.insert(0, "/opt/motionphoto2")
    from Muxer import Muxer  # type: ignore

    return Muxer


def make_safe_flat_name(rel_path: str, ext_override: str | None = None) -> str:
    """Create a collision-resistant (64-bit SHA-1), shell-safe flat filename for DCIM/PixelSync."""
    p = Path(rel_path)
    ext = (ext_override if ext_override else p.suffix).lower()
    ext = SAFE_CHAR_RE.sub("", ext)
    if ext and not ext.startswith("."):
        ext = "." + ext
    parts = [SAFE_CHAR_RE.sub("_", part).strip("_") for part in p.parts[:-1] if part not in ("MobileBackup", "DCIM")]
    prefix = "_".join(parts[-3:]) if parts else "sync"
    stem = SAFE_CHAR_RE.sub("_", p.stem).strip("_") or "media"
    short_hash = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16]
    base = f"{prefix}_{stem}_{short_hash}"
    if len(base) > 110:
        base = f"{base[:60]}_{short_hash}"
    return f"{base}{ext}"


def _sha256_path(path: Path, offset: int = 0, length: int | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        if offset:
            f.seek(offset)
        remaining = length
        while True:
            chunk_sz = 1024 * 1024 if remaining is None else min(1024 * 1024, remaining)
            if chunk_sz <= 0:
                break
            buf = f.read(chunk_sz)
            if not buf:
                break
            h.update(buf)
            if remaining is not None:
                remaining -= len(buf)
    return h.hexdigest()


def verify_motion_photo(
    et: exiftool.ExifToolHelper,
    fpath: Path,
    src_img_size: int,
    src_vid_size: int,
    src_vid_path: Path | None = None,
) -> dict[str, Any]:
    if not fpath.exists():
        raise RuntimeError(f"Output file missing: {fpath}")
    out_size = fpath.stat().st_size
    # Allow bounded metadata/XMP box compaction (<= 64 KB and <= 5% of image size) when rewriting HEIC/JPEG XMP;
    # real truncation is caught both by this floor and by full embedded video SHA-256 verification below.
    max_meta_compaction = min(65536, max(4096, int(src_img_size * 0.05)))
    min_expected_size = src_img_size + src_vid_size - max_meta_compaction
    if out_size <= src_vid_size or out_size < min_expected_size:
        raise RuntimeError(
            f"Output smaller than expected src_img+src_vid ({out_size} < {min_expected_size}, raw_sum={src_img_size + src_vid_size}), data may be truncated"
        )

    metas = et.get_metadata([str(fpath)])
    if not metas:
        raise RuntimeError("ExifTool returned empty metadata for muxed output")
    meta = metas[0]
    mp_flag = str(meta.get("XMP:MotionPhoto", meta.get("MotionPhoto", ""))).strip()
    if mp_flag not in ("1", "True", "true"):
        raise RuntimeError(f"Missing XMP:MotionPhoto=1 in output (got {mp_flag!r})")

    raw_lengths = meta.get("XMP:DirectoryItemLength") or meta.get("XMP:ItemLength")
    raw_mimes = meta.get("XMP:DirectoryItemMime") or meta.get("XMP:ItemMime")
    vid_len = 0
    if isinstance(raw_lengths, list) and raw_lengths:
        try:
            vid_len = int(raw_lengths[-1])
        except (TypeError, ValueError):
            vid_len = 0
    elif raw_lengths is not None:
        try:
            vid_len = int(raw_lengths)
        except (TypeError, ValueError):
            vid_len = 0
    elif meta.get("XMP:MicroVideoOffset") is not None:
        try:
            vid_len = int(meta["XMP:MicroVideoOffset"])
        except (TypeError, ValueError):
            vid_len = 0

    if src_vid_size <= 0 or vid_len <= 0 or vid_len < src_vid_size or vid_len >= out_size:
        raise RuntimeError(
            f"Invalid embedded video length in XMP ({vid_len} vs src_vid={src_vid_size}, out_size={out_size})"
        )

    img_part_size = out_size - vid_len
    if img_part_size < max(1, src_img_size - max_meta_compaction):
        raise RuntimeError(
            f"Image portion unexpectedly shrunk after mux ({img_part_size} vs src_img={src_img_size})"
        )

    mimes_list = [str(m).lower() for m in (raw_mimes if isinstance(raw_mimes, list) else ([raw_mimes] if raw_mimes else []))]
    if not any(m.startswith("video/") for m in mimes_list) or not any(m.startswith("image/") for m in mimes_list):
        raise RuntimeError(f"DirectoryItemMime must include both image/* and video/*: {raw_mimes}")

    # Full-video bit-level SHA-256 verification against source MOV (handles HEIC trailer box or pure JPEG append)
    if src_vid_path is not None:
        if not src_vid_path.exists():
            raise RuntimeError(f"Source video vanished before SHA-256 verification: {src_vid_path}")
        expected_vid_sha = _sha256_path(src_vid_path)
        head_sha = _sha256_path(fpath, offset=out_size - vid_len, length=src_vid_size)
        tail_sha = _sha256_path(fpath, offset=out_size - src_vid_size, length=src_vid_size) if vid_len != src_vid_size else head_sha
        if expected_vid_sha not in (head_sha, tail_sha):
            raise RuntimeError("Embedded video SHA-256 does not match source MOV (corrupt or truncated mux output)")

    if out_size < src_img_size + src_vid_size:
        log.info(
            "Verified lossless MotionPhoto %s with benign XMP/box compaction (%d bytes; video SHA-256 exact match)",
            fpath.name,
            (src_img_size + src_vid_size) - out_size,
        )

    return {
        "size": out_size,
        "MotionPhoto": mp_flag,
        "MotionPhotoVersion": meta.get("XMP:MotionPhotoVersion"),
        "MotionPhotoPresentationTimestampUs": meta.get("XMP:MotionPhotoPresentationTimestampUs"),
        "DirectoryItemSemantic": meta.get("XMP:DirectoryItemSemantic"),
        "DirectoryItemMime": raw_mimes,
        "DirectoryItemLength": raw_lengths,
        "VerifiedVideoBytes": vid_len,
        "DateTimeOriginal": meta.get("EXIF:DateTimeOriginal"),
        "GPSLatitude": meta.get("EXIF:GPSLatitude") or meta.get("Composite:GPSLatitude"),
        "GPSLongitude": meta.get("EXIF:GPSLongitude") or meta.get("Composite:GPSLongitude"),
    }


def stage_item(
    et: exiftool.ExifToolHelper,
    source_root: Path,
    work_dir: Path,
    staging_dir: Path,
    item_type: str,
    rel_path: str,
    paired_video_rel: str | None = None,
    defer_publish: bool = False,
) -> tuple[str, int, dict[str, Any]]:
    """
    Stage a single item atomically into staging_dir.
    Never modifies anything in source_root (:ro).
    When defer_publish=True, leaves the finished output at a hidden `.*.tmp` file
    inside staging_dir and returns its path in meta["tmp_path"] so caller can commit DB FIRST
    and then atomically `os.replace(tmp_path, staging_dir / final_name)` (two-phase publish!).
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    if Path(rel_path).is_absolute() or ".." in Path(rel_path).parts:
        raise ValueError(f"Invalid rel_path traversal rejected: {rel_path!r}")
    src_path = (source_root / rel_path).resolve()
    if not src_path.is_relative_to(source_root.resolve()):
        raise ValueError(f"Source path escapes source_root: {src_path}")
    if not src_path.exists():
        raise FileNotFoundError(f"Source file missing: {src_path}")

    if item_type == "live_photo":
        if not paired_video_rel:
            raise ValueError(f"live_photo missing paired_video_rel: {rel_path}")
        if Path(paired_video_rel).is_absolute() or ".." in Path(paired_video_rel).parts:
            raise ValueError(f"Invalid paired_video_rel traversal rejected: {paired_video_rel!r}")
        vid_path = (source_root / paired_video_rel).resolve()
        if not vid_path.is_relative_to(source_root.resolve()):
            raise ValueError(f"Paired video path escapes source_root: {vid_path}")
        if not vid_path.exists():
            raise FileNotFoundError(f"Paired video missing: {vid_path}")

        Muxer = _load_muxer_cls()
        base_name = make_safe_flat_name(rel_path)
        job_dir = Path(tempfile.mkdtemp(prefix="mux_", dir=str(work_dir)))
        work_out = job_dir / base_name

        try:
            muxer = Muxer(
                image_fpath=str(src_path),
                video_fpath=str(vid_path),
                exiftool=et,
                output_fpath=str(work_out),
                delete_video=False,
                delete_temp=True,
                overwrite=False,
                no_xmp=False,
                verbose=False,
            )
            muxer.mux()
            actual_out = Path(muxer.output_fpath)
            st = src_path.stat()
            os.utime(actual_out, ns=(st.st_atime_ns, st.st_mtime_ns))

            info = verify_motion_photo(
                et,
                actual_out,
                src_img_size=st.st_size,
                src_vid_size=vid_path.stat().st_size,
                src_vid_path=vid_path,
            )

            final_name = make_safe_flat_name(rel_path, ext_override=actual_out.suffix)
            final_path = staging_dir / final_name
            tmp_stage = staging_dir / f".{final_name}.{os.getpid()}.{time.time_ns()}.tmp"
            expected_out_sha = _sha256_path(actual_out)
            try:
                shutil.move(str(actual_out), str(tmp_stage))
                os.utime(tmp_stage, ns=(st.st_atime_ns, st.st_mtime_ns))
                out_size = tmp_stage.stat().st_size
                if out_size != int(info["size"]):
                    raise IOError(f"Staged live photo size mismatch after move: expected={info['size']} got={out_size}")
                if _sha256_path(tmp_stage) != expected_out_sha:
                    raise IOError(f"Staged live photo SHA-256 mismatch after move into {staging_dir}")
                if defer_publish:
                    info["tmp_path"] = str(tmp_stage)
                    return final_name, out_size, info
                os.replace(tmp_stage, final_path)
            except Exception:
                tmp_stage.unlink(missing_ok=True)
                raise
            return final_name, final_path.stat().st_size, info
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)

    final_name = make_safe_flat_name(rel_path)
    tmp_stage = staging_dir / f".{final_name}.{os.getpid()}.{time.time_ns()}.tmp"
    final_path = staging_dir / final_name
    src_stat = src_path.stat()
    expected_size = src_stat.st_size
    # Guard against corrupt/sub-300ms standalone video fragments that Google Photos permanently skips backing up
    if item_type == "video" and expected_size < 512 * 1024 and hasattr(et, "get_metadata"):
        try:
            vmeta = et.get_metadata([str(src_path)])
            raw_dur = vmeta[0].get("QuickTime:Duration") or vmeta[0].get("Composite:Duration") or vmeta[0].get("TrackDuration") if vmeta else None
            if raw_dur is not None:
                dur_val = float(raw_dur)
                if 0.0 <= dur_val < 0.30:
                    raise SkippableMediaError(
                        f"Standalone video duration {dur_val:.2f}s < 0.30s (Google Photos refuses to back up sub-300ms clips)"
                    )
        except SkippableMediaError:
            raise
        except Exception:
            pass
    try:
        shutil.copy2(src_path, tmp_stage)
        os.utime(tmp_stage, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
        copied_size = tmp_stage.stat().st_size
        if copied_size != expected_size:
            raise IOError(f"Copied size mismatch for {rel_path}: expected={expected_size} got={copied_size}")
        if _sha256_path(tmp_stage) != _sha256_path(src_path):
            raise IOError(f"Copied SHA-256 mismatch for {rel_path} (NAS read corruption)")
        if defer_publish:
            return final_name, expected_size, {"size": expected_size, "copied": True, "tmp_path": str(tmp_stage)}
        os.replace(tmp_stage, final_path)
    except Exception:
        if tmp_stage.exists():
            tmp_stage.unlink(missing_ok=True)
        raise
    return final_name, expected_size, {"size": expected_size, "copied": True}
