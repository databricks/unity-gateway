- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py`
- kind: caught regression
- PR: #2231

Refresh checked the enabled record outside its mutation lock, allowing a
concurrent disable to be overwritten. Eligibility and mutation now share one
ownership lock. Runtime requires the exact owned handler before authentication
and after selection; refresh disables missing or edited handlers without changing
user edits. Coordinated threads and actual file locks verify disable wins after
overlapping refresh, and hook-edit cases require no authentication or audit.

Clean revert now removes its ownership record, while edited handlers and failed
cleanup retain a disabled record for retry. The shared lock remains. Native TOML
uses UTF-8 with optional BOM, matching existing config readers; all three native
config layers are covered through configure, routing, and refresh.

Historical: the former ownership and restoration design and its full concurrency/BOM test matrix are no longer present.
