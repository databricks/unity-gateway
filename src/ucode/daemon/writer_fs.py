"""Symlink-safe, allowlisted file writer for the least-privilege ``_ugwriter`` daemon.

Unlike ``managed_files._sudo_replace``, this module never invokes ``sudo``.
Instead, IT grants the writer service account narrow OS permissions at install
time:
- Directory-level write ACLs inside policy-only directories (Claude Code, Codex,
  Unity Gateway managed settings), where files are updated atomically via temp
  file + ``os.replace``.
- A single-file write ACL on macOS ``/Library/Managed Preferences/
  com.anthropic.claudefordesktop.plist``, which must be updated **in place**
  (preserving inode and ACL) without creating a sibling file or replacing it.

Security invariants:
- Only paths in the explicit hardcoded allowlist can ever be written or removed.
- Every ancestor directory is checked with ``lstat`` (no symlinks, expected
  owner, not group/other writable).
- Every open uses ``O_NOFOLLOW`` and checks ``fstat`` on the opened descriptor.
- Paths under ``/Users`` or ``/home`` are unconditionally refused.
"""

from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Mapping
from pathlib import Path

from ucode import managed_files
from ucode.daemon.config import MACOS_SYSTEM_SYMLINK_ANCESTORS, verify_secure_path

MACOS_CLAUDE_DESKTOP_PLIST = Path(
    "/Library/Managed Preferences/com.anthropic.claudefordesktop.plist"
)

_FORBIDDEN_HOME_PREFIXES = (Path("/Users"), Path("/home"))


class WriterFilesystemError(RuntimeError):
    """Raised when a target path fails allowlist, symlink, ownership, or write checks."""


class InstallIncompleteError(WriterFilesystemError):
    """Raised when a required pre-provisioned policy directory or file is missing."""


def default_directory_allowlist() -> frozenset[Path]:
    """Return the fixed set of machine-wide policy files the daemon may atomically replace.

    Excludes ``MACOS_CLAUDE_DESKTOP_PLIST`` because it lives in ``/Library/Managed Preferences``
    and must only ever be updated in place via a single-file ACL.
    """
    os_type = managed_files.current_os()
    targets = set(managed_files._SUDO_REPLACE_TARGETS.get(os_type, frozenset()))
    targets.discard(MACOS_CLAUDE_DESKTOP_PLIST)
    return frozenset(targets)


def default_inplace_allowlist() -> frozenset[Path]:
    """Return the fixed set of single-file-ACL paths the daemon must update in place."""
    if managed_files.current_os() is managed_files.OS.MACOS:
        return frozenset({MACOS_CLAUDE_DESKTOP_PLIST})
    return frozenset()


