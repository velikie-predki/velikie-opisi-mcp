"""Bounded local OCR history. Only record operational metadata, never user or model text."""
from contextlib import closing
import json
import sqlite3
import time

from . import antigravity_queue as queue

STAGES = {
    "cancel": "Запуск отменён на сайте", "cancel_pending": "Ожидание подтверждения отмены",
    "start": "Запуск очереди", "one": "Одна пачка", "pause": "Запрошена пауза", "resume": "Продолжение",
    "worker": "Процесс запущен", "recover": "Восстановление после остановки", "quota": "Проверка квоты",
    "quota_unavailable": "Нет данных о квоте", "quota_exhausted": "Квота исчерпана",
    "quota_low": "Ожидание сброса квоты", "usage_settling": "Ожидание обновления расхода",
    "agent": "Новая сессия Antigravity", "exchange": "Получение сканов", "read": "Распознавание",
    "render": "Обработка фрагментов", "details": "Чтение фрагментов", "fallback": "Чтение без фрагментов",
    "split_details": "CLI отклонил фрагменты, запрошено уменьшение пачки",
    "split_media": "Изображения превышают 24 МиБ · уменьшаем пачку",
    "split_timeout": "За 25 минут нет полного ответа · уменьшаем пачку",
    "wait_prompt": "За 25 минут нет полного ответа · ожидаем повтор",
    "prompt_retry": "Повтор после тайм-аута Antigravity",
    "limit_details": "Лимит 24 МиБ · оставлены увеличения, которые помещаются",
    "wait_dns": "Сбой DNS в Antigravity · ожидаем повтор",
    "wait_cli": "Нет связи с сервисом Antigravity · ожидаем повтор",
    "wait_site": "Нет связи с сайтом · ожидаем повтор",
    "wait_login": "Слишком много попыток входа в ВО · ожидаем разблокировки",
    "login_retry": "Повтор входа в ВО",
    "network_retry": "Повтор после сбоя связи",
    "retry_empty": "Пустой ответ или превышен лимит", "save": "Результат сохранён",
    "split_response": "Ответ отклонён · уменьшаем пачку",
    "retry_review_response": "Ответ сверки отклонён · повтор в чистом сеансе",
    "review_deferred": "Сверка отложена после повторов",
    "content_blocked": "Фильтр модели заблокировал ответ · запуск отложен",
    "submit": "Сдача на сайт", "resubmit": "Повторная сдача файла", "review": "Проверка результата",
    "save_review": "Ответ сверки сохранён", "resubmit_review": "Сдача сохранённого ответа сверки",
    "review_inventory": "Сверка описи", "review_document": "Проверка документа", "review_tree": "Проверка дерева",
    "review_protected": "Пропущены изменения защищённых полей",
    "accepted": "Пачка принята", "retry": "Есть отклонённые листы", "review_next": "Проверка продолжается",
    "complete": "Объект завершён", "error": "Ошибка", "stop": "Процесс завершён",
}
REASONS = {
    "cancel_pending": "Отмена пока не подтверждена сайтом", "cancelled": "Запуск отменён на сайте",
    "paused_by_user": "Пауза по команде пользователя", "cancelled_by_user": "Остановлено пользователем",
    "timeout": "Истекло время ожидания", "response": "Не удалось разобрать ответ",
    "connection": "Нет связи с сайтом", "rejected": "Повторный отказ приёмки",
    "auth": "Проверьте вход в Antigravity CLI", "cli": "Ошибка Antigravity CLI",
    "invalid_prompt": "Antigravity CLI отклонил параметры запроса (−32602)",
    "media_limit": "Изображения одного задания превышают лимит CLI в 24 МиБ",
    "empty": "Пустой или обрезанный ответ модели", "invalid": "Проверка данных не пройдена",
    "site": "Сайт отклонил запрос", "system": "Ошибка локального процесса",
    "login_limit": "Слишком много попыток входа в ВО",
    "other": "Подробности в состоянии очереди MCP",
}
COUNTERS = {"count", "accepted", "rejected", "recognized", "total", "result_rows", "input_tokens",
            "output_tokens", "retry_at", "seconds", "recognition_id", "first", "last", "fragments",
            "short", "weekly", "enhanced", "attempt", "protected", "review_accepted"}


class OcrValidationError(ValueError):
    """A local validation message built from fixed text and operational identifiers."""


def log_file():
    return queue.queue_file().with_name("velikie-opisi-ocr-log.sqlite3")


