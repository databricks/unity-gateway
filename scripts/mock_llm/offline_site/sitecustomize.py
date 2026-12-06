"""Auto-install the offline outbound socket guard in every Python child process when enabled."""

from __future__ import annotations

import os
import sys
from pathlib import Path

if os.environ.get("UG_MOCK_BLOCK_OUTBOUND", "").strip() == "1":
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from scripts.mock_llm.network_guard import install_socket_guard

    install_socket_guard()
