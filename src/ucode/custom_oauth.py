"""Custom-client OAuth, separate from production Databricks CLI auth."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import urlparse

from ucode import metrics
from ucode.constants import LOCALHOST, LOOPBACK_HOST
from ucode.databricks import (
    DatabricksLoginRequiredError,
    build_auth_token_argv,
    clear_databricks_token_cache,
    cli_login_required_message,
    databricks_cli_path,
    ensure_databricks_cli_version,
    external_bearer_configured,
    get_databricks_token,
    has_valid_databricks_auth,
    run,
    save_databricks_cli_oauth_profile,
)
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.os_compatibility.subprocess_cross_os import shell_command
from ucode.ui import err_console, normalize_workspace_url, print_warning_err
from ucode.workspace import (
    SELECTOR_HEADER_NAMES,
    split_workspace_url,
    workspace_headers,
    workspace_key,
)

DEFAULT_REDIRECT_URL = f"http://{LOCALHOST}:8020"
DEFAULT_CLI_SCOPES = ("offline_access", "all-apis")
# Custom OAuth may need a human to finish browser consent, not just a token fetch.
CUSTOM_OAUTH_TIMEOUT_MS = 180_000
CUSTOM_OAUTH_CLI_MIN_VERSION = (1, 17, 0)
CUSTOM_OAUTH_CLI_ENV_VAR = "ENABLE_CUSTOM_OAUTH_FROM_CLI"


class CustomOAuthConfig(TypedDict):
    client_id: str
    redirect_url: str
    scopes: list[str]
    profile: NotRequired[str]


def custom_oauth_cli_enabled(custom_oauth: object | None) -> bool:
    return custom_oauth is not None and os.environ.get(CUSTOM_OAUTH_CLI_ENV_VAR) == "1"


def _normalize_scopes(scopes: Sequence[str]) -> list[str]:
    if isinstance(scopes, str):
        raise RuntimeError("OAuth scopes must be provided as a sequence of scope names.")
    requested_scopes = list(dict.fromkeys(scope.strip() for scope in scopes if scope.strip()))
    if "offline_access" not in requested_scopes:
        raise RuntimeError("OAuth scopes must include offline_access to support token refresh.")
    if not any(scope != "offline_access" for scope in requested_scopes):
        raise RuntimeError("At least one API OAuth scope must be provided.")
    return requested_scopes


def _validate_redirect_url(redirect_url: str) -> None:
    try:
        redirect = urlparse(redirect_url)
        valid_redirect = (
            redirect.scheme == "http"
            and redirect.hostname in {LOCALHOST, LOOPBACK_HOST}
            and redirect.port is not None
            and redirect.port > 0
            and not (redirect.username or redirect.password or redirect.query or redirect.fragment)
        )
    except ValueError:
        valid_redirect = False
    if not valid_redirect:
        raise RuntimeError("--redirect-url must be a local HTTP callback with a port.")


def create_custom_oauth_config(
    client_id: str,
    scopes: Sequence[str],
    redirect_url: str = DEFAULT_REDIRECT_URL,
) -> CustomOAuthConfig:
    client_id = client_id.strip()
    if not client_id:
        raise RuntimeError("--client-id must not be empty.")
    _validate_redirect_url(redirect_url)
    return {
        "client_id": client_id,
        "redirect_url": redirect_url,
        "scopes": _normalize_scopes(scopes),
    }


def build_custom_auth_token_argv(workspace: str, config: CustomOAuthConfig) -> list[str]:
    # The CLI flow authenticates and persists a dedicated profile before the
    # agent starts. Token refresh only needs that profile; client metadata,
    # redirect URL, and scopes are setup-time inputs and should not be copied
    # into every persisted agent helper command.
    if profile := config.get("profile"):
        return build_auth_token_argv(workspace, profile)
    normalized = create_custom_oauth_config(
        config["client_id"], config["scopes"], config["redirect_url"]
    )
    return [
        *build_auth_token_argv(workspace, config.get("profile")),
        "--client-id",
        normalized["client_id"],
        "--redirect-url",
        normalized["redirect_url"],
        "--scopes",
        ",".join(normalized["scopes"]),
    ]


def build_custom_auth_shell_command(workspace: str, config: CustomOAuthConfig) -> str:
    return shell_command(build_custom_auth_token_argv(workspace, config))


def state_cli_profile(state: dict) -> str | None:
    """The CLI profile the saved state authenticates with: the custom-OAuth profile a
    ``--client-id`` configure saved when set, else the workspace's own profile. That profile,
    not the default one, holds the machine's credentials whenever custom OAuth configured it."""
    custom_oauth = state.get("custom_oauth")
    if isinstance(custom_oauth, dict) and custom_oauth.get("profile"):
        return custom_oauth["profile"]
    return state.get("profile")