class AllowlistedWriterFS:
    """Performs allowlisted, symlink-safe writes for the privileged daemon."""

    def __init__(
        self,
        *,
        allowed_replace_paths: frozenset[Path] | None = None,
        allowed_inplace_paths: frozenset[Path] | None = None,
        expected_owner_uid: int | None = 0,
        stop_at: Path | None = None,
    ) -> None:
        self.allowed_replace_paths = (
            default_directory_allowlist()
            if allowed_replace_paths is None
            else allowed_replace_paths
        )
        self.allowed_inplace_paths = (
            default_inplace_allowlist() if allowed_inplace_paths is None else allowed_inplace_paths
        )
        self.expected_owner_uid = expected_owner_uid
        self.stop_at = stop_at
        self._allow_symlinks = MACOS_SYSTEM_SYMLINK_ANCESTORS if stop_at is None else frozenset()

    def _reject_home_path(self, path: Path) -> None:
        if self.stop_at is not None:
            return
        for prefix in _FORBIDDEN_HOME_PREFIXES:
            try:
                path.relative_to(prefix)
            except ValueError:
                continue
            raise WriterFilesystemError(f"Refusing to touch user home path: {path}")

    def _check_parent_directory(self, path: Path) -> None:
        self._reject_home_path(path)
        if not path.parent.exists() and not path.parent.is_symlink():
            raise InstallIncompleteError(
                f"Required policy directory is missing (run installer first): {path.parent}"
            )
        try:
            verify_secure_path(
                path.parent,
                expected_owner_uid=self.expected_owner_uid,
                expect_dir=True,
                allow_symlink_ancestors=self._allow_symlinks,
                stop_at=self.stop_at,
            )
        except Exception as exc:
            raise WriterFilesystemError(f"Untrusted parent directory for {path}: {exc}") from exc

    def _check_not_symlink(self, path: Path) -> None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise WriterFilesystemError(f"Could not lstat {path}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise WriterFilesystemError(f"Refusing symlink target: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise WriterFilesystemError(f"Target is not a regular file: {path}")

    def read_allowlisted_bytes(self, path: Path) -> bytes | None:
        """Read an allowlisted target file safely with ``O_NOFOLLOW``, or return None if absent."""
        if path not in self.allowed_replace_paths and path not in self.allowed_inplace_paths:
            raise WriterFilesystemError(f"Path is not in writer allowlist: {path}")
        self._check_parent_directory(path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WriterFilesystemError(f"Refused or failed reading {path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WriterFilesystemError(f"Target is not a regular file: {path}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def write_atomic(self, path: Path, content: bytes, *, mode: int = 0o644) -> None:
        """Atomically write ``content`` to an allowlisted directory-ACL target without sudo."""
        if path not in self.allowed_replace_paths:
            raise WriterFilesystemError(f"Path is not in atomic-replace allowlist: {path}")
        self._check_parent_directory(path)
        self._check_not_symlink(path)

        tmp_name = f".{path.name}.ugwriter.{secrets.token_hex(8)}.tmp"
        tmp_path = path.parent / tmp_name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, mode)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WriterFilesystemError(f"Temp path is not a regular file: {tmp_path}")
            view = memoryview(content)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
            os.fchmod(fd, mode)
        except Exception:
            os.close(fd)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        else:
            os.close(fd)

        try:
            # Re-verify target right before rename to narrow TOCTOU window.
            self._check_not_symlink(path)
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def remove_allowlisted(self, path: Path) -> None:
        """Remove an allowlisted directory-ACL file safely (never follows symlinks)."""
        if path not in self.allowed_replace_paths:
            raise WriterFilesystemError(f"Path is not in atomic-replace allowlist: {path}")
        self._check_parent_directory(path)
        self._check_not_symlink(path)
        try:
            os.unlink(path)
        except FileNotFoundError:
            return

    def write_inplace(self, path: Path, content: bytes) -> None:
        """Update an existing single-file-ACL target in place so its inode and ACL survive.

        Refuses to create a new file if missing (a missing or replaced plist must
        be repaired by MDM or an administrator so its root ownership and ACL are
        restored cleanly).
        """
        if path not in self.allowed_inplace_paths:
            raise WriterFilesystemError(f"Path is not in in-place allowlist: {path}")
        self._check_parent_directory(path)
        flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError as exc:
            raise WriterFilesystemError(
                f"In-place policy file is missing and requires admin/MDM repair: {path}"
            ) from exc
        except OSError as exc:
            raise WriterFilesystemError(f"Could not open in-place target {path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WriterFilesystemError(f"In-place target is not a regular file: {path}")
            if self.expected_owner_uid is not None and st.st_uid != self.expected_owner_uid:
                raise WriterFilesystemError(
                    f"In-place target owner changed (uid={st.st_uid}, expected "
                    f"{self.expected_owner_uid}): {path}"
                )
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            view = memoryview(content)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)

    def apply_transaction(self, files: Mapping[Path, str | None]) -> bool:
        """Apply a batch of allowlisted file writes/removals with snapshot rollback on error.

        Returns True if any file changed on disk, False if every target already matched.
        """
        # Validate every target upfront before mutating anything.
        desired: dict[Path, bytes | None] = {}
        for path, text in files.items():
            if path not in self.allowed_replace_paths and path not in self.allowed_inplace_paths:
                raise WriterFilesystemError(f"Refusing non-allowlisted target: {path}")
            if path in self.allowed_inplace_paths and text is None:
                raise WriterFilesystemError(f"Cannot delete in-place ACL target: {path}")
            desired[path] = text.encode("utf-8") if text is not None else None

        snapshot: dict[Path, bytes | None] = {}
        changed_paths: list[Path] = []
        for path, target_bytes in desired.items():
            current = self.read_allowlisted_bytes(path)
            snapshot[path] = current
            if current != target_bytes:
                changed_paths.append(path)

        if not changed_paths:
            return False

        written_so_far: list[Path] = []
        try:
            for path in changed_paths:
                target_bytes = desired[path]
                # Record before mutating so an interrupted in-place write (after ftruncate)
                # is always restored from the snapshot.
                written_so_far.append(path)
                if path in self.allowed_inplace_paths:
                    assert target_bytes is not None
                    self.write_inplace(path, target_bytes)
                elif target_bytes is None:
                    self.remove_allowlisted(path)
                else:
                    self.write_atomic(path, target_bytes)
        except Exception:
            for rollback_path in reversed(written_so_far):
                prev = snapshot[rollback_path]
                try:
                    if rollback_path in self.allowed_inplace_paths:
                        if prev is not None:
                            self.write_inplace(rollback_path, prev)
                    elif prev is None:
                        self.remove_allowlisted(rollback_path)
                    else:
                        self.write_atomic(rollback_path, prev)
                except Exception:
                    pass
            raise

        return True
