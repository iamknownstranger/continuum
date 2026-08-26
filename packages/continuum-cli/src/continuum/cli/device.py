"""Stable per-device identity.

A device id has to survive restarts, because it is what the driver lease is
held by. If the CLI generated a fresh id each run, closing your laptop and
reopening it would look like a *different* device asking to take over the
session -- and you would be prompted to steal a lease from yourself.

Stored in ``~/.continuum/device.json``, overridable with ``CONTINUUM_DEVICE``
for tests and for scripting several logical devices from one machine.
"""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path

from continuum.core.ids import device_id as new_device_id

CONFIG_DIR = Path(os.environ.get("CONTINUUM_HOME", Path.home() / ".continuum"))
DEVICE_FILE = CONFIG_DIR / "device.json"


def device_identity() -> tuple[str, str]:
    """Return ``(device_id, label)`` for this machine."""
    override = os.environ.get("CONTINUUM_DEVICE")
    if override:
        return override, os.environ.get("CONTINUUM_DEVICE_LABEL", override)

    if DEVICE_FILE.exists():
        try:
            data = json.loads(DEVICE_FILE.read_text())
            return data["id"], data.get("label", data["id"])
        except (json.JSONDecodeError, KeyError):
            pass  # regenerate below rather than fail on a corrupt file

    identity = {"id": new_device_id(), "label": platform.node() or "device"}
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DEVICE_FILE.write_text(json.dumps(identity, indent=2))
    return identity["id"], identity["label"]
