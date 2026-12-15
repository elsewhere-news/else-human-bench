"""Eligibility of stored evidence for new outbound evaluation requests."""
import json
from . import local_paths as local

POLICY = "local_stores_v1"


def require_current(folder):
    """Old receipts and local reports remain usable. Do not redistribute an old scan."""
    message = ("This snapshot predates local source checks or is incomplete. "
               "Create a new snapshot from your confirmed local histories before model processing.")
    if not folder:
        raise ValueError(message)
    folder = local.checked(folder)
    try:
        with local.open_read(folder / "manifest.json", "rb", limit=1024**2) as file:
            manifest = json.load(file)
    except (OSError, ValueError):
        raise ValueError(message) from None
    if (not isinstance(manifest, dict) or manifest.get("source_policy") != POLICY
            or manifest.get("l1_revision") != 7
            or not manifest.get("files", {}).get("canonical_sessions.jsonl", {}).get("sha256")):
        raise ValueError(message)
    for name in ("canonical_sessions.jsonl", "raw_telemetry.json", "card_summary.json"):
        local.checked(folder / name)
    local.store_path(folder / "tool_evidence.sqlite")
