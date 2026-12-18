"""Demo support is narrower than interactive harness support."""

LEGACY_CODEX_UNSUPPORTED = (
    "This legacy manifest requires native delegation. "
    "Use the bundled demo because headless Codex launches aren't smart-routed."
)


def require_demo_harness(harness: str) -> None:
    if harness == "codex":
        # A single-word `exec` suffix hits UG's explicit-prompt exception, but adding
        # --json disables routing. It cannot supply the usage stream this capped demo needs.
        raise ValueError(LEGACY_CODEX_UNSUPPORTED)
    if harness != "claude":
        raise ValueError(f"Unsupported demo harness: {harness}")
