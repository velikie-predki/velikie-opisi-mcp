"""Deliver completed OCR queues to their original Antigravity App chats."""

import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

SIDECAR = "velikie-opisi-ocr-notifications"
RETRY_SECONDS = 600


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS ocr_notifications ("
               "id INTEGER PRIMARY KEY, conversation TEXT NOT NULL, message TEXT NOT NULL, "
               "retry_at REAL NOT NULL DEFAULT 0)")


def enqueue(db, conversation, jobs):
    completed = [item["receipt"] for item in jobs if not item.get("cancelled")
                 and (item.get("receipt") or {}).get("complete") is True
                 and not item["receipt"].get("tree_review_pending") and not item["receipt"].get("document_review_pending")]
    if not completed:
        return False
    summary = [f"Очередь распознавания завершена. Обработано объектов: {len(completed)}"]
    for key, label in (("recognized", "листов"), ("result_rows", "строк")):
        counts = [receipt.get(key) for receipt in completed]
        if all(type(count) is int and count >= 0 for count in counts):
            summary.append(f"{label}: {sum(counts)}")
    for receipt in completed:
        review = receipt.get("document_review_summary")
        if review:
            summary.append(f"проверка №{receipt['recognition_id']} — заполнено {review['filled']}, замечаний {review['manual']}")
            if review.get("copy_id"):
                summary.append(f"новый неопубликованный вариант №{review['copy_id']}")
    cancelled = sum(bool(item.get("cancelled")) for item in jobs)
    if cancelled:
        summary.append(f"отменено: {cancelled}")
    initialize(db)
    db.execute("INSERT INTO ocr_notifications (conversation, message) VALUES (?, ?)",
               (conversation, ", ".join(summary) + "."))
    return True


def wake(path: Path):
    try:
        port, nonce = path.read_text(encoding="ascii").split()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as signal:
            signal.sendto(nonce.encode("ascii"), ("127.0.0.1", int(port)))
    except (OSError, ValueError, OverflowError):
        # The sidecar drains the durable outbox on startup if it was offline.
        pass


def send(conversation, message):
    # Default agentapi delivery inserts a message directly. --as-user would invoke the model.
    executable = shutil.which("agentapi")
    if not executable:
        raise FileNotFoundError("agentapi")
    subprocess.run([executable, "send-message", "--title=Великие описи", conversation, message],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=30, check=True)


def deliver(db):
    while (item := db.execute(
        "SELECT id, conversation, message FROM ocr_notifications WHERE retry_at <= ? ORDER BY id LIMIT 1",
        (time.time(),),
    ).fetchone()):
        notification_id, conversation, message = item
        try:
            send(conversation, message)
        except (OSError, subprocess.SubprocessError):
            with db:
                db.execute("UPDATE ocr_notifications SET retry_at = ? WHERE id = ?",
                           (time.time() + RETRY_SECONDS, notification_id))
        else:
            with db:
                db.execute("DELETE FROM ocr_notifications WHERE id = ?", (notification_id,))
    return db.execute("SELECT MIN(retry_at) FROM ocr_notifications").fetchone()[0]


def listen(db, listener, nonce):
    while True:
        retry_at = deliver(db)
        listener.settimeout(None if retry_at is None else max(0.01, retry_at - time.time()))
        try:
            while listener.recv(128) != nonce:
                pass
        except socket.timeout:
            pass


def main():
    from .antigravity_queue import queue_file

    path = queue_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    endpoint = path.with_suffix(".notify")
    with closing(sqlite3.connect(path.with_suffix(".notify-lock"), timeout=5)) as lock:
        # One sidecar per App profile, including during a restart.
        lock.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(path, timeout=5)) as db, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            initialize(db)
            listener.bind(("127.0.0.1", 0))
            nonce = secrets.token_hex(16).encode("ascii")
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                handle.write(str(listener.getsockname()[1]).encode("ascii") + b" " + nonce)
            temporary = Path(handle.name)
            try:
                os.replace(temporary, endpoint)
                listen(db, listener, nonce)
            finally:
                temporary.unlink(missing_ok=True)
                endpoint.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
