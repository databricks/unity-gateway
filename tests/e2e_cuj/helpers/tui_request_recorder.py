"""CUJ configuration glue for the shared real-workspace request recorder."""

import hashlib
import json
import re
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path

from tests.integration.utils.request_recorder import (
    RecordedRequest as RecordedRequest,
)
from tests.integration.utils.request_recorder import (
    RecordedResponse as RecordedResponse,
)
from tests.integration.utils.request_recorder import (
    TuiRequestRecorder as RequestRecorder,
)
from ucode.managed_files import managed_file_fingerprint

from .constants import MANAGED_PATHS, WORKSPACE_POLICY_PATH
from .session import UserSession

CODEX_MODELS_PATH = "/ai-gateway/codex/v1/models"


def gpt_models_only(body: bytes) -> bytes:
    """Narrow a Codex model listing to its `system.ai` GPT entries; other bodies pass through.

    Set it as the recorder's rewrite for `CODEX_MODELS_PATH` to offer the router only the models
    whose ids Codex's bundled catalog renames. The gateway's routing and inference stay live.
    """
    try:
        catalog = json.loads(body)
    except ValueError:
        return body
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        return body
    catalog["models"] = [
        row
        for row in catalog["models"]
        if isinstance(row, dict) and str(row.get("slug", "")).startswith("system.ai.gpt-")
    ]
    return json.dumps(catalog).encode()


class TuiRequestRecorder(RequestRecorder):
    def __init__(self, upstream: str) -> None:
        super().__init__(upstream)
        self._session_home: Path | None = None

    def configure_session(self, session: UserSession, args: list[str]) -> None:
        """Configure against the upstream, then retarget this isolated session to the recorder."""
        if "--workspace" in args:
            raise ValueError("configure_session owns --workspace")
        session.configure([*args, "--workspace", self.upstream])
        self.retarget_session(session.home)

    def prepare_launch(self) -> None:
        """Keep the recorded policy fingerprint current for a no-preflight launch.

        A launch replays the saved policy without refetching. A configure without a terminal
        installs no machine policy, so there is nothing to update.
        """
        if self._session_home is None:
            raise RuntimeError("configure_session must run before prepare_launch")
        if not WORKSPACE_POLICY_PATH.exists():
            return
        if json.loads(WORKSPACE_POLICY_PATH.read_text()).get("workspace") != self.url:
            raise AssertionError("The installed workspace policy does not target the recorder")
        refresh_path = self._session_home / ".ucode" / "refresh_ts.json"
        refresh = json.loads(refresh_path.read_text())
        refresh[self.url] = {
            **refresh[self.url],
            "policy_fingerprint": managed_file_fingerprint(WORKSPACE_POLICY_PATH),
        }
        refresh_path.write_text(json.dumps(refresh, indent=2) + "\n")

    def retarget_session(self, home: Path) -> None:
        """Retarget a session configured outside configure_session, e.g. in a terminal."""
        state_path = home / ".ucode" / "state.json"
        state = json.loads(state_path.read_text())
        upstream = state.get("current_workspace")
        workspaces = state.get("workspaces")
        if upstream != self.upstream or not isinstance(workspaces, dict):
            raise AssertionError("ug configure did not persist the recorder upstream")
        upstream_state = workspaces.get(upstream)
        if not isinstance(upstream_state, dict):
            raise AssertionError("ug configure wrote no upstream workspace state")
        workspaces[self.url] = deepcopy(upstream_state)
        state["current_workspace"] = self.url
        # The recorder is an alias for this same workspace. Keep the shared user-scope
        # delivery marker aligned so launch does not treat this retarget as a switch.
        delivery = state.get("user_mcp_delivery")
        if isinstance(delivery, dict) and delivery.get("workspace") == upstream:
            delivery["workspace"] = self.url
        state_path.write_text(json.dumps(state, indent=2) + "\n")

        refresh_path = home / ".ucode" / "refresh_ts.json"
        # A read that installs nothing leaves no stamp; launches then read through the recorder.
        if refresh_path.is_file():
            refresh = json.loads(refresh_path.read_text())
            if upstream in refresh:
                refresh[self.url] = refresh[upstream]
                refresh_path.write_text(json.dumps(refresh, indent=2) + "\n")
        if WORKSPACE_POLICY_PATH.exists():
            # A terminal configure installed the root-owned policy; point it at the recorder too.
            policy = json.loads(WORKSPACE_POLICY_PATH.read_text())
            if policy.get("workspace") != upstream:
                raise AssertionError("ug configure installed no upstream workspace policy")
            policy["workspace"] = self.url
            with tempfile.NamedTemporaryFile("w", suffix=".json", dir=home) as staged:
                staged.write(json.dumps(policy, indent=2) + "\n")
                staged.flush()
                # Copying over the existing file keeps its root ownership and 0644 mode.
                subprocess.run(["sudo", "cp", staged.name, str(WORKSPACE_POLICY_PATH)], check=True)
        # The recorder aliases the same workspace. Keep machine MCP URLs aligned with the
        # retargeted user state, or launch correctly rejects them as another workspace's tools.
        backup_dir = home / ".ucode" / "managed-backups"
        manifest_path = backup_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else None
        for path in MANAGED_PATHS:
            if not path.is_file():
                continue
            original = path.read_text(encoding="utf-8")
            # Match a complete workspace URL, not another host with the same prefix.
            updated = re.sub(
                rf"{re.escape(upstream)}(?=$|[/?:\"'\s])", lambda _: self.url, original
            )
            if updated == original:
                continue
            with tempfile.NamedTemporaryFile(
                "w", suffix=path.suffix, dir=home, delete=False
            ) as staged:
                staged.write(updated)
            try:
                subprocess.run(["sudo", "cp", staged.name, str(path)], check=True)
            finally:
                Path(staged.name).unlink(missing_ok=True)
            # Revert uses the last-applied snapshot to distinguish ug's content from a later
            # administrator edit. This alias is part of the CUJ setup, so retarget that snapshot.
            entries = manifest.get("files") if isinstance(manifest, dict) else None
            assert isinstance(entries, dict), f"No managed backup for recorder-retargeted {path}"
            matching = [
                entry
                for entry in entries.values()
                if isinstance(entry, dict) and entry.get("path") == str(path)
            ]
            assert len(matching) == 1, f"No managed backup for recorder-retargeted {path}"
            entry = matching[0]
            snapshot_name = entry.get("last_applied_file")
            assert isinstance(snapshot_name, str) and Path(snapshot_name).name == snapshot_name
            snapshot_path = backup_dir / snapshot_name
            assert snapshot_path.read_text(encoding="utf-8") == original
            snapshot_path.write_text(updated, encoding="utf-8")
            # Text writes translate newlines on Windows; hash the bytes that revert will read.
            entry["last_applied_sha256"] = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
            records = workspaces[self.url].get("managed_file_fingerprints")
            if isinstance(records, dict):
                for record in records.values():
                    if isinstance(record, dict) and record.get("path") == str(path):
                        record["fingerprint"] = managed_file_fingerprint(path)
        if manifest is not None:
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
            state_path.write_text(json.dumps(state, indent=2) + "\n")
        self._session_home = home
        self.prepare_launch()
