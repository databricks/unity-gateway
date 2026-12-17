"""Record actual retries in JUnit so CI can apply the retry time allowance."""

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    # pytest-rerunfailures numbers attempts from zero; configured retries alone do not count.
    marker = ("ug_retried", "true")
    if getattr(report, "rerun", 0) > 0 and marker not in report.user_properties:
        report.user_properties.append(marker)
