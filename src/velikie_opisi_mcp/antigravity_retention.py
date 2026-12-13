"""Apply Antigravity's native history cleanup to old, completed OCR queues."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

from .antigravity_queue import queue_file, worker_marker, worker_media
from .antigravity_usage import valid_conversation


THREE_DAYS = 3 * 24 * 60 * 60
MAIN_ROW = re.compile(r"^\s*([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\s{2,}\S.*?\s{2,}main\s{2,}")


def completed_queues(path: Path, cutoff: float) -> set[str]:
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        candidates = set()
        for conversation, payload in db.execute("SELECT conversation, state FROM queue"):
            state = json.loads(payload)
            finished = state.get("last_batch_at")
            if (isinstance(finished, (int, float)) and 0 < finished <= cutoff
                    and not state.get("active") and not state.get("hold")
                    and state["jobs"] and all(job.get("done") is True for job in state["jobs"])):
                candidates.add(conversation)
        return candidates


def clean(agy: Path, *, apply: bool, now: float) -> int:
    command = [str(agy), "conversations", "clean"]
    cutoff = now - THREE_DAYS
    completed = completed_queues(queue_file(), cutoff)
    if not completed:
        return 0
    preview = subprocess.run([*command, "--older-than", "3d", "--dry-run"], check=True,
                             capture_output=True, encoding="utf-8", timeout=120)
    old_mains = {match[1] for line in preview.stdout.splitlines() if (match := MAIN_ROW.match(line))}
    selected = sorted(completed & old_mains)
    if apply and selected:
        # A queue may have been resumed while the native command was scanning history.
        eligible = completed_queues(queue_file(), cutoff)
        selected = [conversation for conversation in selected if conversation in eligible]
        if selected:
            subprocess.run([*command, "--yes", *selected], check=True, stdout=subprocess.DEVNULL, timeout=180)
    return len(selected)


def prune_worker_images(*, apply: bool, now: float) -> tuple[int, int]:
    """Native cleanup keeps artifacts. Reclaim copies whose OCR history is gone."""
    cutoff = now - THREE_DAYS
    app = queue_file().parent.resolve()
    brain = app / "brain"
    conversations = app / "conversations"
    if not brain.is_dir() or not conversations.is_dir():
        return 0, 0

    def missing_history(conversation: str) -> bool:
        return not any((conversations / (conversation + suffix)).exists()
                       for suffix in (".db", ".db-wal", ".db-shm"))

    owners = {owner for owner in completed_queues(queue_file(), cutoff)
              if valid_conversation(owner) and missing_history(owner)}
    if not owners:
        return 0, 0
    count = total = 0
    for directory in brain.iterdir():
        worker = directory.name
        if not valid_conversation(worker) or not missing_history(worker):
            continue
        transcript = directory / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.resolve() != transcript or not transcript.is_file():
            continue
        marker = worker_marker({"transcriptPath": str(transcript)})
        if not marker or marker[0] not in owners:
            continue
        for image in worker_media(worker):
            try:
                details = image.stat()
                if details.st_mtime > cutoff:
                    continue
                if apply:
                    image.unlink()
            except FileNotFoundError:
                continue
            count += 1
            total += details.st_size
    return count, total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agy", required=True, type=Path, help="Official CLI executable with access to App history")
    parser.add_argument("--apply", action="store_true", help="Delete matching history instead of previewing")
    args = parser.parse_args()
    now = time.time()
    count = clean(args.agy, apply=args.apply, now=now)
    images, image_bytes = prune_worker_images(apply=args.apply, now=now)
    print(json.dumps({"matched_completed_ocr_queues": count, "orphan_ocr_images": images,
                      "orphan_ocr_image_bytes": image_bytes, "apply": args.apply}))


if __name__ == "__main__":
    main()
