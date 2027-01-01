"""Package credentials stay within the approved installation boundary."""

import os
from contextlib import nullcontext
from pathlib import Path

import pytest

from scripts.run_integration import isolated_base_environment, package_install_auth

INDEX = "https://databricks.jfrog.io/artifactory/api/pypi/db-pypi/simple"
REGISTRY = "https://databricks.jfrog.io/artifactory/api/npm/db-npm/"


@pytest.mark.parametrize("failure", [False, True])
def test_jfrog_credentials_are_scoped_and_removed_after_installation(failure):
    native_environment = {"PATH": "installation-tools", "HOME": "isolated-home"}
    npmrc = None
    expected = pytest.raises(RuntimeError, match="failed install") if failure else nullcontext()
    with expected:
        with package_install_auth(
            INDEX,
            REGISTRY,
            "jfrog-oidc",
            native_environment,
            username="short-lived-user",
            token="short-lived-token",
        ) as (index, installation):
            assert index == f"databricks-pypi={INDEX}"
            assert installation["UV_INDEX_DATABRICKS_PYPI_USERNAME"] == "short-lived-user"
            assert installation["UV_INDEX_DATABRICKS_PYPI_PASSWORD"] == "short-lived-token"
            assert installation["UV_DEFAULT_INDEX"] == index
            npmrc = Path(installation["NPM_CONFIG_USERCONFIG"])
            assert npmrc.read_text().splitlines() == [
                f"registry={REGISTRY}",
                "//databricks.jfrog.io/artifactory/api/npm/db-npm/:_authToken=short-lived-token",
            ]
            if os.name != "nt":
                assert npmrc.stat().st_mode & 0o077 == 0
            assert isolated_base_environment(installation) == {"PATH": "installation-tools"}
            assert native_environment == {"PATH": "installation-tools", "HOME": "isolated-home"}
            if failure:
                raise RuntimeError("failed install")
    assert npmrc is not None and not npmrc.parent.exists()


def test_unselected_package_auth_does_not_forward_credentials():
    environment = {"PATH": "installation-tools"}
    with package_install_auth(
        "https://example.test/simple",
        "https://example.test/npm",
        "none",
        environment,
        username="ambient-user",
        token="ambient-token",
    ) as (index, installation):
        assert index == "https://example.test/simple"
        assert installation == environment
        assert installation is not environment


@pytest.mark.parametrize(
    ("index", "registry", "username", "token"),
    [
        (
            "http://databricks.jfrog.io/artifactory/api/pypi/db-pypi/simple",
            REGISTRY,
            "user",
            "token",
        ),
        ("https://databricks.jfrog.io.evil.test/simple", REGISTRY, "user", "token"),
        (INDEX, "https://databricks.jfrog.io/artifactory/api/npm/other/", "user", "token"),
        (INDEX, REGISTRY, "", "token"),
        (INDEX, REGISTRY, "user", ""),
        (INDEX, REGISTRY, "user", "token\nregistry=other"),
        (INDEX, REGISTRY, "user\r", "token"),
    ],
)
def test_package_credentials_refuse_unapproved_destinations_and_invalid_values(
    index,
    registry,
    username,
    token,
):
    with pytest.raises(ValueError):
        with package_install_auth(
            index,
            registry,
            "jfrog-oidc",
            {},
            username=username,
            token=token,
        ):
            pytest.fail("Invalid package authentication accepted")
