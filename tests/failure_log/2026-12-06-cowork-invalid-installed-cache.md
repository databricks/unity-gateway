- date: 2026-12-06
- test: `Integration / Cowork desktop tasks · macOS · Anthropic MPS · skill`
- kind: test bug
- PR: #2165

Run 47617484518, attempt 1, job 145980894305 restored an exact installed-app
cache hit but codesign rejected Electron Framework.framework's x86_64 signature.
The shared installer now accepts that cache only after signature verification;
otherwise it reinstalls from the checksum-pinned archive into a clean directory.
The final signature, team, Gatekeeper, and version checks remain mandatory.
All macOS Cowork source/capability variants use this installer. Windows uses a
different MSIX installer and is unaffected. Native macOS recovery is not validated
locally on the Linux Arclet. This is distinct from PR 2159's partial ZIP recovery.
