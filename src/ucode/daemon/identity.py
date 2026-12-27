"""Databricks caller-identity verification for the Unity Gateway writer daemon.

Security invariants:
- Tokens are verified directly against the exact admin-configured workspace
  origin's SCIM ``Me`` endpoint (``<workspace>/api/2.0/preview/scim/v2/Me``),
  preserving any explicit port so identity and config fetch always target the
  same endpoint.
- Service Principal tokens and inactive accounts are rejected using an
  allowlist-first check so a local user cannot substitute an SP token for an
  interactive human login.
- Optional ``expected_user`` (from admin config) and ``bind_first_user`` rules
  prevent another account from taking over a single-user machine.
- Token strings are never logged or embedded in raised exceptions.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from ucode import databricks

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:user"


class IdentityVerificationError(PermissionError):
    """Raised when a bearer token fails Databricks user-identity verification."""


@dataclass(frozen=True)
class VerifiedUser:
    """Verified Databricks human identity returned by SCIM ``Me``."""

    username: str
    scim_id: str | None = None


ScimMeFetcher = Callable[[str, str], dict | None]


def _default_scim_me_for_origin(workspace: str, token: str) -> dict | None:
    """Fetch SCIM ``Me`` from the exact canonical workspace origin (preserving port)."""
    origin = workspace.rstrip("/")
    payload, _ = databricks._http_get_json(f"{origin}/api/2.0/preview/scim/v2/Me", token)
    return payload if isinstance(payload, dict) else None


def _is_service_principal_payload(payload: dict) -> bool:
    """Detect Databricks Service Principal SCIM ``Me`` payloads."""
    if payload.get("applicationId"):
        return True
    schemas = payload.get("schemas")
    if isinstance(schemas, list):
        for schema in schemas:
            if isinstance(schema, str) and "serviceprincipal" in schema.lower():
                return True
    meta = payload.get("meta")
    if isinstance(meta, dict):
        rtype = meta.get("resourceType")
        if isinstance(rtype, str) and "serviceprincipal" in rtype.lower():
            return True
    return False


def _has_disallowed_schema(payload: dict) -> bool:
    """When SCIM ``schemas`` is present, require the core User schema."""
    schemas = payload.get("schemas")
    if schemas is None:
        return False
    if not isinstance(schemas, list):
        return True
    lowered = {s.lower() for s in schemas if isinstance(s, str)}
    return _SCIM_USER_SCHEMA not in lowered


def _extract_human_username(payload: dict) -> str | None:
    """Extract and validate a human user's email ``userName`` from a SCIM ``Me`` payload.

    Intentionally does NOT fall back to ``emails[]`` so a Service Principal with
    a non-email ``userName`` and an attached notification email cannot slip through.
    """
    user_name = payload.get("userName")
    if not isinstance(user_name, str):
        return None
    candidate = user_name.strip().lower()
    if _EMAIL_RE.match(candidate) and not _UUID_RE.match(candidate):
        return candidate
    return None


def verify_user_token(
    workspace: str,
    access_token: str,
    *,
    expected_user: str | None = None,
    bound_user: str | None = None,
    scim_fetcher: ScimMeFetcher | None = None,
) -> VerifiedUser:
    """Verify ``access_token`` against ``workspace`` and return the authenticated human user."""
    fetcher = _default_scim_me_for_origin if scim_fetcher is None else scim_fetcher
    try:
        payload = fetcher(workspace, access_token)
    except Exception as exc:
        raise IdentityVerificationError(
            f"Could not verify Databricks user identity ({type(exc).__name__})."
        ) from exc

    if not isinstance(payload, dict):
        raise IdentityVerificationError(
            f"Could not verify Databricks user identity against {workspace}."
        )

    if _is_service_principal_payload(payload) or _has_disallowed_schema(payload):
        raise IdentityVerificationError(
            "Service principal tokens are not accepted; an interactive user token is required."
        )

    if payload.get("active") is False:
        raise IdentityVerificationError("Databricks user account is inactive.")

    username = _extract_human_username(payload)
    if username is None:
        raise IdentityVerificationError(
            "Caller token did not resolve to a human Databricks email identity."
        )

    if expected_user is not None and username != expected_user.strip().lower():
        raise IdentityVerificationError(
            "Signed-in Databricks user does not match the device's expected_user policy."
        )

    if bound_user is not None and username != bound_user.strip().lower():
        raise IdentityVerificationError(
            "Signed-in Databricks user does not match the user bound to this machine."
        )

    scim_id = payload.get("id")
    return VerifiedUser(
        username=username,
        scim_id=scim_id if isinstance(scim_id, str) and scim_id else None,
    )
