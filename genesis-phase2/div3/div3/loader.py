"""Load the preserved Phase I core and the existing host/worker package.

Both vendored trees name their package ``trinity``. Phase I is loaded by
file path under a private module name so neither tree is modified and the
two never collide in sys.modules. The host/worker tree is imported
normally from ``hostworker/`` so its Client (pinned TLS, loopback guard)
is reused as-is.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PHASE1_CORE = ROOT / "phase1" / "trinity" / "core.py"
HOSTWORKER = ROOT / "hostworker"


def load_phase1():
    if "div3_phase1_core" in sys.modules:
        return sys.modules["div3_phase1_core"]
    spec = importlib.util.spec_from_file_location("div3_phase1_core", PHASE1_CORE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["div3_phase1_core"] = mod
    spec.loader.exec_module(mod)
    return mod


def load_hostworker_common():
    """Return hostworker trinity.common (Client, loopback, token_ok)."""
    path = str(HOSTWORKER)
    if path not in sys.path:
        sys.path.insert(0, path)
    import trinity.common as common  # hostworker package, unmodified

    return common


core = load_phase1()
