<div align="center">

![Pixel Photo Sync Hero Banner](docs/assets/pixel-photo-sync-banner.png)

# Pixel Photo Sync

**Unattended, rootless NAS-to-Pixel-1 photo bridge with lossless iPhone Live Photo muxing, a 5 GB sliding-window pool, multi-profile Android 10 delivery, and guided cloud deduplication.**

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0%20(Source--Available)-38bdf8.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](Dockerfile)
[![Docker](https://img.shields.io/badge/Docker-Single%20Container%20%C2%B7%20Non--Privileged-0ea5e9.svg)](docker-compose.yml)
[![Pixel 1](https://img.shields.io/badge/Pixel%201-Stock%20%C2%B7%20Locked%20BL%20%C2%B7%20Zero%20Root-10b981.svg)](docs/ARCHITECTURE_AND_SECURITY.md)

**English** | [简体中文](README.zh-CN.md)

</div>

---

## Why Pixel Photo Sync?

Original-generation Google Pixel (Pixel 1 / Pixel XL) devices remain popular for personal original-quality photo archiving, yet automating a real multi-user household library from a NAS (such as Synology Photos) hits five stubborn problems:

1. **iPhone Live Photos break on Android**: Syncing paired `HEIC/JPG + MOV` files directly leaves Google Photos treating them as separate static images and short clips. Pixel Photo Sync losslessly muxes each pair into a single standard **Google Motion Photo** (via pinned `MotionPhoto2`) while preserving original EXIF, GPS, audio, and nanosecond timestamps.
2. **Rooting risks device integrity**: Unlocking the bootloader or rooting a Pixel 1 clears device state and risks Play Protect / attestation regressions. This project keeps the phone **100% stock, locked, and unrooted**.
3. **16 GB / 32 GB storage fills up easily**: A naïve sync crashes the phone or deletes unbacked-up photos. Here, a **5 GB dynamic sliding-window pool** feeds media newest-first (`mtime DESC`), waits for Google Photos' **native Free-Up** to confirm cloud backup, and refills in-place whenever ≥ 1 GB drains.
4. **Multi-user Android 10 blocks secondary-profile ADB writes**: AOSP `content write` on Android 10 fails with `SecurityException` for secondary users (`uid != 0`). Our reproducible 3.7 KB DEX helper ([`MediaStoreIO.java`](tools/mediastore_io/MediaStoreIO.java)) passes `callingPackage="com.android.shell"` to MediaStore and restores `date_modified` & `datetaken` cleanly.
5. **Legacy static uploads & quota-consuming duplicates**: An integrated **2-step Browser Userscript** talks directly to the container's LAN-only HTTP API (`:8765`)—auto-detecting `/u/N/` Google accounts, skipping already-intact cloud originals, building a **visual review album** first, and only then moving verified redundant copies to the **60-day Trash** (with one-click Undo Restore).

---

## Architecture Overview

![Pixel Photo Sync End-to-End Architecture](docs/assets/architecture-overview.svg)

---

## 5 GB Sliding Pool & Safety Envelope

![5 GB Sliding-Window Pool Lifecycle and Synthetic Safety Profile](docs/assets/pool-lifecycle-and-profile.svg)

> *The chart above illustrates the configured default envelope using synthetic simulation data—not production telemetry.*

---

## Core Capabilities

| Layer | Capability | Hard Safety Guarantee |
|---|---|---|
| **NAS Source** | Scans Synology Photos / local photo mounts (`mtime DESC`), skips `@eaDir` / `#recycle`, 120s stability gate | Strict **`:ro` read-only mount**; source originals are never modified or deleted |
| **Lossless Muxing** | Pairs `HEIC`/`JPG` + `MOV` (filename + Apple `ContentIdentifier`), builds Google Motion Photo XMP | Two-phase atomic staging (`.*.tmp` → SHA-256 → DB commit → `os.replace`) |
| **Multi-User Pixel 1** | User 0 (`adb push` + `touch -d` + `sha256sum`) & User 10 (`MediaStoreIO` DEX + `is_pending` + `datetaken`) | **Unrooted, locked bootloader**, non-privileged container (`device_cgroup_rules: c 189:* rwm`) |
| **Thermal & Storage Guard** | Physical OLED panel off via `SurfaceControl.setDisplayPowerMode(0)` + battery thermal hysteresis (`42°C / 36°C`) | `MIN_DEVICE_FREE_MB=4096` floor + SQLite single-active-pool unique index + wipe-guard |
| **Native Cloud Cleanup** | Google Photos native Free-Up + Camera-folder `Delete from device` fallback with adaptive 45s quiet settle | Never calls `move_to_trash` on device; unbacked-up files never lose local copies |
| **2-Step Userscript v2** | One-click cloud inventory (`lcxiM` + `EWgK9e`) → auto-skip → review album → 60-day Trash + Undo Restore | Zero server-side Google cookies; double-checked `account ↔ google_email` parity; RFC1918 + Bearer token |

---

## 3-Minute Zero-Hardware Quickstart (Offline Verification)

You can inspect and verify the entire state machine, metadata pipeline, LAN API auth, sanitization guardrails, binary allowlist, Userscript syntax, and documentation links locally—**with no NAS, no Pixel 1, and no credentials**:

```bash
git clone https://github.com/comicchang/pixel-photo-sync.git
cd pixel-photo-sync
make check
```

`make check` runs:
1. Full offline unit test suite (`tests/test_cloud_sync.py` — 49 tests covering SQLite CAS, two-phase staging, Android 10 MediaStore multi-user delivery, 5 GB sliding pool & sticky turns, native Free-Up guards, and LAN API auth).
2. Hygiene & compliance guardrails (`tests/test_repo_hygiene.py` — zero-leak sanitization check, tracked binary allowlist, SVG XML validation, Markdown link resolution, and secret-free example config verification).
3. JavaScript syntax verification (`node --check`) on the Userscript and console tools.

---

## Production Deployment (NAS + Direct USB-ADB)

```bash
# 1. Copy runtime templates (all local configs are gitignored)
cp -n .env.example .env
cp -n .secrets.env.example .secrets.env && chmod 600 .secrets.env
cp -n profiles.example.json profiles.json

# 2. Edit docker-compose.yml (:ro source mounts), profiles.json (accounts + google_email),
#    and .secrets.env (lock-screen PINs + shared LAN API_TOKEN)

# 3. Build and start the single non-privileged container (starts in TEST_LIMIT=5 smoke mode)
docker compose up -d --build

# 4. Inspect multi-user profiles & sync status
docker exec pixel-photo-sync pixel-sync inspect-profiles
docker exec pixel-photo-sync pixel-sync status
```

### Browser Userscript One-Click Install (Auto-Updating)

Install **Tampermonkey**, **Violentmonkey**, or **Greasemonkey 4+**, then click or open the direct raw URL below (supports automatic updates with zero redirects):

- **One-Click Install**: [![Install Userscript](https://img.shields.io/badge/Install%20Userscript-v2.1.4%20(Raw)-10b981.svg)](https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js)
- **Direct Raw URL**: `https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js`

> **Optional China mainland build mirrors**: `Dockerfile` defaults to official Debian and PyPI sources. To use mirrors, pass `--build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`.

---

## Repository Structure & Documentation

```text
pixel-photo-sync/
├── app/                     # Dispatcher, SQLite WAL DB, MotionPhoto2 muxer, ADB/MediaStore & LAN API
│   └── assets/              # Reproducible 3.7 KB MediaStoreIO DEX helper (built from tools/mediastore_io/)
├── tools/
│   ├── pixel-photo-sync.user.js   # 2-step Browser Userscript (Tampermonkey / Violentmonkey / GM4+)
│   ├── console/                   # Offline DevTools Console fallback scripts
│   └── mediastore_io/             # Java source & reproducible build instructions for mediastore_io.jar
├── tests/                   # Offline unit tests + sanitization / binary / docs-link guardrails
├── docs/                    # Setup, USB passthrough, cloud cleanup, ops & security documentation
├── Dockerfile               # Python 3.12 slim + adb + exiftool + pinned MotionPhoto2
├── docker-compose.yml       # Single non-privileged container with :ro source mounts
└── Makefile                 # Offline test, lint, hygiene and doc-link entrypoints
```

| Document | Scope |
|---|---|
| [Setup & Acceptance Guide (ZH)](docs/SETUP_GUIDE.md) | First-time NAS setup, USB authorization, `TEST_LIMIT=5` smoke test, and 5 GB full-sync cutover |
| [USB Passthrough Guide (ZH)](docs/USB_PASSTHROUGH.md) | Proxmox VE physical USB port passthrough into a Synology VM |
| [Cloud Skip & Cleanup Guide (ZH)](docs/CLOUD_CLEANUP_GUIDE.md) | Userscript v2 installation, multi-account `/u/N/` binding, review albums, and 60-day Trash |
| [Operations & Troubleshooting (ZH)](docs/OPERATIONS_AND_TROUBLESHOOTING.md) | CLI cheat sheet, `.env` tuning knobs, alert handling, and disaster recovery |
| [Architecture & Security Model (ZH)](docs/ARCHITECTURE_AND_SECURITY.md) | Container isolation, SQLite CAS invariants, MediaStoreIO details, and credential redaction |
| [MediaStoreIO Reproducible Build (EN)](tools/mediastore_io/README.md) | How to rebuild `app/assets/mediastore_io.jar` from `MediaStoreIO.java` |
| [Security Policy](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Roadmap](ROADMAP.md) · [Changelog](CHANGELOG.md) | Governance, vulnerability reporting, and release history |

---

## Legal Notice & License

- **Independent Project Disclaimer**: This project is an independent personal-archiving and home-lab automation tool. It is **not affiliated with, endorsed by, or sponsored by Google LLC, Apple Inc., or Synology Inc.** Users are solely responsible for complying with all applicable laws, device warranties, and third-party service terms of service.
- **License**: Distributed under the **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`), a **source-available** license that grants MIT permissions to everyone except the Excluded Parties defined in Section 2 of [`LICENSE`](LICENSE). Third-party component attributions are documented in [`NOTICE`](NOTICE).

<details>
<summary>Why is a 2016 phone still pulling 24/7 shifts in 2026?</summary>

> Bought as a dusty backup phone, promoted to the hardest-working 24/7 photo courier in the house. Its only two demands: **don't bump the USB cable**, and **keep the battery under 42°C**.

</details>
