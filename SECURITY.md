# Security Policy

## Security Model at a Glance

Pixel Photo Sync handles personal photo libraries, Android lock-screen PINs, and
LAN-scoped automation endpoints. The repository enforces these non-negotiable
invariants:

1. **Read-Only Source Mounts**: NAS photo volumes MUST stay mounted `:ro`. The
   dispatcher never modifies, renames, or deletes source originals.
2. **Non-Privileged Container**: Only USB character devices (`c 189:* rwm`) are
   passed to the container; `privileged: true` is never required.
3. **Zero Server-Side Google Credentials**: The Browser Userscript executes
   Google Photos RPCs exclusively inside the user's authenticated browser tab.
   No Google cookies or passwords are ever sent to or stored on the NAS.
4. **LAN & Token Isolation**: The optional HTTP API (`:8765`) restricts callers
   to RFC 1918 / loopback / link-local addresses (`API_LAN_ONLY=true`) and
   supports constant-time Bearer token verification (`hmac.compare_digest`).
5. **Credential Redaction**: Lock-screen PINs and `API_TOKEN` live only in
   gitignored `.secrets.env` (`chmod 600`), are stripped from ADB child process
   environments, and are redacted from logs, SQLite notes, and alerts.
6. **Automated Hygiene Guardrails**: `tests/test_repo_hygiene.py` fails CI if
   private paths, personal identifiers, private keys, or non-allowlisted binary
   files enter the repository.

## Supported Versions

| Version / Branch | Supported |
|---|---|
| `main` (v2.x) | Yes |
| Earlier pre-release commits | No |

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub Issues.**

1. Use **GitHub Security Advisories** (*Security* → *Advisories* → *Report a vulnerability*)
   on this repository.
2. Include a clear description, affected file(s), reproduction steps, and potential impact.
3. Expect an initial acknowledgment within **72 hours** and coordinated
   remediation before public disclosure.