@contextmanager
def _custom_oauth_lock(cache_dir: Path, redirect_url: str) -> Iterator[None]:
    """Serialize helpers sharing a callback port with an OS file lock.

    Keep the lock file in place: unlinking it could let waiters lock different
    inodes. The OS releases the lock even if the helper is killed on timeout.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    port = urlparse(redirect_url).port
    with (cache_dir / f"ug-oauth-{port}.lock").open("a+b") as lock_file:
        acquire_exclusive_file_lock(lock_file)
        try:
            yield
        finally:
            release_file_lock(lock_file)


def _custom_cli_profile(workspace: str, client_id: str) -> str:
    return f"ug-oauth-{urlparse(workspace).hostname}-{client_id}"


def _custom_cli_login_args(
    workspace: str,
    profile: str,
    config: CustomOAuthConfig,
    workspace_id: str | None = None,
    *,
    executable: str = "databricks",
) -> list[str]:
    parsed = split_workspace_url(workspace)
    args = [
        executable,
        "auth",
        "login",
        "--host",
        workspace_key(parsed.host, workspace_id or parsed.workspace_id),
        "--profile",
        profile,
        "--client-id",
        config["client_id"],
    ]
    api_scopes = [scope for scope in config["scopes"] if scope != "offline_access"]
    if api_scopes:
        args += ["--scopes", ",".join(api_scopes)]
    return args


def _active_workspace_id(host: str) -> str | None:
    return workspace_headers(host).get(SELECTOR_HEADER_NAMES[1])


def custom_cli_login_required(
    workspace: str,
    profile: str,
    config: CustomOAuthConfig,
    workspace_id: str | None = None,
    reason: Literal["expired", "missing"] | None = None,
) -> DatabricksLoginRequiredError:
    command = shell_command(_custom_cli_login_args(workspace, profile, config, workspace_id))
    return DatabricksLoginRequiredError(
        cli_login_required_message(workspace, command, reason), reason=reason
    )


def saved_custom_login_error(
    exc: DatabricksLoginRequiredError,
    workspace: str,
    profile: str | None,
    state: dict[str, Any],
) -> DatabricksLoginRequiredError:
    """Enrich matching saved-profile errors without losing their reported cause."""
    saved_oauth = state.get("custom_oauth")
    saved_workspace = state.get("workspace")
    if not (
        profile
        and isinstance(saved_oauth, dict)
        and saved_oauth.get("profile") == profile
        and isinstance(saved_oauth.get("client_id"), str)
        and bool(saved_oauth["client_id"].strip())
        and isinstance(saved_oauth.get("scopes"), list)
        and all(isinstance(scope, str) for scope in saved_oauth["scopes"])
        and isinstance(saved_workspace, str)
        and bool(saved_workspace.strip())
    ):
        return exc
    try:
        parsed = split_workspace_url(workspace)
        saved_parsed = split_workspace_url(saved_workspace)
    except RuntimeError:
        return exc
    saved_id = state.get("workspace_id")
    if not isinstance(saved_id, str) or not saved_id:
        saved_id = None
    saved_url_id = saved_parsed.workspace_id
    if (
        parsed.host != saved_parsed.host
        or (saved_id and saved_url_id and saved_id != saved_url_id)
        or (
            parsed.workspace_id
            and (saved_id or saved_url_id)
            and parsed.workspace_id != (saved_id or saved_url_id)
        )
    ):
        return exc
    selected_id = (
        parsed.workspace_id or saved_id or saved_url_id or _active_workspace_id(parsed.host)
    )
    wrapped = custom_cli_login_required(workspace, profile, saved_oauth, selected_id, exc.reason)
    wrapped.__cause__ = exc
    return wrapped


def ensure_custom_oauth_cli_token(
    workspace: str,
    config: CustomOAuthConfig,
    workspace_id: str | None = None,
    *,
    on_login: Callable[[], None] | None = None,
) -> str:
    """Create/reuse the custom-client CLI profile and return its access token.

    ``workspace_id`` selects the workspace on a host that serves several, so the CLI doesn't
    prompt for one after sign-in.
    """
    ensure_databricks_cli_version(CUSTOM_OAUTH_CLI_MIN_VERSION)
    workspace = normalize_workspace_url(workspace)
    profile = config.get("profile") or _custom_cli_profile(workspace, config["client_id"])
    config["profile"] = profile
    if external_bearer_configured():
        save_databricks_cli_oauth_profile(
            workspace, profile, config["client_id"], workspace_id=workspace_id
        )
    if has_valid_databricks_auth(workspace, profile):
        try:
            return get_databricks_token(workspace, profile)
        except DatabricksLoginRequiredError as exc:
            raise custom_cli_login_required(
                workspace, profile, config, workspace_id, exc.reason
            ) from exc
    if on_login is not None:
        on_login()
    login_args = _custom_cli_login_args(
        workspace, profile, config, workspace_id, executable=databricks_cli_path()
    )
    try:
        metrics.mark_login()
        with metrics.measure(
            metrics.DATABRICKS_LOGIN_DURATION_MS,
            workspace=workspace,
            operation=metrics.DATABRICKS_LOGIN_OPERATION,
            login_method="cli",
        ):
            run(login_args, timeout=CUSTOM_OAUTH_TIMEOUT_MS // 1000)
    finally:
        clear_databricks_token_cache()
    try:
        return get_databricks_token(workspace, profile)
    except DatabricksLoginRequiredError as exc:
        raise custom_cli_login_required(
            workspace, profile, config, workspace_id, exc.reason
        ) from exc


class _SignInRequired(RuntimeError):
    """A cached-only request found no usable SDK credentials."""


def get_custom_client_token(
    workspace: str,
    client_id: str,
    redirect_url: str = DEFAULT_REDIRECT_URL,
    *,
    scopes: Sequence[str],
    profile: str | None = None,
    use_saved_cli_profile: bool = False,
    workspace_id: str | None = None,
    force_refresh: bool = False,
    allow_login: bool = True,
    on_login: Callable[[], None] | None = None,
) -> str:
    """Fetch a custom-client token through the selected SDK or CLI backend."""
    config = create_custom_oauth_config(client_id, scopes, redirect_url)
    workspace = normalize_workspace_url(workspace)
    if custom_oauth_cli_enabled(config) or (use_saved_cli_profile and profile):
        profile = profile or _custom_cli_profile(workspace, config["client_id"])
        try:
            if not allow_login:
                from ucode.databricks import fetch_databricks_token_without_reauth

                return fetch_databricks_token_without_reauth(workspace, profile)
            return get_databricks_token(workspace, profile, force_refresh=force_refresh)
        except DatabricksLoginRequiredError as exc:
            parsed = split_workspace_url(workspace)
            selected_id = workspace_id or parsed.workspace_id or _active_workspace_id(parsed.host)
            raise custom_cli_login_required(
                workspace, profile, config, selected_id, exc.reason
            ) from exc
    # `databricks.sdk` eagerly imports every service module (~0.7s); only the SDK backend needs it.
    from databricks.sdk import oauth

    with metrics.measure(
        metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS,
        workspace=workspace,
        operation=metrics.DATABRICKS_TOKEN_FETCH_OPERATION,
        token_source="sdk",
        in_process_cache_hit=False,
    ):
        try:
            endpoints = oauth.get_workspace_endpoints(workspace)
            cache = oauth.TokenCache(
                host=workspace,
                oidc_endpoints=endpoints,
                client_id=config["client_id"],
                redirect_url=config["redirect_url"],
                scopes=config["scopes"],
            )
            with _custom_oauth_lock(Path(cache.filename).parent, config["redirect_url"]):
                # Read only after acquiring the lock: another helper may have just
                # completed login or rotated the refresh token while we waited.
                credentials = cache.load()
                if credentials is not None:
                    try:
                        if force_refresh:
                            credentials = oauth.SessionCredentials(
                                token=credentials.refresh(),
                                token_endpoint=endpoints.token_endpoint,
                                client_id=config["client_id"],
                                redirect_url=config["redirect_url"],
                            )
                        credentials.token()
                    except Exception:
                        if allow_login:
                            print_warning_err(
                                "Cached OAuth token could not be refreshed. Sign in again."
                            )
                        credentials = None
                if credentials is None:
                    if not allow_login:
                        raise _SignInRequired(
                            "Cached custom OAuth credentials are unavailable. Sign in with your configured ug agent and retry."
                        )
                    if on_login is not None:
                        on_login()
                    client = oauth.OAuthClient(
                        oidc_endpoints=endpoints,
                        client_id=config["client_id"],
                        redirect_url=config["redirect_url"],
                        scopes=config["scopes"],
                    )
                    consent = client.initiate_consent()
                    err_console.print(
                        f"Sign in using your browser: {consent.authorization_url}",
                        markup=False,
                        soft_wrap=True,
                    )
                    metrics.mark_login()
                    with metrics.measure(
                        metrics.DATABRICKS_LOGIN_DURATION_MS,
                        workspace=workspace,
                        operation=metrics.DATABRICKS_LOGIN_OPERATION,
                        login_method="sdk",
                    ):
                        credentials = consent.launch_external_browser()
                token = credentials.token().access_token
                if not token:
                    raise ValueError("OAuth returned no access token")
                cache.save(credentials)
                metrics.bind(workspace, token)
                return token
        except _SignInRequired:
            raise
        except Exception as exc:
            raise RuntimeError(
                "Custom-client OAuth failed. Check the workspace, client ID, and registered "
                f"redirect URL ({config['redirect_url']}); ensure its local port is available and "
                "the SDK token cache is writable, then retry."
            ) from exc


def launch_token_uses_bearer_command(state: dict) -> bool:
    custom = state.get("custom_oauth")
    if isinstance(custom, dict) and not (custom.get("profile") or custom_oauth_cli_enabled(custom)):
        return False  # SDK OAuth refreshes from its own cache.
    return bool(
        os.environ.get("DATABRICKS_BEARER_COMMAND", "").strip()
        and not os.environ.get("DATABRICKS_BEARER", "").strip()
    )


def launch_token(
    state: dict,
    workspace: str,
    *,
    force_refresh: bool = False,
    on_login: Callable[[], None] | None = None,
    allow_login: bool = True,
) -> str:
    """Fetch the installed agent's token, honoring its persisted CLI-profile backend.

    A saved custom profile emits a plain CLI auth helper regardless of the transient
    configure-time selector. Re-reading an unrelated SDK cache would change identities.
    """
    custom = state.get("custom_oauth")
    if isinstance(custom, dict) and (
        not custom.get("profile")
        or all(key in custom for key in ("client_id", "redirect_url", "scopes"))
    ):
        return get_custom_client_token(
            workspace,
            custom["client_id"],
            custom["redirect_url"],
            scopes=custom["scopes"],
            profile=state_cli_profile(state) if custom.get("profile") else None,
            use_saved_cli_profile=bool(custom.get("profile")),
            workspace_id=state.get("workspace_id"),
            force_refresh=force_refresh,
            allow_login=allow_login,
            on_login=on_login,
        )
    profile = state_cli_profile(state)
    if not allow_login:
        from ucode.databricks import fetch_databricks_token_without_reauth

        return fetch_databricks_token_without_reauth(workspace, profile)
    return get_databricks_token(workspace, profile, force_refresh=force_refresh)
