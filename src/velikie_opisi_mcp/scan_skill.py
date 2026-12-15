"""Install the shared, multi-file scan skill without replacing personal copies."""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

SCAN_SKILL = "velikie-opisi-scans"
SCAN_SKILL_FILES = (
    "SKILL.md",
    "references/site-operations.md",
    "references/metric-books.md",
    "references/inventory-recognition-system-prompt.md",
)
RECEIPT = ".velikie-opisi-mcp.json"


def scan_skill_edits(directory: Path, asset: Callable[[str], str]) -> dict[Path, bytes]:
    files = {name: asset(f"{SCAN_SKILL}/{name}").encode("utf-8") for name in SCAN_SKILL_FILES}
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    receipt = directory / RECEIPT
    previous = {}

    if receipt.is_file():
        previous = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            raise ValueError(f"{receipt}: expected a JSON object")

    # An existing untracked file or a file edited since installation belongs to the user.
    # Accept newly written package bytes as well, so an interrupted update can resume.
    for name, digest in digests.items():
        target = directory / name
        if target.is_file():
            current = hashlib.sha256(target.read_bytes()).hexdigest()
            if current not in (digest, previous.get(name)):
                return {}

    return {
        **{directory / name: data for name, data in files.items()},
        receipt: (json.dumps(digests, indent=2) + "\n").encode("utf-8"),
    }
