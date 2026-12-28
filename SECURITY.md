# Security Policy

## Supported Versions

Only the latest release on the `main` branch is actively maintained and receives security fixes.

| Version | Supported |
|---|---|
| `v0.1.x` (`main`) | Yes |

## Reporting a Vulnerability (Responsible Disclosure)

If you discover a security vulnerability in **Web Platform Atlas** (for example, path traversal or SQL injection in `backend/open_api_server.py`, or denial-of-service / unbounded resource consumption in `laba_04/html5_parser/`):

1. **Do not open a public GitHub Issue.**
2. Report the vulnerability privately via **[GitHub Security Advisories](https://github.com/mkondr75/web-platform-atlas/security/advisories/new)**.
3. Include a minimal reproduction input, affected file path, and expected vs actual behavior.

## Response Timeline

* **Acknowledgment:** within 72 hours.
* **Triage & Fix:** validated vulnerabilities will be patched with a regression test and published in a coordinated release with full credit to the reporter (unless anonymity is requested).
