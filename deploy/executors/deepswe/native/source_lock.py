"""Select a candidate adapter without modifying the released executor lock."""

import json
from pathlib import Path

LOCKS = Path(__file__).resolve().parents[4] / "backend/tool-locks"
FILENAME = "aisbench-harbor-eb8e0522.json"


def source_lock(process_metrics):
    lock = json.loads((LOCKS / FILENAME).read_text())
    if process_metrics:
        candidate = json.loads((LOCKS / "process-adaptor.json").read_text())
        lock["sources"]["adaptor"].update(candidate)
        # The release manifest describes only the original image chain.
        del lock["images_manifest"]
    return lock
