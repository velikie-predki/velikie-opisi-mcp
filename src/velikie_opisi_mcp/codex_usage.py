"""Record Codex OCR usage at MCP tool boundaries without a model call."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


TOOL = re.compile(r"mcp__velikie[-_]opisi[-_]public(?:[-_]prod)?__inventory_(?:recognition_(?:images|exchange|submit)|benchmark_exchange)")
SESSION_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
USAGE_RECORDS = ('"token_usage_record"', '"token_count"', '"turn_context"')


def rollout_path(payload: dict) -> Path | None:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    sessions = (home / "sessions").resolve()
    session = payload.get("session_id")
    transcript = payload.get("transcript_path")
    if isinstance(transcript, str) and transcript:
        path = Path(transcript).resolve()
        if path.is_relative_to(sessions) and path.is_file() and path.name.startswith("rollout-"):
            return path
    if isinstance(session, str) and SESSION_ID.fullmatch(session):
        candidates = list(sessions.glob(f"*/*/*/rollout-*-{session}.jsonl"))
        if len(candidates) == 1:
            path = candidates[0].resolve()
            if path.is_relative_to(sessions) and path.is_file():
                return path
    return None


def quota_windows(limits: dict) -> dict:
    windows = {10080: "codex-weekly", 300: "codex-5h"}
    quota = {}
    for field in ("primary", "secondary"):
        window = limits.get(field)
        if not isinstance(window, dict):
            continue
        minutes = window.get("window_minutes")
        used = window.get("used_percent")
        resets = window.get("resets_at")
        if type(minutes) is not int or minutes not in windows or type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        if type(resets) is int and 0 < resets <= 253402300799:
            quota[windows[minutes]] = {
                "remaining_fraction": (100 - used) / 100,
                "reset_time": datetime.fromtimestamp(resets, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
    return quota


def snapshot(path: Path, model: object) -> dict:
    tokens = None
    quota = {}
    effort = None
    with path.open(encoding="utf-8") as transcript:
        header = json.loads(transcript.readline())
        session = header.get("payload", {}).get("id")
        if (header.get("type") != "session_meta" or not isinstance(session, str)
                or not SESSION_ID.fullmatch(session) or not path.name.endswith(f"-{session}.jsonl")):
            return {}
        for line in transcript:
            if not any(record in line for record in USAGE_RECORDS):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            data = event.get("payload")
            if not isinstance(data, dict):
                continue
            if event.get("type") == "turn_context":
                effort = data.get("effort")
                model = data.get("model") or model
            elif event.get("type") == "token_usage_record":
                tokens = data.get("thread_token_usage") or tokens
            elif event.get("type") == "event_msg" and data.get("type") == "token_count":
                info = data.get("info") or {}
                tokens = info.get("total_token_usage") or tokens
                limits = data.get("rate_limits")
                if isinstance(limits, dict) and limits.get("limit_id") in (None, "codex"):
                    quota = quota_windows(limits)
    result = {"conversation_id": session, "captured_at_ms": time.time_ns() // 1_000_000, "token_source": "codex-transcript"}
    if isinstance(model, str):
        result["model"] = model
    if isinstance(effort, str):
        result["effort"] = effort
    if isinstance(tokens, dict) and all(type(tokens.get(key)) is int and tokens[key] >= 0 for key in ("input_tokens", "output_tokens")):
        result.update(input_tokens=tokens["input_tokens"], output_tokens=tokens["output_tokens"], quota=quota)
    return result


def hook_response(payload: dict) -> dict:
    name = payload.get("tool_name")
    args = payload.get("tool_input")
    if payload.get("hook_event_name") != "PreToolUse" or not isinstance(name, str) or not TOOL.fullmatch(name) or not isinstance(args, dict):
        return {}
    path = rollout_path(payload)
    usage = snapshot(path, payload.get("model")) if path is not None else {}
    if not usage:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "updatedInput": {**args, "usage_snapshot": usage}}}


def main() -> None:
    try:
        result = hook_response(json.load(sys.stdin.buffer))
    except (OSError, ValueError, AttributeError, OverflowError, RuntimeError):
        return
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
