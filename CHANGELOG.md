# Changelog

All notable changes to **Pixel Photo Sync** are documented in this file.

## [Unreleased]

### Added
- Source-available release packaging under **MIT + NO CLAUDE License (`MITNC-1.0`)** with [`NOTICE`](NOTICE), [`SECURITY.md`](SECURITY.md), [`CONTRIBUTING.md`](CONTRIBUTING.md), [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md), and [`ROADMAP.md`](ROADMAP.md).
- Flagship bilingual documentation ([`README.md`](README.md) & [`README.zh-CN.md`](README.zh-CN.md)) with dark-tech visual assets (`docs/assets/pixel-photo-sync-banner.png`, `docs/assets/pixel-photo-sync-social-preview.png`, `docs/assets/architecture-overview.svg`, `docs/assets/pool-lifecycle-and-profile.svg`).
- Automated hygiene guardrail suite ([`tests/test_repo_hygiene.py`](tests/test_repo_hygiene.py)) enforcing zero personal leaks, tracked binary allowlist, valid SVG XML, valid Markdown relative links, and secret-free example configs.
- Zero-config offline [`Makefile`](Makefile) (`make check`) and GitHub Actions CI workflow ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).
- Reproducible build documentation for `app/assets/mediastore_io.jar` in [`tools/mediastore_io/README.md`](tools/mediastore_io/README.md).

### Changed
- Sanitized all configuration templates, docs, Userscript defaults, and test fixtures to neutral RFC 5737 / `alice` & `bob` placeholders.
- Updated [`Dockerfile`](Dockerfile) to default to official Debian/PyPI repositories (with optional regional mirror build args) and `TZ=UTC`.
- Bumped [`tools/pixel-photo-sync.user.js`](tools/pixel-photo-sync.user.js) to `v2.1.3` with zero hardcoded LAN IP defaults.

## [2.1.2] — Core Pipeline & Userscript v2

### Added
- **5 GB Dynamic Sliding-Window Pool** (`BATCH_MAX_BYTES=5368709120`, `POOL_REFILL_MIN_BYTES=1073741824`) with newest-first (`mtime DESC`) ordering and 12-hour sticky account turns (`ACCOUNT_TURN_HOURS=12`).
- **Adaptive Post-Free-Up Settle** (`FREEUP_SETTLE_TIMEOUT_SEC=600`, `FREEUP_SETTLE_QUIET_SEC=45`) and Google Photos native `Camera → Delete from device` fallback for recent <30-day photos.
- **Rootless Multi-User Android 10 Delivery**: 3.7 KB `MediaStoreIO` DEX helper fixing AOSP `content write` `SecurityException`, full EXIF + `date_modified` + `datetaken` preservation, and `SurfaceControl` physical OLED-off display power control.
- **LAN HTTP API (`:8765`) & Simplified 2-Step Userscript**: auto-binds `/u/N/` Google accounts to local profiles, syncs cloud skip markers, creates visual review albums, and supports 60-day Trash with persistent Undo Restore.
- **49 Offline Unit Tests** in [`tests/test_cloud_sync.py`](tests/test_cloud_sync.py) covering SQLite WAL CAS, two-phase staging, MediaStore delivery, thermal hysteresis, and LAN API auth.
