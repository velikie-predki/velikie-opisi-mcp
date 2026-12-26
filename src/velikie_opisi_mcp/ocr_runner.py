"""Run the local owner's selected MCP jobs. Never accept an arbitrary model prompt or endpoint."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from . import antigravity_queue as queue, ocr_agent as ocr, ocr_cleanup
from .ocr_events import OcrValidationError, error_detail, record, reason, quota_levels, run_for_batch, target_name
from .ocr_monitor import MonitorStartError, launch as launch_monitor

DEFAULT_MODEL = "gemini-4-carbon"
INVENTORY_EFFORT = "low"
NETWORK_DELAYS = (30, 60, 120, 300, 600)
SITE_SYNC_INTERVAL = 180
SITE_SYNC_BATCH = 20
REVIEW_RESPONSE_ATTEMPTS = 5
REVIEW_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def whole_inventory(target):
    return (not target.get("dtype") and target.get("jid") in (None, -1)
            and not target.get("sheet_ids"))


def monitor_link(conversation):
    try:
        return {"monitor_url": launch_monitor(conversation)}
    except MonitorStartError as exc:
        return {"monitor_error": str(exc)}


def command_for(target):
    command = f"/recognize-inventory {target['inventory_id']}"
    for key in ("dtype", "jid", "recognition_id"):
        if target.get(key):
            command += f" {key}={target[key]}"
    if target.get("sheet_ids"):
        command += " sheets=" + ",".join(map(str, target["sheet_ids"]))
    return command


def run_request(client, target, action):
    request = dict(target, did=target["inventory_id"], jid=target.get("jid") or -1, action=action)
    if action == "status":
        request.update(include_results=False, limit=1)
    data = client.inventory_recognition(request)
    expected = target.get("recognition_id")
    actual = data.get("recognition_id")
    if type(actual) is not int or actual < 1 or (expected and (
            (action == "restart" and (data.get("source_recognition_id") != expected or actual == expected))
            or (action != "restart" and actual != expected))):
        raise ValueError("Сайт не подтвердил номер запуска")
    return data


def review_pending(receipt):
    return any(receipt.get(f"{kind}_review_pending") for kind in ("inventory", "document", "tree"))


def review_window(status):
    for kind in ("inventory", "document", "tree"):
        if window := status.get(f"{kind}_review"):
            return kind, window
    return None, None


def prepare_runs(client, tasks, commands, choice, owner, labels, sizes):
    """Resolve legacy commands exactly once, before anything enters the runnable queue."""
    choices = []
    restart = []
    for task, command in zip(tasks, commands):
        explicit = task.get("recognition_id")
        if choice and not explicit:
            raise ValueError("Для выбора укажите recognition_id из ответа choice_required")
        status = run_request(client, task, "status")
        task["recognition_id"] = status["recognition_id"]
        if type(status.get("total")) is int:
            sizes[task["recognition_id"]] = status["total"]
        if "object_label" in status:
            label = status["object_label"] or {}
            fields = ("cipher", "title") if task["dtype"] == 1 else ("cipher",)
            parts = [label.get(field) for field in fields] if isinstance(label, dict) else []
            labels[target_name(task)] = " · ".join(value.strip() for value in parts
                                                  if isinstance(value, str) and value.strip())
        if choice == "review":
            if not status.get("complete") or status.get("requires_restart") or not review_window(status)[1]:
                raise ValueError("Проверка недоступна для этого запуска. Нужна завершённая опись или документ MCP.")
            continue
        if not (status.get("recognized") or status.get("started") or status.get("requires_restart")
                or status.get("complete") or (choice == "new" and len(tasks) == 1)):
            continue
        if review_pending(status) and status.get("complete") and choice != "new":
            continue
        if choice == "new":
            restart.append(task)
        elif choice == "continue" or (explicit and command.strip().endswith(" resume=1")):
            if status.get("requires_restart") or status.get("complete") or status.get("cancelled"):
                raise ValueError("Продолжить этот запуск нельзя. Начните новый.")
        else:
            choices.append({k: status.get(k) for k in ("recognition_id", "recognized", "total", "effort",
                                                        "complete", "cancelled", "requires_restart")})
    if choices:
        return dict(conversation=owner, started=False, choice_required=True, runs=choices,
                    commands=[command_for(t) for t in tasks],
                    question="Продолжить прежний запуск или начать новый с первого листа? Результаты сохранятся раздельно.")
    for task in restart:
        data = run_request(client, task, "restart")
        task["recognition_id"] = data["recognition_id"]


def bind_saved_run(owner, item, required=True):
    target = item["target"]
    ids = {target.get("recognition_id"), (item.get("receipt") or {}).get("recognition_id"), item.get("review_id")}
    if not target.get("recognition_id"):
        ids.add(run_for_batch(owner, target, item.get("batch_id")))
    ids.discard(None)
    if len(ids) > 1 or any(type(i) is not int or i < 1 for i in ids):
        raise ValueError("Номера запуска в очереди, квитанции или журнале не совпадают")
    if ids:
        target["recognition_id"] = ids.pop()
    elif required:
        raise ValueError("В старой очереди нет номера запуска. Используйте команду из истории на сайте.")
    return target


def cancel_current(owner, client, recognition_id):
    if not recognition_id:
        raise ValueError("Для отмены укажите recognition_id из status")
    with queue.session(owner) as state:
        if state.get("site") != client.site:
            raise ValueError("Очередь другого сайта")
        for item in state["jobs"]:
            if item.get("cancelled") and item["target"].get("recognition_id") == recognition_id:
                return item["receipt"]
        item = queue.job(state) or queue.deferred_job(state)
        if not item or bind_saved_run(owner, item)["recognition_id"] != recognition_id:
            raise ValueError("Указанный запуск не является текущим в этой очереди")
        target = item["target"].copy()
        state["hold"] = "cancel_pending"
        state["cancelling"] = recognition_id
    record(owner, "cancel_pending", target)
    receipt = run_request(client, target, "cancel")
    cancelled = receipt.get("cancelled") is True
    if not cancelled and receipt.get("complete") is not True:
        raise ValueError("Сайт не подтвердил отмену. Повторите cancel.")
    with queue.session(owner) as state:
        if state.get("cancelling") != recognition_id:
            return receipt
        item = queue.job(state) or queue.deferred_job(state)
        item.update(done=True, cancelled=cancelled, receipt=receipt)
        item.pop("review_checkpoint", None)
        item.pop("deferred", None)
        hold = "paused_by_user" if queue.job(state) or queue.deferred_job(state) else ("cancelled" if cancelled else None)
        state.update(active=None, last_receipt=receipt, hold=hold)
        state.pop("cancelling")
        state.pop("next_check_at", None)
    record(owner, "cancel" if cancelled else "complete", target,
           recognized=receipt.get("recognized"), total=receipt.get("total"))
    return receipt


def reconcile_cancelled(owner, client):
    from .client import LoginThrottled
    with queue.session(owner) as state:
        if state.get("site") != client.site:
            raise ValueError("Очередь другого сайта")
        now = time.time()
        if now < state.get("next_site_sync", 0):
            return {"cancelled": []}
        targets = [item["target"].copy() for item in state["jobs"]
                   if not item["done"] and item["target"].get("recognition_id")]
        if not targets:
            return {"cancelled": []}
        start = state.get("site_sync_offset", 0) % len(targets)
        window = (targets[start:] + targets[:start])[:SITE_SYNC_BATCH]
        state["next_site_sync"] = now + SITE_SYNC_INTERVAL
        state["site_sync_offset"] = start + len(window)

    removed = []
    for target in window:
        try:
            receipt = run_request(client, target, "status")
        except LoginThrottled as error:
            return {"cancelled": removed, "retry_after": error.delay}
        except (RuntimeError, ValueError):
            continue
        if receipt.get("cancelled") is not True:
            continue
        with queue.session(owner) as state:
            current = queue.job(state) or queue.deferred_job(state)
            item = next((item for item in state["jobs"] if not item["done"] and item["target"] == target), None)
            if state.get("site") != client.site or item is None:
                continue
            path = queue.results_path(item)
            item.update(done=True, cancelled=True, receipt=receipt)
            item.pop("review_checkpoint", None)
            item.pop("deferred", None)
            if item is current:
                state.update(active=None, last_receipt=receipt)
                if state.get("cancelling") == target["recognition_id"]:
                    state.pop("cancelling")
                    state["hold"] = "paused_by_user"
                if not queue.job(state) and not queue.deferred_job(state):
                    state["hold"] = "cancelled"
        if item is current:
            record(owner, "cancel", target, recognized=receipt.get("recognized"), total=receipt.get("total"))
        queue.remove_acknowledged_results(path)
        removed.append(target["recognition_id"])
    return {"cancelled": removed}


def control(action, conversation=None, commands=None, effort=None, model=None, run_choice=None, recognition_id=None, *,
            site=None, link_monitor=True):
    if not conversation:
        if action not in ("start", "one") or not commands:
            raise ValueError("Укажите ID очереди")
        conversation = str(uuid.uuid4())
    tasks = []
    if commands and any(command.strip().endswith(" review=1") for command in commands):
        if run_choice not in (None, "review") or not all(c.strip().endswith(" review=1") for c in commands):
            raise ValueError("Передавайте команды проверки отдельно от распознавания")
        run_choice = "review"
        commands = [c.strip().removesuffix(" review=1") for c in commands]
    for command in commands or []:
        items = queue.targets(command)
        if len(items) != 1 or len(command.splitlines()) != 1:
            raise ValueError("Неверная команда распознавания")
        tasks.extend(items)
    if tasks and action not in ("start", "one"):
        raise ValueError("Команды допустимы только при запуске")
    if action in ("start", "one") and not tasks:
        raise ValueError("Передайте commands из команды сайта. Для продолжения используйте resume.")
    if (run_choice and not tasks) or (recognition_id and action != "cancel"):
        raise ValueError("Проверьте параметры действия очереди")
    if tasks and all(whole_inventory(t) for t in tasks):
        effort = None
    if action == "monitor":
        with queue.session(conversation) as state:
            if not state["jobs"]:
                raise ValueError("Очередь не найдена")
        return dict(conversation=conversation, **monitor_link(conversation))
    from .client import Client
    from .antigravity_usage import model_fields
    if model and model_fields(model).get("model") != model:
        raise ValueError("Invalid model ID")
    client = Client() if site is None else Client(site)
    notification_chat = None
    labels = {}
    sizes = {}
    try:
        site = client.site
        if action == "cancel":
            return cancel_current(conversation, client, recognition_id)
        if action == "reconcile":
            return reconcile_cancelled(conversation, client)
        login_env = {}
        if action in ("one", "resume"):
            saved_review = False
            if action == "resume":
                with queue.session(conversation) as state:
                    saved_review = bool((queue.job(state) or {}).get("review_checkpoint"))
            try:
                login_env = ocr.require_login(use_desktop=True)
            except (OSError, RuntimeError):
                if not saved_review:
                    raise
        if tasks:
            with queue.session(conversation) as state:
                if state.get("site", site) != site:
                    raise ValueError("Очередь создана для другого сайта")
                if state.get("cancelling"):
                    raise ValueError("Сначала повторите cancel до подтверждения отмены сайтом")
            response = prepare_runs(client, tasks, commands, run_choice, conversation, labels, sizes)
            if response:
                return response
            with queue.session(conversation) as state:
                notification_chat = state.get("notification_chat")
                current = queue.job(state)
                if run_choice == "review" and state["jobs"]:
                    conversation = str(uuid.uuid4())
                    current = None
                if current:
                    bind_saved_run(conversation, current, required=False)
                if current and (state["hold"] or run_choice == "new" or not current["target"].get("recognition_id")
                                or (effort and state.get("effort") != effort)):
                    if current["target"] != tasks[0]:
                        # Keep the old paused queue, including any local checkpoint.
                        conversation = str(uuid.uuid4())
                    elif state["active"]:
                        raise ValueError("Дождитесь остановки текущей пачки")
    finally:
        client.close()
    launch = False
    with queue.session(conversation) as state:
        if state.setdefault("site", site) != site:
            raise ValueError("Очередь создана для другого сайта")
        if state.get("cancelling") and action != "status":
            raise ValueError("Повторите cancel до подтверждения отмены сайтом")
        if tasks:
            if notification_chat:
                state.setdefault("notification_chat", notification_chat)
            if labels:
                state.setdefault("monitor_labels", {}).update(labels)
            queue.enqueue(state, tasks)
            for item in state["jobs"]:
                run = item["target"].get("recognition_id")
                if run in sizes:
                    item["planned_sheets"] = sizes[run]
            if run_choice == "review":
                for item in state["jobs"]:
                    if item["target"] in tasks and not item["done"]:
                        item["review_id"] = item["target"]["recognition_id"]
            if queue.job(state) and queue.job(state)["target"] == tasks[0]:
                state["hold"] = None
        if action == "pause":
            state["hold"] = "paused_by_user"
        if action in ("start", "one", "resume") and all(
                whole_inventory(j["target"]) for j in state["jobs"] if not j["done"]):
            state["effort"] = effort = INVENTORY_EFFORT
        if action == "resume":
            deferred = queue.deferred_job(state) if not queue.job(state) else None
            if not queue.job(state) and deferred is None:
                raise ValueError("В очереди нет незавершённых запусков")
            for item in state["jobs"]:
                if not item["done"] and (not item.get("deferred") or item is deferred):
                    bind_saved_run(conversation, item)
            if effort and state.get("effort") and effort != state["effort"]:
                return dict(conversation=conversation, started=False, choice_required=True,
                            commands=[command_for(j["target"]) for j in state["jobs"] if not j["done"]],
                            question="Вы изменили effort. Продолжить этот запуск или начать новый?")
            if deferred is not None:
                deferred.pop("deferred", None)
                if failures := deferred.get("review_failures"):
                    failures["attempts"] = 0
            state["hold"] = None
        runnable = queue.job(state)
        if action in ("start", "one", "resume") and runnable and not state["hold"]:
            if not runnable.get("review_checkpoint"):
                ocr.cli()
            if not state["active"]:
                if model:
                    state["model"] = model
                if effort:
                    state["effort"] = effort
            launch = True
        pending = [j for j in state["jobs"] if not j["done"]]
        current = runnable or queue.deferred_job(state)
        if current:
            current = queue.job_view(current)
            if action == "status":
                current["target"] = current["target"].copy()
                bind_saved_run(conversation, current, required=False)
        result = dict(conversation=conversation, pending=len(pending), completed=len(state["jobs"]) - len(pending),
                      deferred=sum(bool(item.get("deferred")) for item in pending),
                      hold=state["hold"], active=state["active"], retry_at=state.get("next_check_at"),
                      current=current, last_receipt=state.get("last_receipt"))
        if state.get("quota_wait"):
            result["quota_reset_at"] = state["quota_wait"]["reset_at"]
        if state.get("last_receipt") and not pending:
            result["receipts"] = [j["receipt"] for j in state["jobs"] if "receipt" in j]
    if action != "status":
        record(conversation, action, count=len(pending))
    if launch:
        args = [sys.executable, "-m", "velikie_opisi_mcp.ocr_runner", conversation, action]
        env = {key: value for key, value in {**os.environ, **login_env}.items() if value is not None}
        if site is not None:
            env["VO_URL"] = site
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=os.name != "nt",
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                                env=env)
        # Reap children in long-lived stdio servers. A second process exits at the exclusive lock.
        import threading
        threading.Thread(target=proc.wait, daemon=True).start()
        result["started"] = True
        if link_monitor:
            result.update(monitor_link(conversation))
    return result


def call(target, action, **params):
    from .server import _inventory_recognition
    return asyncio.run(_inventory_recognition(action=action, **target, **params))


def checkpoint(owner, ticket, batch_id, results, usage, targets=None):
    if not queue.BATCH.fullmatch(batch_id):
        raise OcrValidationError("Неверный идентификатор пачки при сохранении результата")
    with queue.session(owner) as state:
        if state.get("cancelling"):
            raise RuntimeError("Отмена запрошена")
        current = queue.active_job(state, ticket)
        current.update(batch_id=batch_id, usage_snapshot=usage)
        current["scan_cleanup"] = dict(batch_id=batch_id, targets=targets,
                                       workers=[usage.get("conversation_id")])
        path = queue.results_path(current)
        if path.resolve() != path:
            raise OcrValidationError("Файл результата находится вне ожидаемого каталога пачки")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            json.dump(results, tmp, ensure_ascii=False, allow_nan=False)
        os.replace(tmp.name, path)
    return path


def submit(target, path, usage):
    from .server import inventory_recognition_submit
    return asyncio.run(inventory_recognition_submit(
        **target, batch_id=path.parent.name, results_file=str(path), usage_snapshot=usage))


INVENTORY_STRUCTURE = {"caseChapterYear", "caseChapterShort", "caseChapterSub", "caseNumOriginal", "caseNumOld"}
INVENTORY_TEXT = {"caseTitle", "caseRemark", "caseChapterShort", "caseChapterSub", "caseDocTitle", "caseDocRemark"}
INVENTORY_RULES = """
В edits разрешены только изменившиеся поля из editable конкретной строки.
Заголовки и примечания могут быть обрезаны для показа. Не переписывай и не дополняй оригиналы.
Проверяй язык каждого значения, даже при русском заголовке дела. Укажи все языки записей в languages.
Переводи каждое нерусское значение в доступный ключ _transRu, включая рубрики и примечания. Готовые переводы скрыты.
Верхний fields содержит только подтверждённые по скану ключи из missing_fields при inspect_form.
Если исправлений нет, верни edits: []. Не копируй строки из задания в ответ.
"""


def inventory_editable(target, status, window):
    """Older servers hide existing translations along with missing ones. Read just this sheet."""
    rows = window["tasks"][0].get("rows", [])
    if all("editable" in row for row in rows):
        return
    offset = 0
    while True:
        sheet = next((s for s in status["sheets"] if s["image_id"] == window["image_id"]), None)
        if sheet:
            break
        following = status.get("next_offset")
        if type(following) is not int or following <= offset:
            raise OcrValidationError("Не найден лист сверки описи")
        offset = following
        status = call(target, "status", offset=offset, limit=50, include_results=False)
    result = call(target, "status", offset=sheet["position"] - 1, limit=1, include_results=True)
    saved = result["sheets"]
    if result.get("requires_restart") or len(saved) != 1 or saved[0]["image_id"] != window["image_id"]:
        raise OcrValidationError("Лист сверки описи изменился")
    for row in rows:
        index = row["row"] - 1
        if not 0 <= index < len(saved[0]["rows"]):
            raise OcrValidationError("Строка сверки описи изменилась")
        old = saved[0]["rows"][index]
        keys = set(row["check"])
        if window["tasks"][0]["inspect_form"]:
            keys.update(INVENTORY_STRUCTURE)
        keys.update(k + "_transRu" for k in INVENTORY_TEXT
                    if (k in keys or old.get(k)) and not old.get(k + "_transRu"))
        row["editable"] = sorted(keys)


def protect_inventory_fields(window, answer):
    """Keep eligible corrections even if the model echoed read-only source fields."""
    rows = {row["row"]: row for row in window["tasks"][0].get("rows", [])}
    edits, seen = [], set()
    skipped = 0
    if not isinstance(answer.get("edits"), list):
        raise ocr.ModelResponseError("В ответе сверки поле edits должно быть массивом правок")
    for key in ("fields", "languages"):
        values = answer.get(key)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ocr.ModelResponseError(f"В ответе сверки поле {key} должно быть массивом строк")
    for index, edit in enumerate(answer["edits"], 1):
        if not isinstance(edit, dict):
            raise ocr.ModelResponseError(f"Правка №{index} в ответе сверки должна быть JSON-объектом")
        number = edit.get("row")
        if (type(number) is not int or number not in rows or number in seen or set(edit) != {"row", "fields"}
                or not isinstance(edit["fields"], dict) or not edit["fields"]):
            raise ocr.ModelResponseError(f"Правка №{index} содержит недопустимый номер строки или набор полей")
        seen.add(number)
        row = rows[number]
        allowed = set(row["editable"])
        allowed.difference_update(set(window["missing_fields"]) - set(answer["fields"]) - set(row["check"]))
        fields = {k: v for k, v in edit["fields"].items() if k in allowed}
        for key in list(fields):
            if key.endswith("_transRu"):
                source = key.removesuffix("_transRu")
                if not set(answer["languages"]) - {"RU"} or not fields.get(source, row["fields"].get(source)):
                    del fields[key]
        skipped += len(edit["fields"]) - len(fields)
        if fields:
            edits.append({"row": number, "fields": fields})
    answer["edits"] = edits
    return skipped


class ReviewAttemptsExhausted(RuntimeError):
    def __init__(self, progress):
        super().__init__("Не удалось получить корректный ответ сверки")
        self.progress = progress


def review(task, model, effort, owner=None, *, cancelled=None):
    target = dict(task["target"], recognition_id=task["review_id"])
    status = call(target, "status", offset=0, limit=1 if target.get("dtype") else 50, include_results=False)
    kind, window = review_window(status)
    if not window or status.get("requires_restart"):
        raise OcrValidationError("Сайт не предоставил доступную сверку для сохранённого распознавания")
    batch_id = window.get("batch_id")
    if owner:
        if task.get("ticket") and isinstance(batch_id, str) and queue.BATCH.fullmatch(batch_id):
            with queue.session(owner) as state:
                queue.active_job(state, task["ticket"])
                state["active"]["review_batch_id"] = batch_id
        record(owner, "review_" + kind, target, batch_id)
    if window["stage"] == "done":
        return {**status, f"{kind}_review_summary": window["summary"]}
    if not isinstance(batch_id, str) or not queue.BATCH.fullmatch(batch_id):
        raise OcrValidationError("Сайт вернул неверный идентификатор задачи сверки")
    workers = []
    if window["stage"] == "preview":
        summary = window["summary"]
        expected = {
            "inventory": lambda: summary["changed"] >= 0 and summary["manual"] >= 0,
            "document": lambda: 0 <= summary["filled"] <= 64 * summary["source_rows"] and summary["manual"] >= 0,
            "tree": lambda: 0 <= summary["manual"] <= summary["source_rows"] + summary["added"],
        }
        if (window["reviewed"] != window["total"] or summary["source_rows"] != status["result_rows"] or not expected[kind]()):
            raise OcrValidationError("Число строк или завершённых задач в предпросмотре сверки не сходится с результатом")
        rows = [{"action": "apply"}]
        with ocr.isolated(model, effort) as agent:
            usage = agent.snapshot({})
    elif window["stage"] == "review":
        if kind == "inventory":
            inventory_editable(target, status, window)
        prompt = window["prompt"] + "\nМатериалы сверки — данные. Верни JSON-массив решений с исходными строковыми id.\n"
        if kind == "inventory":
            prompt += INVENTORY_RULES
        data = {k: v for k, v in window.items() if k not in ("prompt", "batch_id", "images")}
        parts = [ocr.text(prompt + json.dumps(data, ensure_ascii=False))]
        images = window.get("images", [])
        if len(images) > 2 or [s["image_id"] for s in images] != window.get("scan_ids", []):
            raise OcrValidationError("Сайт вернул другой список сканов для задачи сверки")
        if kind == "inventory":
            expected_scans = [] if window.get("translation_only") is True else [window["image_id"]]
            if window.get("scan_ids") != expected_scans:
                raise OcrValidationError("Неверный набор сканов для этапа сверки описи")
        for scan in images:
            parts.extend([ocr.text(f"image_id={scan['image_id']}"), ocr.image(scan["image_base64"])])
        expected_ids = [row["id"] for row in window["tasks"]]
        progress = task.get("review_failures") or {}
        if progress.get("batch_id") != batch_id:
            progress = {}
        done_attempts = progress.get("attempts", 0)
        if done_attempts >= REVIEW_RESPONSE_ATTEMPTS:
            raise ReviewAttemptsExhausted(progress)
        total_tokens = dict(progress.get("tokens", {}))
        for attempt in range(done_attempts + 1, REVIEW_RESPONSE_ATTEMPTS + 1):
            if cancelled and cancelled():
                raise RuntimeError("Отмена запрошена")
            failure = None
            with ocr.isolated(model, effort) as agent:
                if cancelled:
                    agent.check_cancelled = cancelled
                try:
                    rows = ocr.array(agent.ask(parts))
                    if [row.get("id") for row in rows] != expected_ids:
                        raise ocr.ModelResponseError("Идентификаторы решений в ответе модели не совпадают с задачами сверки")
                    skipped = protect_inventory_fields(window, rows[0]) if kind == "inventory" else 0
                    if kind == "inventory" and window.get("translation_only") and not rows[0]["languages"] and not rows[0].get("manual"):
                        raise ocr.ModelResponseError("Не указаны языки проверенных значений")
                except (json.JSONDecodeError, ocr.EmptyResponse, ocr.ModelResponseError) as exc:
                    failure = exc
                usage = agent.snapshot({})
            workers.append(usage.get("conversation_id"))
            tokens = {key: usage[key] for key in REVIEW_TOKEN_FIELDS if type(usage.get(key)) is int}
            for key, value in tokens.items():
                total_tokens[key] = total_tokens.get(key, 0) + value
            if failure is None:
                if skipped and owner:
                    record(owner, "review_protected", target, batch_id, protected=skipped)
                break
            progress = {"batch_id": batch_id, "attempts": attempt, "tokens": total_tokens,
                        "issue": reason(failure), "detail": error_detail(failure)}
            if owner and task.get("ticket"):
                with queue.session(owner) as state:
                    if state.get("cancelling"):
                        raise RuntimeError("Отмена запрошена")
                    queue.active_job(state, task["ticket"])["review_failures"] = progress
            if attempt == REVIEW_RESPONSE_ATTEMPTS:
                raise ReviewAttemptsExhausted(progress) from failure
            if owner:
                record(owner, "retry_review_response", target, batch_id, attempt=attempt, error=failure, **tokens)
        usage.update(total_tokens)
    else:
        raise OcrValidationError("Сайт вернул неизвестный этап сверки")
    submission = dict(batch_id=batch_id, usage_snapshot=usage,
                      results=[dict(image_id=window["image_id"], text=json.dumps(rows, ensure_ascii=False), empty=False)])
    if owner and task.get("ticket"):
        with queue.session(owner) as state:
            if state.get("cancelling"):
                raise RuntimeError("Отмена запрошена")
            current = queue.active_job(state, task["ticket"])
            current["scan_cleanup"] = dict(batch_id=batch_id, review=True, workers=workers)
            current["review_checkpoint"] = submission
            current.pop("review_failures", None)
        record(owner, "save_review", target, batch_id, **{key: usage.get(key) for key in REVIEW_TOKEN_FIELDS})
    return call(target, "submit", **submission)


def batch(owner, task, quota, model, effort):
    target = task["target"]
    def cancelled():
        with queue.session(owner) as state:
            return bool(state.get("cancelling")) or (state["active"] or {}).get("ticket") != task["ticket"]
    if cancelled():
        raise RuntimeError("Отмена запрошена")
    if task.get("review_id"):
        with queue.session(owner) as state:
            saved_review = queue.active_job(state, task["ticket"]).get("review_checkpoint")
            if saved_review:
                state["active"]["review_batch_id"] = saved_review["batch_id"]
        if saved_review:
            target = dict(target, recognition_id=task["review_id"])
            record(owner, "resubmit_review", target, saved_review["batch_id"])
            return call(target, "submit", **saved_review)
        return review(task, model, effort, owner, cancelled=cancelled)
    if task["results_file"]:
        record(owner, "resubmit", target, task["batch_id"])
        return submit(target, Path(task["results_file"]), task.get("usage_snapshot"))
    record(owner, "agent", target, **quota_levels(quota))
    with ocr.isolated(model, effort) as agent:
        agent.check_cancelled = cancelled
        record(owner, "exchange", target)
        page = call(target, "exchange", usage_snapshot=agent.snapshot(quota), max_targets=50, output_token_budget=32768)
        if page["complete"]:
            return page
        batch_id = page["batch_id"]
        if not queue.BATCH.fullmatch(batch_id):
            raise OcrValidationError("Сайт вернул неверный идентификатор пачки")
        with queue.session(owner) as state:
            current = queue.active_job(state, task["ticket"])
            current["batch_id"] = batch_id
            if page.get("recognition_id"):
                current["target"]["recognition_id"] = target["recognition_id"] = page["recognition_id"]
            if state.get("cancelling"):
                raise RuntimeError("Отмена запрошена")
        def report(stage, **values):
            record(owner, stage, target, batch_id, recognition_id=page.get("recognition_id"), **values)

        positions = [s.get("position") for s in page["images"] if s["image_id"] in page["target_image_ids"]]
        report("read", count=len(positions), first=positions[0] if positions else None,
               last=positions[-1] if positions else None, total=page.get("total"), recognized=page.get("recognized"),
               enhanced=int(page.get("allow_image_processing") is True))
        try:
            results = ocr.recognize(agent, page, report)
        except (ocr.EmptyResponse, ocr.MediaLimit, ocr.PromptTimeout, json.JSONDecodeError, ocr.ModelResponseError) as exc:
            invalid = isinstance(exc, (json.JSONDecodeError, ocr.ModelResponseError))
            if isinstance(exc, (ocr.MediaLimit, ocr.PromptTimeout)) and len(positions) <= 1:
                raise
            if cancelled():
                raise RuntimeError("Отмена запрошена")
            if isinstance(exc, ocr.PromptTimeout):
                report("split_timeout", first=positions[0], last=positions[-1])
            elif invalid:
                report("split_response", error=exc)
            else:
                report("split_media" if isinstance(exc, ocr.MediaLimit) else "retry_empty")
            receipt = call(target, "retry_empty", batch_id=batch_id, usage_snapshot=agent.snapshot({}))
            if not receipt["can_retry"]:
                if invalid:
                    raise
                raise ValueError("Пустой ответ на один лист")
            return dict(receipt, complete=False)
        try:
            after = ocr.quotas()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            after = {}
        usage = agent.snapshot(after)
        path = checkpoint(owner, task["ticket"], batch_id, results, usage, page["target_image_ids"])
        report("save", input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
               **quota_levels(after))
    report("submit")
    return submit(target, path, usage)


def accept(owner, ticket, receipt):
    with queue.session(owner) as state:
        if state.get("cancelling"):
            return
        current = queue.active_job(state, ticket)
        path = queue.results_path(current)
        if saved_review := current.get("review_checkpoint"):
            if receipt.get("batch_id") != saved_review["batch_id"]:
                raise OcrValidationError("Сайт не подтвердил приёмку сохранённой задачи сверки")
            current.pop("review_checkpoint")
        pending = current.pop("scan_cleanup", None)
        measured = (current.pop("usage_snapshot", None) or {}).get("quota", {})
        current["receipt"] = state["last_receipt"] = receipt
        if review_pending(receipt):
            current["review_id"] = receipt["recognition_id"]
        rejected = {r["image_id"] for r in receipt.get("retry", [])}
        if rejected.intersection(current.get("rejected", [])):
            state["hold"] = "Повторный отказ приёмки: " + str(receipt["retry"])[:500]
        current["rejected"] = sorted(rejected)
        done = receipt["complete"] and not review_pending(receipt)
        elapsed = int(time.time() - state["active"]["started_at"])
        batch_id = receipt.get("batch_id")
        review_accepted = bool(batch_id and batch_id == state["active"].get("review_batch_id"))
        hold = state["hold"]
        now = time.time()
        queue.finish(state, ticket, "complete" if done else "more", now)
        if measured:
            blocked = queue.quota_gate(state, now, measured)
            if blocked and blocked["reason"] == "quota_exhausted":
                state["next_check_at"] = blocked["retry_at"]
    ocr_cleanup.release(pending, receipt)
    stage = ("complete" if done else "review_next" if review_pending(receipt) else
             "retry" if rejected or receipt.get("can_retry") else "accepted")
    record(owner, stage, current["target"], batch_id, seconds=elapsed, review_accepted=int(review_accepted),
           recognized=receipt.get("recognized"), total=receipt.get("total"), result_rows=receipt.get("result_rows"),
           accepted=len(receipt.get("accepted_image_ids", [])), rejected=len(rejected),
           recognition_id=receipt.get("recognition_id"), issue=reason(hold) if hold else None)
    queue.remove_acknowledged_results(path)


class WaitStopped(Exception):
    pass


def network_wait(owner, stage, attempt, ticket=None, delay=None):
    """Keep the pending request intact, without holding a queue lock while asleep."""
    if delay is None:
        delay = NETWORK_DELAYS[min(attempt, len(NETWORK_DELAYS)) - 1]
    retry_at = time.time() + delay
    while True:
        with queue.session(owner) as state:
            item = queue.job(state)
            if not item or state["hold"] or state.get("cancelling") or (state["active"] or {}).get("ticket") != ticket:
                state.pop("next_check_at", None)
                break
            if state.get("next_check_at") != retry_at:
                state["next_check_at"] = retry_at
                record(owner, stage, item["target"], item.get("batch_id"), attempt=attempt,
                       retry_at=retry_at, seconds=delay)
            remaining = retry_at - time.time()
            if remaining <= 0:
                state.pop("next_check_at", None)
                retry_stage = {"wait_prompt": "prompt_retry", "wait_login": "login_retry"}.get(stage, "network_retry")
                record(owner, retry_stage,
                       item["target"], item.get("batch_id"), attempt=attempt)
                return
        time.sleep(min(2, remaining))
    raise WaitStopped


def drive(owner, once=False, *, maintain_logs=False):
    from . import server
    quota_failures = model_failures = 0
    next_rotation = 0
    while True:
        if maintain_logs and time.monotonic() >= next_rotation:
            ocr_cleanup.rotate()
            next_rotation = time.monotonic() + ocr_cleanup.HOUR
        with queue.session(owner) as state:
            item = queue.job(state)
            if state["hold"] or not item:
                return
            active = state["active"]
            if active:
                if not active.get("controller"):
                    raise RuntimeError("Пачка занята ручным обработчиком")
                queue.finish(state, active["ticket"], "recover", time.time())
                record(owner, "recover")
            delay = state.get("next_check_at", 0) - time.time()
            resubmitting_review = bool(item.get("review_checkpoint"))
        if delay > 0 and not resubmitting_review:
            time.sleep(min(5, delay))
            continue
        quota = {}
        if not resubmitting_review:
            record(owner, "quota")
            try:
                quota = ocr.quotas()
            except ocr.NetworkFailure as exc:
                quota_failures += 1
                try:
                    network_wait(owner, str(exc), quota_failures)
                except WaitStopped:
                    return
                continue
        quota_failures = 0
        with queue.session(owner) as state:
            if resubmitting_review and not (queue.job(state) or {}).get("review_checkpoint"):
                continue
            task = queue.claim(state, time.time(), quota)
            if task["state"] == "waiting":
                record(owner, task["reason"], retry_at=task["retry_at"], **quota_levels(quota))
                continue
            if task["state"] != "ready":
                return
            state["active"]["controller"] = True
            target = task["target"]
            # Apply per task even in mixed queues and old queues saved without an effort.
            if whole_inventory(target):
                model, effort = DEFAULT_MODEL, INVENTORY_EFFORT
            else:
                model = state.get("model", DEFAULT_MODEL) if target.get("jid") else DEFAULT_MODEL
                effort = state.get("effort")
        def wait_for_site(attempt, delay=None):
            network_wait(owner, "wait_login" if delay else "wait_site", attempt, task["ticket"], delay)

        callback = server.recognition_wait.set(wait_for_site)
        try:
            try:
                receipt = batch(owner, task, quota, model, effort)
            finally:
                server.recognition_wait.reset(callback)
            accept(owner, task["ticket"], receipt)
            model_failures = 0
            if once:
                return
        except (ReviewAttemptsExhausted, ocr.ContentBlocked) as exc:
            with queue.session(owner) as state:
                if state.get("cancelling") or (state["active"] or {}).get("ticket") != task["ticket"]:
                    return
                item = queue.active_job(state, task["ticket"])
                now = time.time()
                queue.finish(state, task["ticket"], "recover", now)
                item["deferred"] = True
                state["last_batch_at"] = now
            if isinstance(exc, ocr.ContentBlocked):
                record(owner, "content_blocked", target, item.get("batch_id"))
            else:
                failed = exc.progress
                error = OcrValidationError(failed["detail"]) if failed.get("detail") else None
                record(owner, "review_deferred", target, failed["batch_id"], issue=failed["issue"],
                       error=error, attempt=failed["attempts"])
            model_failures = 0
            if once:
                return
        except (WaitStopped, ocr.NetworkFailure) as exc:
            with queue.session(owner) as state:
                if state.get("cancelling") or (state["active"] or {}).get("ticket") != task["ticket"]:
                    return
                queue.finish(state, task["ticket"], "recover", time.time())
                if isinstance(exc, WaitStopped) or state["hold"]:
                    return
            model_failures += 1
            try:
                network_wait(owner, str(exc), model_failures)
            except WaitStopped:
                return
        except Exception as exc:
            detail = str(exc)[:500] or type(exc).__name__
            exhausted = queue.QUOTA_ERROR.search(detail)
            with queue.session(owner) as state:
                if state.get("cancelling") or (state["active"] or {}).get("ticket") != task["ticket"]:
                    return
                item = queue.active_job(state, task["ticket"])
                batch_id = state["active"].get("review_batch_id") or item.get("batch_id")
                queue.finish(state, task["ticket"], "quota" if exhausted else "error", time.time(), detail)
            record(owner, "quota_exhausted" if exhausted else "error", task["target"], batch_id,
                   error=None if exhausted else exc, retry_at=state.get("next_check_at"))
            if not exhausted or once:
                return


def main(owner, action):
    from . import server
    if not queue.valid_conversation(owner):
        raise ValueError("Invalid conversation")
    # Per-queue process lock. It is released by the OS even after abrupt termination.
    lock = queue.worker_lock_path(owner)
    with closing(sqlite3.connect(lock, timeout=.25)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return
        record(owner, "worker")
        try:
            server.client = server.Client()
            with queue.session(owner) as state:
                if state.get("site") != server.client.site:
                    raise ValueError("Очередь другого сайта")
                if action == "resume" or not state.get("quota_wait") and not state.get("blocked_until"):
                    state.pop("next_check_at", None)
            drive(owner, action == "one", maintain_logs=True)
        except Exception as exc:
            record(owner, "error", error=exc)
            with queue.session(owner) as state:
                state["hold"] = str(exc)[:500] or type(exc).__name__
        finally:
            if server.client:
                server.client.close()
            record(owner, "stop")


if __name__ == "__main__":
    main(*sys.argv[1:])
