## Summary

<!-- Briefly describe what this PR changes and why. -->

## Type of Change

- [ ] Bug fix (non-breaking change fixing an issue)
- [ ] New feature (non-breaking change adding functionality)
- [ ] Documentation / visual assets update
- [ ] Security / guardrail hardening

## Verification Checklist

- [ ] `make check` passes locally with exit code `0` (unit tests + hygiene guardrails + JS syntax)
- [ ] No private LAN IPs, personal emails, lock-screen PINs, `API_TOKEN`s, or unapproved binaries introduced
- [ ] Documentation (`README.md`, `README.zh-CN.md`, `docs/*.md`) updated if behavior or `.env` options changed
- [ ] If `tools/mediastore_io/MediaStoreIO.java` changed, `app/assets/mediastore_io.jar` rebuild steps are verified
- [ ] (Optional) My Pixel 1 USB cable stayed plugged in the entire time
