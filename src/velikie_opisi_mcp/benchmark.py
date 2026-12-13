from __future__ import annotations

import base64
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

MAX_BENCHMARK_TARGETS = 200
VARIANT_PATTERN = rf"(?:(?:session|agent)-(?:[1-9][0-9]?|1[0-9]{{2}}|{MAX_BENCHMARK_TARGETS})|agent-15-(?:raw|filtered|color))"
TICKET = re.compile(r"[a-f0-9]{32}")
SCAN = re.compile(r"[1-9][0-9]*\.jpg")


def write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    write_file(path, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def directory(inventory_id: int, variant: str, ticket: str, root: Path | None = None) -> Path:
    if type(inventory_id) is not int or inventory_id <= 0 or not re.fullmatch(VARIANT_PATTERN, variant) or not TICKET.fullmatch(ticket):
        raise ValueError("Invalid benchmark batch")
    if root is None:
        configured = os.environ.get("VO_BENCHMARK_DIR")
        root = Path(configured) if configured else Path(tempfile.gettempdir()) / "vo-ocr-benchmark"
    folder = root.resolve() / str(inventory_id) / variant / ticket
    if folder.resolve() != folder:
        raise ValueError("Invalid benchmark batch directory")
    return folder


def _remove_scans(folder: Path) -> None:
    for path in folder.glob("*.jpg"):
        if SCAN.fullmatch(path.name):
            path.unlink(missing_ok=True)


def discard_scans(inventory_id: int, variant: str, ticket: str, run_token: str | None = None,
                  root: Path | None = None) -> None:
    folder = directory(inventory_id, variant, ticket, root)
    batch = folder / "batch.json"
    if batch.is_symlink() or not batch.is_file():
        return
    manifest = json.loads(batch.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or (manifest.get("inventory_id"), manifest.get("benchmark_variant"),
            manifest.get("batch_id")) != (inventory_id, variant, ticket):
        return
    if run_token is not None and manifest.get("run_token") != run_token:
        return
    _remove_scans(folder)


def handoff(inventory_id: int, variant: str, run_token: str, previous: str | None, response: dict[str, Any]) -> dict:
    images = response["images"]
    report = {k: v for k, v in response.items() if k not in ("images", "prompt", "inventory_schema")}
    report["benchmark_variant"] = variant
    report["run_token"] = run_token
    folder = None
    try:
        if images:
            targets = response["target_image_ids"]
            context = response["context_image_id"]
            expected = targets + ([context] if context is not None else [])
            if (not targets or len(targets) > int(variant.split("-")[1])
                    or any(type(image_id) is not int or image_id <= 0 for image_id in expected)
                    or [row["image_id"] for row in images] != expected):
                raise ValueError("Wrong benchmark image list")
            ticket = response["batch_id"]
            folder = directory(inventory_id, variant, ticket)
            files = []
            request = folder / "batch.json"
            results_file = str(folder / "results.json")
            for row in images:
                path = folder / f'{row["image_id"]}.jpg'
                data = base64.b64decode(row["image_base64"], validate=True)
                if row["mime_type"] != "image/jpeg" or not data.startswith(b"\xff\xd8"):
                    raise ValueError("Wrong benchmark image format")
                write_file(path, data)
                files.append({k: v for k, v in row.items() if k != "image_base64"} | {"file": str(path)})
            write_json(request, {
                "inventory_id": inventory_id,
                "benchmark_variant": variant,
                "run_token": run_token,
                "batch_id": ticket,
                "results_file": results_file,
                "target_image_ids": targets,
                "context_image_id": context,
                "retry": response["retry"],
                "prompt": response["prompt"],
                "inventory_schema": response["inventory_schema"],
                "images": files,
            })
            report.update(batch_file=str(request), results_file=results_file,
                          next_after_this_batch=str(folder / "next.json"))
        if previous is not None:
            write_json(directory(inventory_id, variant, previous) / "next.json", report)
    except (OSError, ValueError, TypeError, KeyError):
        if folder is not None:
            _remove_scans(folder)
        raise
    return report
