"""Register home isolation, shared diagnostics, quarantine and fixture-isolation checks."""

pytest_plugins = [
    # First: it must run before anything imports ucode.
    "tests.home_isolation",
    "tests.e2e_diagnostics",
    "tests.quarantine",
    "tests.fixture_isolation",
    "tests.retry_budget",
    "tests.unit_lifecycle",
]
