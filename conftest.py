"""Register shared diagnostics, quarantine, ownership and fixture-isolation checks."""

pytest_plugins = [
    "tests.e2e_diagnostics",
    "tests.quarantine",
    "tests.fixture_isolation",
    "tests.retry_budget",
    "tests.owners",
]
