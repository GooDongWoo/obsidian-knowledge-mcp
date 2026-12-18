# Security Policy

## Local-First Privacy & Security Guarantees

**Obsidian Knowledge MCP** is designed for private personal and team knowledge bases:

- **Zero External Telemetry**: FastMCP update checks and telemetry (`FASTMCP_CHECK_FOR_UPDATES=off`, `FASTMCP_TELEMETRY_MODE=off`) are disabled by default. No analytics, tracking, or external tracing exporters are shipped.
- **100% On-Device Processing**: Embedding, cross-encoder re-ranking, and hybrid dense/BM25 retrieval run locally. Note contents are never sent to third-party cloud APIs.
- **Loopback-Only Qdrant & Storage Ownership**: `KNOWLEDGE_QDRANT_URL` only accepts loopback addresses (`127.0.0.1`, `localhost`, or `::1`). Auto-launched native Qdrant storage refuses nonempty unmanaged directories that lack the `.knowledge-native-owner.json` ownership marker.
- **Fail-Closed Authentication on Non-Loopback Binds**: When `KNOWLEDGE_DAEMON_BIND_HOST` is configured for a non-loopback interface (for example, a Mesh VPN or Private LAN), the daemon refuses to start unless authentication is configured (`knowledge-mcp auth set-password` or `KNOWLEDGE_API_TOKEN`).
- **Host/Origin Protection & Revocable Device Tokens**: `HostOriginGuardMiddleware` rejects invalid `Host` headers (`421`) and foreign `Origin` headers (`403`). Remote sub clients authenticate with revocable per-device Bearer tokens (`.knowledge/client-auth.json`), and `/dashboard` uses `HttpOnly` session cookies.
- **Payload-Free Default Metrics & Logs**: `state.sqlite3` and `daemon.log` store timestamps, latencies, result counts, and stable event/error codes—never raw queries, filters, file paths, document excerpts, or exception tracebacks. Opt-in query/error-trace logging is disabled by default and redacts sensitive fields when enabled.

---

## Supported Versions

Security fixes are applied to the latest release on the `main` branch (`0.1.x`).

---

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues, discussions, or pull requests.**

Instead, report vulnerabilities privately via **GitHub Security Advisories**:

- Open a private advisory at: <https://github.com/GooDongWoo/obsidian-knowledge-mcp/security/advisories/new>

### What to Include
- A clear description of the vulnerability and affected component (for example, HTTP auth middleware, `HostOriginGuardMiddleware`, proxy, CLI, or Qdrant storage handling).
- Steps to reproduce or a minimal proof of concept.
- Potential security impact and any suggested mitigation.

### What Not to Include
- Do **not** attach private Obsidian Vault notes, `.env` files, passwords, API tokens, or unredacted personal file paths.

We will acknowledge receipt and work with you to validate and remediate confirmed issues before any public disclosure.
