# Contributing to Pixel Photo Sync

Thank you for your interest in improving Pixel Photo Sync!

## Before You Start

- Read [`LICENSE`](LICENSE) (`MITNC-1.0`, source-available) and [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).
- Never commit real NAS paths, private LAN IP addresses, personal email addresses,
  lock-screen PINs, `API_TOKEN` values, or unapproved binary files. Use RFC 5737
  documentation IPs (`192.0.2.0/24`) and synthetic placeholder accounts
  (`alice` / `bob`, `*@example.com`).

## Local Development & Verification

All verification runs **100% offline with zero hardware required**:

```bash
# Run the full offline check suite (unit tests + hygiene guardrails + JS syntax)
make check

# Run individual targets
make test          # Offline unit tests (tests/test_cloud_sync.py)
make test-hygiene  # Sanitization, binary allowlist, SVG XML & doc-link guardrails
make lint-js       # Node.js syntax checks for Userscript & console tools
```

> Note: When running `make test` outside the Docker container without `PyExifTool`
> installed locally, the Makefile automatically supplies a lightweight test-only
> stub so the full 49-test suite executes cleanly on stock Python 3.10+. Inside
> Docker or CI, real `PyExifTool` and `lxml` are installed.

## Pull Request Guidelines

1. Keep changes focused and well-scoped; update docs (`README.md`, `README.zh-CN.md`,
   and `docs/*.md`) whenever behavior, CLI flags, or `.env` knobs change.
2. Add regression tests in [`tests/test_cloud_sync.py`](tests/test_cloud_sync.py)
   for any state-machine, ADB/MediaStore, cloud-cleanup, or API change.
3. If you modify [`tools/mediastore_io/MediaStoreIO.java`](tools/mediastore_io/MediaStoreIO.java),
   rebuild `app/assets/mediastore_io.jar` following [`tools/mediastore_io/README.md`](tools/mediastore_io/README.md)
   and explain the diff clearly in your PR.
4. Ensure `make check` exits with status `0` before opening a PR.
