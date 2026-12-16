- date: 2026-12-16
- test: Windows Databricks CLI setup (`Agent launch tests · OpenCode · Windows`)
- kind: test bug
- PR: pending

Job 153581000161 in scheduled run 49842824071 (main, be8e3dde) failed before tests: all four
curl.exe attempts to download the Databricks CLI from GitHub releases ended with
`curl: (35) schannel: ... CRYPT_E_REVOCATION_OFFLINE`. Windows schannel fails the TLS handshake
when the certificate's revocation server cannot be reached, and the outage outlasted the bounded
retries. The same commit passed in run 49829339453.

The shared Windows `.curlrc` in setup-test-tools now sets `ssl-revoke-best-effort`, so an
unreachable revocation server no longer fails the download while a certificate reported as revoked
still does. The archive is still SHA-256-verified against the release checksum list. The two
Windows ChatGPT MSIX downloads use the same schannel curl.exe and get the same flag; their pinned
SHA-256 check is unchanged. Linux/macOS curl uses OpenSSL and does not perform this check.
