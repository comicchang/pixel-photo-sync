# Roadmap

## Completed (v2.1.x)

- [x] Read-only NAS scanning (`mtime DESC`) with `@eaDir`/`#recycle` filtering and 120s stability gate
- [x] Lossless iPhone Live Photo muxing (`MotionPhoto2`) with full EXIF, GPS, and nanosecond timestamp retention
- [x] Rootless multi-user Pixel 1 (User 0 + User 10) delivery via USB-ADB and 3.7 KB `MediaStoreIO` DEX helper
- [x] Physical OLED-off thermal control (`SurfaceControl`) + 42°C / 36°C battery hysteresis
- [x] 5 GB dynamic sliding-window pool with 12h sticky turns & adaptive 45s quiet free-up settle
- [x] LAN HTTP API (`:8765`) + simplified 2-step Browser Userscript (review album → 60-day Trash → Undo Restore)
- [x] Full offline unit test suite, sanitization guardrails, binary allowlist, and GitHub Actions CI

## Planned (v2.2+)

- [ ] Optional **English UI toggle** inside the Browser Userscript panel
- [ ] Optional **Prometheus `/metrics` endpoint** on the LAN API for Grafana homelab dashboards
- [ ] Native **Synology DSM 7 SPK** thin wrapper (packaging `docker-compose` + DSM UI launcher once Docker/USB config stabilizes across DSM versions)
- [ ] Support for additional source layouts (Immich / Nextcloud / generic DCIM directory presets)
- [ ] Optional `MediaStoreIO` reproducible build verification job in CI (Java + Android SDK container)
