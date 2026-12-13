"""Capture token counters, Gemini quota snapshots and model metadata for OCR."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

OCR_TOOLS = ("inventory_recognition_images", "inventory_recognition_submit", "inventory_recognition_exchange",
             "inventory_recognition_empty", "inventory_benchmark_exchange")
APP_QUOTA_RPC = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"


def snapshot_path(conversation_id: str) -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "velikie-opisi-usage" / f"{conversation_id}.json"


def valid_conversation(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9-]{36}", value) is not None


def antigravity_surface(transcript: object, conversation: str, *, require_file: bool = True) -> str | None:
    if not isinstance(transcript, str) or not valid_conversation(conversation):
        return None
    try:
        path = Path(transcript).expanduser().resolve()
        if path.name not in ("transcript.jsonl", "transcript_full.jsonl"):
            return None
        for surface, directory in (("antigravity-app", "antigravity"), ("antigravity-cli", "antigravity-cli")):
            logs = (Path.home() / ".gemini" / directory / "brain" / conversation / ".system_generated" / "logs").resolve()
            if path.parent == logs and (not require_file or path.is_file()):
                return surface
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def statusline(payload: dict) -> None:
    conversation = payload.get("conversation_id")
    counters = payload.get("context_window")
    if not valid_conversation(conversation) or not isinstance(counters, dict):
        return
    input_tokens = counters.get("total_input_tokens")
    output_tokens = counters.get("total_output_tokens")
    if any(type(count) is not int or count < 0 for count in (input_tokens, output_tokens)):
        return
    quotas = payload.get("quota") or {}
    quota = {}
    for bucket, entry in quotas.items():
        if re.fullmatch(r"gemini(?:-[a-z0-9][a-z0-9-]{0,40})?", bucket) and isinstance(entry, dict) and not entry.get("disabled"):
            quota[bucket] = {key: entry.get(key) for key in ("remaining_fraction", "reset_time")}
    snapshot = {"conversation_id": conversation, "input_tokens": input_tokens, "output_tokens": output_tokens,
                "token_source": "statusline",
                "captured_at_ms": time.time_ns() // 1_000_000, "quota": quota,
                **model_fields(payload.get("model"))}
    path = snapshot_path(conversation)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(snapshot, handle)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def model_fields(model: object) -> dict:
    effort = None
    if isinstance(model, dict):
        effort = model.get("effort")
        model = model.get("id") or model.get("display_name")
    if not isinstance(model, str):
        return {}
    model = re.sub(r"\s*\(([A-Za-z]+)\)$", r"-\1", model.strip().lower())
    model = re.sub(r"[.\s]+", "-", model)
    match = re.search(r"-(minimal|low|medium|high|xhigh|max)$", model)
    if match:
        effort = effort or match.group(1)
        model = model[:match.start()]
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", model):
        return {}
    fields = {"model": model}
    if effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
        fields["effort"] = effort
    return fields


def transcript_snapshot(payload: dict, conversation: str) -> dict:
    path_value = payload.get("transcriptPath")
    if not isinstance(path_value, str):
        return {}
    path = Path(path_value).expanduser().resolve()
    if path.name not in ("transcript.jsonl", "transcript_full.jsonl") or path.parent.parent.parent.name != conversation:
        return {}
    if path.parent.name != "logs" or path.parent.parent.name != ".system_generated":
        return {}
    compact = path.with_name("transcript.jsonl")
    if compact.is_file():
        path = compact
    input_tokens = output_tokens = 0
    model = None
    step_index = payload.get("stepIdx")
    counted = set()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                step = json.loads(line)
            except ValueError:
                continue
            if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE" or step.get("status") != "DONE":
                continue
            index = step.get("step_index")
            if type(index) is not int or index in counted or (type(step_index) is int and index >= step_index):
                continue
            counts = [step.get("input_tokens"), step.get("cache_read_tokens", 0), step.get("output_tokens")]
            if any(type(value) is not int or value < 0 for value in counts):
                continue
            counted.add(index)
            input_tokens += counts[0] + counts[1]
            output_tokens += counts[2]
            model = step.get("model") or model
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "token_source": "transcript",
            **model_fields(model)}


def app_quota(transcript: object = None) -> dict:
    try:
        app_dir = Path.home() / ".gemini" / "antigravity"
        if transcript is not None:
            if not isinstance(transcript, str) or not Path(transcript).expanduser().resolve().is_relative_to(app_dir / "brain"):
                return {}
        hub = max((app_dir / "daemon").glob("hub_*.json"), key=lambda path: path.stat().st_mtime_ns, default=None)
        if hub is None:
            return {}
        metadata = json.loads(hub.read_text(encoding="utf-8"))
        port = metadata.get("httpPort")
        token = metadata.get("csrfToken")
        if type(port) is not int or not 1 <= port <= 65535 or hub.name != f"hub_{port}.json":
            return {}
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
            return {}
        with closing(HTTPConnection("127.0.0.1", port, timeout=2.0)) as connection:
            connection.request("POST", APP_QUOTA_RPC, "{}", {
                "Content-Type": "application/json", "Connect-Protocol-Version": "1", "X-Codeium-Csrf-Token": token,
            })
            with connection.getresponse() as response:
                if response.status != 200:
                    return {}
                groups = json.load(response)["response"]["groups"]

        quota = {}
        for group in groups:
            for bucket in group.get("buckets", []):
                key = bucket.get("bucketId")
                remaining = bucket.get("remainingFraction")
                reset = bucket.get("resetTime")
                if (key in ("gemini-weekly", "gemini-5h") and not bucket.get("disabled")
                        and type(remaining) in (float, int) and 0 <= remaining <= 1 and isinstance(reset, str)):
                    quota[key] = {"remaining_fraction": remaining, "reset_time": reset}
        return quota
    except (OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException):
        return {}


def pre_tool_use(payload: dict) -> dict:
    call = payload.get("toolCall") or {}
    tool = call.get("name", "")
    args = call.get("args") or {}
    conversation = payload.get("conversationId")
    result = {"decision": "allow"}
    wrap = tool == "call_mcp_tool"
    name = str(args.get("ToolName", "")).strip('"') if wrap else tool
    if not isinstance(name, str) or not name.endswith(OCR_TOOLS):
        return result
    if not valid_conversation(conversation):
        return result

    now = time.time_ns() // 1_000_000
    current_model = model_fields(payload.get("modelName"))
    snapshot = {"conversation_id": conversation, "captured_at_ms": now, **current_model}
    try:
        live = json.loads(snapshot_path(conversation).read_text(encoding="utf-8"))
        if live["conversation_id"] == conversation and 0 <= now - live["captured_at_ms"] <= 5000:
            snapshot.update(live)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if "input_tokens" not in snapshot:
        try:
            snapshot.update(transcript_snapshot(payload, conversation))
        except OSError:
            pass
    if "input_tokens" not in snapshot and "model" not in snapshot:
        return result
    surface = antigravity_surface(payload.get("transcriptPath"), conversation)
    if surface:
        snapshot["client_surface"] = surface
    if current_model:
        if current_model["model"] != snapshot.get("model"):
            snapshot.pop("effort", None)
        snapshot.update(current_model)
    if "input_tokens" in snapshot and not snapshot.get("quota"):
        quota = app_quota(payload.get("transcriptPath") or "")
        if quota:
            snapshot["quota"] = quota
    if not wrap:
        result["overwrite"] = {"usage_snapshot": snapshot}
        return result

    arguments = args.get("Arguments")
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError:
        return result
    if isinstance(parsed, dict):
        updated = {**parsed, "usage_snapshot": snapshot}
        result["overwrite"] = {"Arguments": json.dumps(updated, ensure_ascii=False) if isinstance(arguments, str) else updated}
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("event", choices=("statusline", "pre-tool-use", "limits"))
    event = parser.parse_args().event
    if event == "limits":
        quota = app_quota()
        for key, label in (("gemini-weekly", "Weekly remaining"), ("gemini-5h", "5-hour remaining")):
            entry = quota.get(key)
            remaining = f"{entry['remaining_fraction']:.2%}" if entry is not None else "unavailable"
            print(f"{label}: {remaining}")
        return
    try:
        # Antigravity pipes UTF-8, while Windows Python decodes pipes with the ANSI code page.
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if event == "statusline":
            statusline(payload)
        else:
            sys.stdout.buffer.write(json.dumps(pre_tool_use(payload)).encode("utf-8") + b"\n")
    except (OSError, ValueError, TypeError, AttributeError):
        if event == "pre-tool-use":
            print('{"decision":"allow"}')


if __name__ == "__main__":
    main()
