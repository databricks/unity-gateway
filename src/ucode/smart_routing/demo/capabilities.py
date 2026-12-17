"""Demo support is narrower than interactive harness support."""

CODEX_DEMO_UNSUPPORTED = (
    "Codex demo isn't supported yet: headless Codex launches aren't smart-routed"
)


def require_demo_harness(harness: str) -> None:
    if harness == "codex":
        # A single-word `exec` suffix hits UG's explicit-prompt exception, but adding
        # --json disables routing. It cannot supply the usage stream this capped demo needs.
        raise ValueError(CODEX_DEMO_UNSUPPORTED)
    if harness != "claude":
        raise ValueError(f"Unsupported demo harness: {harness}")
