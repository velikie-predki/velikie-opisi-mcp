"""Persistent per-conversation OCR queue for Antigravity App hooks and the controller."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from math import ceil
from pathlib import Path

if __package__:
    from . import ocr_notifications
    from .antigravity_usage import antigravity_surface, app_quota, valid_conversation
else:
    import ocr_notifications
    from antigravity_usage import antigravity_surface, app_quota, valid_conversation


QUOTA_BUCKETS = ("gemini-5h", "gemini-weekly")
NORMAL_SETTLE = 60
SETTLE_QUOTA_THRESHOLD = 0.30
RECHECK = 120
UNKNOWN_RESET_RECHECK = 600
TARGET = re.compile(r"(?i)/?recognize-inventory\s+([1-9]\d{0,9})\b(.*)")
MARKER = re.compile(r"VO_OCR_QUEUE:([0-9a-f-]{36}):([0-9a-f]{32})")
BATCH = re.compile(r"[0-9a-f]{32}")
QUOTA_ERROR = re.compile(r"(?i)individual quota|quota(?:\s+\w+){0,3}\s+(?:reached|exhausted|exceeded)|quota_exhausted|resource_exhausted|"
                         r"(?:five.hour|5.hour|weekly) (?:quota|limit)|resets? in\s+\d|"
                         r"(?:недельн\w*|пятичасов\w*|5-часов\w*)\s+(?:лимит|квот\w*)|квот\w*\s+исчерпан")


def queue_file() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "velikie-opisi-queue.sqlite3"


def worker_lock_path(conversation: str) -> Path:
    if not valid_conversation(conversation):
        raise ValueError("Invalid Antigravity conversation ID")
    return queue_file().with_name(f"ocr-{conversation}.lock")


def worker_running(conversation: str) -> bool | None:
    path = worker_lock_path(conversation)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return True
            raise
        db.rollback()
    return False


@contextmanager
def session(conversation: str):
    if not valid_conversation(conversation):
        raise ValueError("Invalid Antigravity conversation ID")
    path = queue_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    notify = False
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS queue (conversation TEXT PRIMARY KEY, state TEXT NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM queue WHERE conversation = ?", (conversation,)).fetchone()
        state = json.loads(row[0]) if row else {"jobs": [], "active": None, "hold": None, "samples": {}}
        before = json.dumps(state)
        had_pending = job(state) is not None
        previous_wait = state.get("quota_wait")
        yield state
        after = json.dumps(state)
        if after != before:
            db.execute("INSERT INTO queue VALUES (?, ?) ON CONFLICT(conversation) DO UPDATE SET state=excluded.state",
                       (conversation, after))
            chat = state.get("notification_chat")
            if had_pending and valid_conversation(chat) and not state["active"] and job(state) is None:
                notify = ocr_notifications.enqueue(db, chat, state["jobs"][state.get("notification_start", 0):])
            quota_wait = state.get("quota_wait")
            if valid_conversation(chat) and quota_wait and (
                    previous_wait is None or not previous_wait["reset_at"] and quota_wait["reset_at"]):
                ocr_notifications.enqueue_quota(db, chat, quota_wait)
                notify = True
    if notify:
        ocr_notifications.wake(path.with_suffix(".notify"))


def targets(message: object) -> list[dict]:
    result = []
    if not isinstance(message, str):
        return result
    fenced = False
    for line in message.splitlines():
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        match = TARGET.fullmatch(line) if not fenced else None
        if not match:
            continue
        tail = match[2].strip()
        if tail.endswith("чистый контекст"):
            tail = tail.removesuffix("чистый контекст").strip()
        if tail.endswith(" resume=1") and "recognition_id=" in tail:
            tail = tail.removesuffix(" resume=1")
        fields = {}
        for term in tail.split():
            key, sep, value = term.partition("=")
            if not sep or key in fields:
                break
            if key == "sheets" and re.fullmatch(r"[1-9]\d{0,9}(?:,[1-9]\d{0,9})*", value):
                fields[key] = list(dict.fromkeys(map(int, value.split(","))))
            elif key in ("dtype", "jid", "recognition_id") and re.fullmatch(r"\d{1,10}", value):
                fields[key] = int(value)
            else:
                break
        else:
            target = {"inventory_id": int(match[1]), "dtype": fields.get("dtype", 0), "jid": fields.get("jid")}
            recognition_id, sheets = fields.get("recognition_id"), fields.get("sheets")
            if recognition_id is not None:
                if not 1 <= recognition_id <= 0xffffffff:
                    continue
                target["recognition_id"] = recognition_id
            if sheets is not None:
                if recognition_id is None or max(sheets) > 0xffffffff:
                    continue
                target["sheet_ids"] = sheets
            if (target["inventory_id"] <= 0xffffffff and target["dtype"] in (0, 1)
                    and (target["jid"] is None or 1 <= target["jid"] <= 0xffffffff)):
                result.append(target)
    return result


def enqueue(state: dict, jobs: list[dict]) -> int:
    def identity(target: dict) -> tuple:
        return (target["inventory_id"], target["dtype"], target.get("jid"), target.get("recognition_id"))

    existing = {identity(j["target"]) for j in state["jobs"]}
    first = len(state["jobs"]) if job(state) is None and deferred_job(state) is None else None
    count = 0
    for target in jobs:
        key = identity(target)
        if key in existing:
            continue
        existing.add(key)
        state["jobs"].append({"target": target, "done": False, "batch_id": None})
        count += 1
    if count and first is not None:
        state["notification_start"] = first
    return count


def job(state: dict) -> dict | None:
    return next((item for item in state["jobs"] if not item["done"] and not item.get("deferred")), None)


def deferred_job(state: dict) -> dict | None:
    return next((item for item in state["jobs"] if not item["done"] and item.get("deferred")), None)


def job_view(item: dict) -> dict:
    return {key: value for key, value in item.items() if key != "review_checkpoint"}


def reset_timestamp(value: object) -> float:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo else 0
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0


def record_quotas(state: dict, current: dict, now: float) -> dict:
    readings = {}
    for bucket in QUOTA_BUCKETS:
        entry = current.get(bucket) or {}
        reset = reset_timestamp(entry.get("reset_time"))
        remaining = entry.get("remaining_fraction")
        if reset <= now or type(remaining) not in (float, int) or not 0 <= remaining <= 1:
            continue
        previous = state["samples"].get(bucket, {})
        if previous.get("reset") == reset:
            remaining = min(remaining, previous["remaining"])
        elif previous.get("reset", 0) > reset:
            # A stale reply may still carry the previous window after a refresh.
            continue
        reading = {"remaining": remaining, "reset": reset}
        state["samples"][bucket] = readings[bucket] = reading
    return readings


def wait(reason: str, until: float, readings: dict | None = None) -> dict:
    return {"state": "waiting", "reason": reason, "retry_at": int(until), "quota": readings or {}}


def quota_gate(state: dict, now: float, current: dict) -> dict | None:
    readings = record_quotas(state, current, now)
    zero = {key: value["reset"] for key, value in state["samples"].items()
            if key in QUOTA_BUCKETS and value["reset"] > now and value["remaining"] == 0}
    if state.get("blocked_until", 0) > now:
        reset = (state.get("quota_wait") or {}).get("reset_at")
        return quota_wait(state, max(state["blocked_until"], *zero.values()) if zero else state["blocked_until"],
                          max([reset or 0, *zero.values()]) or None, readings)
    if zero:
        reset = max(zero.values())
        return quota_wait(state, reset, reset, readings)
    if len(readings) != len(QUOTA_BUCKETS):
        return wait("quota_unavailable", now + RECHECK, readings)
    settle = state.get("last_batch_at", 0) + NORMAL_SETTLE
    if settle > now and any(reading["remaining"] <= SETTLE_QUOTA_THRESHOLD for reading in readings.values()):
        return wait("usage_settling", settle, readings)
    return None


def quota_wait(state, retry_at, reset_at, readings=None):
    state["quota_wait"] = {"reset_at": ceil(reset_at) if reset_at else None, "retry_at": ceil(retry_at)}
    return wait("quota_exhausted", ceil(retry_at), readings)


def claim(state: dict, now: float, current: dict) -> dict:
    target = job(state)
    if not target:
        return {"state": "empty", "completed": sum(item["done"] for item in state["jobs"])}
    if state["hold"]:
        return {"state": "paused", "reason": state["hold"]}
    claimed = job_view(target)
    if state["active"]:
        return {"state": "busy", **state["active"], **claimed}
    blocked = None if target.get("review_checkpoint") else quota_gate(state, now, current)
    if blocked:
        state["next_check_at"] = blocked["retry_at"]
        return blocked
    state.pop("next_check_at", None)
    active = state["active"] = {"ticket": uuid.uuid4().hex, "started_at": int(now), "worker": None}
    return {"state": "ready", **active, **claimed, "results_file": checkpoint(target)}


def results_path(target: dict) -> Path | None:
    batch = target.get("batch_id")
    if not isinstance(batch, str) or not BATCH.fullmatch(batch):
        return None
    return Path(tempfile.gettempdir()).resolve() / "vo-ocr-results" / str(target["target"]["inventory_id"]) / batch / "results.json"


def checkpoint(target: dict) -> str | None:
    path = results_path(target)
    if path is None or path.resolve() != path or not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8-sig") as stream:
            result = json.load(stream)
    except (OSError, ValueError):
        return None
    return str(path) if isinstance(result, list) else None


def remove_scans(target: dict) -> None:
    path = results_path(target)
    if not path:
        return
    folder = path.parent / "scans"
    try:
        if folder.resolve() == folder and folder.is_dir():
            for image in folder.glob("*.jpg"):
                if re.fullmatch(r"[1-9]\d*\.jpg", image.name):
                    image.unlink(missing_ok=True)
            folder.rmdir()
    except OSError:
        # A live MCP server may be releasing the same files. The normal MCP cleanup still applies.
        pass


def remove_acknowledged_results(path: Path | None) -> None:
    try:
        if path is None or path.resolve() != path:
            return
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except (OSError, RuntimeError):
        pass


def worker_media(conversation: str):
    directory = queue_file().parent.resolve() / "brain" / conversation / ".system_generated" / "logs" / "media"
    if directory.resolve() != directory:
        raise ValueError("Unexpected Antigravity media directory")
    for image in directory.glob("*.jpg"):
        if re.fullmatch(r"step_\d+_media_\d+\.jpg", image.name) and not image.is_symlink():
            yield image


def retry_seconds(error: str) -> int:
    match = re.search(r"(?i)resets? in\s+((?:\d+\s*[hms]\s*){1,3})", error)
    if not match:
        return 0
    units = {"h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[unit.lower()] for n, unit in re.findall(r"(\d+)\s*([hms])", match[1], re.I))


def exhaust(state: dict, now: float, error: str) -> None:
    duration = retry_seconds(error)
    known = [entry["reset"] for key, entry in state["samples"].items()
             if entry["reset"] > now and (entry["remaining"] == 0 or key in error)]
    reset = max([now + duration if duration else 0, *known]) or None
    state["blocked_until"] = max(state.get("blocked_until", 0), reset or now + UNKNOWN_RESET_RECHECK)
    state["next_check_at"] = quota_wait(state, state["blocked_until"], reset)["retry_at"]
    state["last_batch_at"] = now


def active_job(state: dict, ticket: str) -> dict:
    if (state["active"] or {}).get("ticket") != ticket or (current := job(state)) is None:
        raise ValueError("Stale OCR queue ticket")
    return current


def finish(state: dict, ticket: str, outcome: str, now: float, detail: str = "") -> None:
    current = active_job(state, ticket)
    if outcome in ("complete", "more"):
        worker = state["active"].get("worker")
        if valid_conversation(worker):
            state.setdefault("media_pending", {})[worker] = ticket
        current.update(done=outcome == "complete", batch_id=None)
        state["last_batch_at"] = now
        state.pop("quota_wait", None)
        state.pop("blocked_until", None)
    elif outcome == "quota":
        remove_scans(current)
        exhaust(state, now, detail)
    elif outcome == "error":
        remove_scans(current)
        state["hold"] = detail[:600] or "worker_error"
    else:  # recover: the controller has verified that the previous worker is gone
        remove_scans(current)
    state["active"] = None


def worker_marker(payload: dict) -> tuple[str, str] | None:
    try:
        with Path(payload["transcriptPath"]).open(encoding="utf-8") as stream:
            for _ in range(8):
                record = json.loads(next(stream))
                if record.get("type") == "USER_INPUT":
                    return None
                if record.get("type") == "SYSTEM_MESSAGE" and (match := MARKER.search(record.get("content") or "")):
                    return match[1], match[2]
    except (KeyError, OSError, ValueError, TypeError, StopIteration):
        pass
    return None


def hook(payload: dict) -> dict:
    conversation = payload.get("conversationId")
    if not valid_conversation(conversation) or antigravity_surface(
        payload.get("transcriptPath"), conversation, require_file=False,
    ) != "antigravity-app":
        return {}
    event = payload.get("hookEventName")
    if event == "PreInvocation":
        if queue_file().exists() and (marker := worker_marker(payload)):
            owner, ticket = marker
            with session(owner) as state:
                if (state["active"] or {}).get("ticket") == ticket:
                    state["active"]["worker"] = conversation
            return {}
        last_input = payload.get("lastUserInput")
        pending = targets(last_input)
        scheduled = isinstance(last_input, str) and last_input.splitlines()[:1] in (
            [f"VO_OCR_QUOTA_RETRY:{conversation}"], [f"VO_OCR_TICK:{conversation}"],
        )
        if not pending and not scheduled:
            return {}
        with session(conversation) as state:
            checked_early = (payload.get("invocationNum") == 0 and scheduled and not state["active"]
                             and not state["hold"] and job(state) and time.time() < state.get("next_check_at", 0))
            if pending and not payload.get("invocationNum"):
                state["notification_chat"] = conversation
        if checked_early:
            return {"terminationBehavior": "terminate"}
        if pending and not payload.get("invocationNum"):
            message = (f"UUID беседы OCR: {conversation}. "
                       "Используй раздел «Очередь Antigravity App» скилла recognize-inventory. "
                       "Передай исходные команды в inventory_recognition_queue с action=start и этим UUID. "
                       "При choice_required спроси пользователя, продолжить или начать заново. Не запускай подагентов вручную.")
            return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    elif event == "Stop":
        reason, error = payload.get("terminationReason"), str(payload.get("error") or "")
        if not queue_file().exists():
            return {}
        marker = worker_marker(payload)
        if marker:
            owner, ticket = marker
            with session(owner) as state:
                pending = state.get("media_pending", {})
                if pending.get(conversation) == ticket:
                    for image in worker_media(conversation):
                        image.unlink(missing_ok=True)
                    del pending[conversation]
        if reason not in ("ERROR", "USER_CANCELED"):
            return {}
        owner, ticket = marker or (conversation, None)
        with session(owner) as state:
            if not job(state):
                return {}
            if reason == "USER_CANCELED":
                state["hold"] = "cancelled_by_user"
                if ticket and (state["active"] or {}).get("ticket") == ticket:
                    finish(state, ticket, "recover", time.time())
            elif QUOTA_ERROR.search(error):
                if ticket and (state["active"] or {}).get("ticket") == ticket:
                    finish(state, ticket, "quota", time.time(), error)
                elif not ticket:
                    exhaust(state, time.time(), error)
    return {}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("hook", "enqueue", "next", "status", "work", "batch", "finish", "pause", "resume"))
    parser.add_argument("conversation", nargs="?")
    parser.add_argument("args", nargs="*")
    params = parser.parse_args()
    if params.action == "hook":
        try:
            print(json.dumps(hook(json.loads(sys.stdin.buffer.read().decode("utf-8")))))
        except (OSError, ValueError, TypeError, sqlite3.Error):
            print("{}")
        return

    acknowledged = None
    with session(params.conversation) as state:
        action, args = params.action, params.args
        result = {"state": "ok"}
        if action == "enqueue":
            new = targets("\n".join("recognize-inventory " + item.replace(":", " ") for item in args))
            if len(new) != len(args) or not new:
                parser.error("Expected ID[:dtype=TYPE][:jid=ID] for each target")
            result["added"] = enqueue(state, new)
        elif action == "next":
            current = app_quota() if job(state) and not state["active"] and not state["hold"] else {}
            result = claim(state, time.time(), current)
        elif action == "status":
            current = job(state) or deferred_job(state)
            result = {"active": state["active"], "hold": state["hold"], "current": job_view(current) if current else None,
                      "pending": sum(not j["done"] for j in state["jobs"]), "completed": sum(j["done"] for j in state["jobs"]),
                      "deferred": sum(not j["done"] and bool(j.get("deferred")) for j in state["jobs"]),
                      "blocked_until": int(state.get("blocked_until", 0)), "next_check_at": state.get("next_check_at")}
        elif action == "work":
            if len(args) != 1:
                parser.error("Expected TICKET")
            current = active_job(state, args[0])
            if state["hold"]:
                result = {"state": "paused", "reason": state["hold"]}
            else:
                result = {"state": "ready", **job_view(current), "results_file": checkpoint(current)}
        elif action == "batch":
            if len(args) != 2 or not BATCH.fullmatch(args[1]):
                parser.error("Expected TICKET BATCH_ID")
            current = active_job(state, args[0])
            current["batch_id"] = args[1]
            path = results_path(current)
            if path.resolve() != path:
                raise ValueError("Unexpected OCR scratch path")
            path.parent.mkdir(parents=True, exist_ok=True)
            result["results_file"] = str(path)
        elif action == "finish":
            if len(args) < 2 or args[1] not in ("complete", "more", "quota", "error", "recover"):
                parser.error("Expected TICKET complete|more|quota|error|recover [DETAIL]")
            if args[1] in ("complete", "more"):
                current = active_job(state, args[0])
                acknowledged = results_path(current)
                remove_scans(current)
            finish(state, args[0], args[1], time.time(), " ".join(args[2:]))
        elif action == "pause":
            state["hold"] = "paused_by_user"
        elif action == "resume":
            state["hold"] = None
    remove_acknowledged_results(acknowledged)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