def reason(error):
    value = str(error)
    if value.startswith("Слишком много попыток входа."):
        return "login_limit"
    if value in REASONS:
        return value
    if value == "Antigravity CLI: session/prompt (-32602)":
        return "invalid_prompt"
    if value.startswith("Повторный отказ приёмки"):
        return "rejected"
    if type(error).__name__ == "EmptyResponse":
        return "empty"
    if "Недоступна подписка" in value:
        return "auth"
    if "Пустой ответ на один лист" in value:
        return "empty"
    if isinstance(error, TimeoutError) or "timeout" in value.lower():
        return "timeout"
    if isinstance(error, json.JSONDecodeError):
        return "response"
    if isinstance(error, OcrValidationError):
        return "invalid"
    if "Antigravity" in value:
        return "cli"
    if isinstance(error, ValueError):
        return "invalid"
    if isinstance(error, OSError):
        return "system"
    return {"ConnectionFailed": "connection", "ToolError": "site", "ApiError": "site"}.get(type(error).__name__, "other")


def error_detail(error):
    if isinstance(error, OcrValidationError):
        return str(error)[:360]
    if type(error).__name__ == "EmptyResponse" and str(error) in ("Пустой ответ", "Ответ оборвался по лимиту"):
        return str(error)
    if isinstance(error, json.JSONDecodeError):
        return f"Некорректный JSON (строка {error.lineno}, столбец {error.colno})"
    if isinstance(error, OSError) and error.errno is not None:
        return f"Системная ошибка (код {error.errno})"
    return None


def quota_levels(quota):
    return {name: round(quota[key]["remaining_fraction"] * 100, 2)
            for key, name in (("gemini-5h", "short"), ("gemini-weekly", "weekly"))
            if isinstance(quota.get(key, {}).get("remaining_fraction"), (int, float))}


def target_name(target):
    if not target or type(target.get("inventory_id")) is not int:
        return ""
    title = "Документ" if target.get("dtype") else "Опись"
    title += f" №{target['inventory_id']}"
    if type(target.get("jid")) is int:
        title += f" · задание №{target['jid']}"
    return title


def run_for_batch(owner, target, batch_id):
    """Recover a legacy run only from this queue's exact outstanding batch."""
    if not isinstance(batch_id, str) or not queue.BATCH.fullmatch(batch_id) or not log_file().is_file():
        return None
    ids = set()
    try:
        with closing(sqlite3.connect(log_file().resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
            rows = db.execute("SELECT data FROM events WHERE owner=? AND stage='read' AND data LIKE ?",
                              (owner, "%" + batch_id + "%"))
            for (raw,) in rows:
                data = json.loads(raw)
                if data.get("batch") == batch_id and data.get("object") == target_name(target):
                    ids.add(data.get("recognition_id"))
    except (OSError, sqlite3.Error, ValueError):
        return None
    if len(ids) > 1:
        raise ValueError("В журнале несколько номеров запуска для одной пачки")
    return next(iter(ids), None)


def record(owner, stage, target=None, batch_id=None, issue=None, *, error=None, **values):
    """A locked or unwritable log must never cause another submission or fail recognition."""
    if stage not in STAGES or not queue.valid_conversation(owner):
        return
    data = {k: v for k, v in values.items() if k in COUNTERS and type(v) in (int, float)}
    if target:
        data["object"] = target_name(target)
        if type(target.get("recognition_id")) is int:
            data.setdefault("recognition_id", target["recognition_id"])
    if isinstance(batch_id, str) and queue.BATCH.fullmatch(batch_id):
        data["batch"] = batch_id
    if error is not None:
        issue = issue or reason(error)
        if detail := error_detail(error):
            data["error_detail"] = detail
    if issue in REASONS:
        data["issue"] = issue
    try:
        now = int(time.time())
        with closing(sqlite3.connect(log_file(), timeout=.3)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "ts INTEGER, owner TEXT, stage TEXT, data TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS events_owner ON events(owner,id)")
            cursor = db.execute("INSERT INTO events(ts,owner,stage,data) VALUES(?,?,?,?)",
                                (now, owner, stage, json.dumps(data, allow_nan=False)))
            if cursor.lastrowid % 100 == 1:
                db.execute("DELETE FROM events WHERE ts < ? OR id <= ?", (now - 30*86400, cursor.lastrowid - 20000))
    except (OSError, sqlite3.Error, ValueError):
        pass
