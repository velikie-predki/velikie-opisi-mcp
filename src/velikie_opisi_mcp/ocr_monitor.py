"""Local OCR monitor and controls for existing queues."""
import argparse
import asyncio
from concurrent.futures import Future
from contextlib import AsyncExitStack, asynccontextmanager, closing, suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
from threading import Event, Thread
import time
import webbrowser

from . import antigravity_queue as queue, ocr_agent
from .credentials import DEFAULT_URL, site_url
from .ocr_events import log_file, target_name, reason, REASONS, STAGES


MONITOR_ADDRESS = re.compile(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/[A-Za-z0-9_-]{32}/")
MONITOR_START_TIMEOUT = 15


class MonitorStartError(RuntimeError):
    pass


def read(path, sql, params=()):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            return []
        return db.execute(sql, params).fetchall()


def describe(stage, data):
    parts = []
    if "protected" in data:
        parts.append(f"Полей без изменений {data['protected']}")
    if "attempt" in data:
        parts.append(f"Повтор № {data['attempt']}")
    if "first" in data:
        pages = str(data["first"])
        if data["first"] != data["last"]:
            pages += "–" + str(data["last"])
        parts.append("Листы " + pages)
    elif "count" in data:
        parts.append(("Листов " if stage == "read" else "В очереди ") + str(data["count"]))
    if "enhanced" in data:
        parts.append("Увеличение разрешено" if data["enhanced"] else "Целые листы")
    if "fragments" in data:
        parts.append(f"Фрагментов {data['fragments']}")
    if "recognized" in data and "total" in data:
        parts.append(f"Принято {data['recognized']} из {data['total']}")
    for key, label in (("result_rows", "Строк"), ("rejected", "Отклонено"), ("input_tokens", "Вход"),
                       ("output_tokens", "Выход"), ("short", "5 ч"), ("weekly", "Неделя"), ("seconds", "Время")):
        if key in data and (key != "rejected" or data[key]):
            unit = "%" if key in ("short", "weekly") else " с" if key == "seconds" else ""
            if key == "seconds" and "attempt" in data:
                label = "Пауза"
            parts.append(f"{label} {data[key]}{unit}")
    if data.get("retry_at"):
        parts.append("Проверка " + datetime.fromtimestamp(data["retry_at"]).strftime("%d.%m %H:%M:%S"))
    if data.get("error_detail"):
        parts.append(data["error_detail"])
    elif data.get("issue"):
        parts.append(REASONS.get(data["issue"], REASONS["other"]))
    return " · ".join(parts)


def monitor_name(name, labels):
    label = labels.get(name)
    return f"{name} · {label}" if label else name


def mark_accepted_after_error(events):
    errors = [event for event in events if event["kind"] == "error" and event["batch"]]
    if not errors:
        return
    batches = sorted({event["batch"] for event in errors})
    placeholders = ",".join("?" for _ in batches)
    accepted = {}
    for number, ts, batch, run in read(log_file(), f"""
        SELECT id, ts, json_extract(data,'$.batch'), json_extract(data,'$.recognition_id')
        FROM events WHERE id>? AND stage IN ('accepted','review_next','complete')
          AND json_extract(data,'$.batch') IN ({placeholders})
          AND coalesce(json_extract(data,'$.rejected'),0)=0
          AND (json_extract(data,'$.accepted')>0 OR json_extract(data,'$.review_accepted')=1)
        ORDER BY id
        """, (min(event["id"] for event in errors), *batches)):
        accepted.setdefault(batch, []).append((number, ts, run))
    for event in errors:
        for number, ts, run in accepted.get(event["batch"], []):
            if number > event["id"] and (run is None or event["run"] is None or run == event["run"]):
                event["accepted_later_at"] = ts
                break


def events(owner="", after=0, limit=250, *, labels=None):
    rows = read(log_file(), "SELECT id,ts,owner,stage,data FROM events WHERE id>? " +
                ("AND owner=? " if owner else "") + "ORDER BY id DESC LIMIT ?",
                (after, owner, limit) if owner else (after, limit))
    result = []
    labels = labels or {}
    for number, ts, who, stage, raw in rows:
        data = json.loads(raw)
        if stage == "review" and data.get("object", "").startswith("Опись №"):
            stage = "review_inventory"
        result.append(dict(id=number, ts=ts, owner=who, stage=STAGES.get(stage, stage),
                           kind="error" if stage == "error" or data.get("issue") else stage,
                           detail=describe(stage, data), batch=data.get("batch"),
                           name=monitor_name(data.get("object"), labels.get(who, {})),
                           run=data.get("recognition_id")))
    mark_accepted_after_error(result)
    return result


def describe_queue(owner, state, last):
    jobs = state.get("jobs", [])
    runnable = queue.job(state)
    current = runnable or queue.deferred_job(state)
    deferred = sum(not item["done"] and bool(item.get("deferred")) for item in jobs)
    active = state.get("active") or {}
    item = current or (jobs[-1] if jobs else {})
    target = item.get("target") or {}
    receipt = item.get("receipt") or {}
    usage = receipt.get("total_usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    ts, stage, data = last or (0, "", {})
    if stage == "review" and target and not target.get("dtype"):
        stage = "review_inventory"
    progress = data if stage == "read" else receipt
    hold = state.get("hold")
    retry = state.get("next_check_at")
    quota_wait = state.get("quota_wait") if retry and retry > time.time() else None
    current_run = (target.get("recognition_id") or item.get("review_id") or receipt.get("recognition_id")) if current else None
    cancelling = bool(state.get("cancelling"))
    worker = queue.worker_running(owner) if current and (not active or active.get("controller")) else None
    interrupted = bool(current and not cancelling and stage not in ("stop", "cancel")
                       and ((active.get("controller") and worker is not True) or (not active and worker is False)))
    if hold == "cancelled":
        status = "Отменено на сайте"
    elif hold:
        status = "Пауза · " + REASONS[reason(hold)]
    elif not current:
        status = "Завершено"
    elif not runnable:
        status = "Отложено · можно возобновить сверку" if current.get("review_id") else "Распознавание отложено"
    elif interrupted:
        status = "Воркер остановлен · можно возобновить"
    elif quota_wait:
        status = "Квота исчерпана · ожидаем обновления"
    elif stage == "error":
        status = STAGES[stage]
    elif retry and retry > time.time():
        status = STAGES.get(stage, "Ожидание") if stage != "stop" else "Ожидание"
    elif stage and stage not in ("stop", "cancel"):
        status = STAGES.get(stage, "В очереди")
    else:
        status = "Пачка открыта" if active else "В очереди"
    if retry and not hold and data.get("attempt"):
        status += f" № {data['attempt']}"
    levels = state.get("samples", {})
    short = levels.get("gemini-5h", {})
    weekly = levels.get("gemini-weekly", {})

    def remaining(sample):
        value = sample.get("remaining")
        return round(value * 100, 2) if isinstance(value, (int, float)) else None

    return dict(owner=owner, name=monitor_name(target_name(target), state.get("monitor_labels", {})),
                run=target.get("recognition_id") or
                data.get("recognition_id") or receipt.get("recognition_id"), status=status, hold=bool(hold),
                login_required=reason(hold) == "auth", current_run=current_run,
                can_pause=bool(runnable and not hold and not cancelling and not interrupted),
                can_resume=bool(current and not cancelling and (interrupted or stage == "stop"
                                or (not active and (hold or ((not runnable or stage == "cancel") and worker is not True))))),
                can_cancel=type(current_run) is int and current_run > 0,
                active=bool(active) and not interrupted, started=active.get("started_at"), retry=retry, batch=item.get("batch_id"),
                quota_waiting=bool(quota_wait), quota_reset_at=(quota_wait or {}).get("reset_at"),
                updated=max(ts, active.get("started_at", 0), int(state.get("last_batch_at") or 0)),
                count=len(jobs), done=sum(bool(j["done"]) for j in jobs), deferred=deferred,
                recognized=progress.get("recognized"), total=progress.get("total"), rows=receipt.get("result_rows"),
                incoming=usage.get("input_tokens"), outgoing=usage.get("output_tokens"),
                short=remaining(short), short_reset_at=short.get("reset"),
                weekly=remaining(weekly), weekly_reset_at=weekly.get("reset"))


def collect_runs(states, queues, *, recent_only=False):
    runs = {}
    today = time.localtime()[:3]
    for q in queues:
        if recent_only and q["count"] == q["done"] and time.localtime(q["updated"])[:3] != today:
            continue
        state = states[q["owner"]]
        current = queue.job(state) or queue.deferred_job(state)
        for index, item in enumerate(state["jobs"]):
            receipt = item.get("receipt") or {}
            if item.get("cancelled") or receipt.get("cancelled"):
                continue
            target = item.get("target") or {}
            run = target.get("recognition_id") or receipt.get("recognition_id") or item.get("review_id")
            key = (state.get("site"), run) if run else (q["owner"], index)
            if key in runs:
                continue
            total = receipt.get("total")
            accepted = receipt.get("recognized")
            if item is current and q["total"] is not None:
                total = q["total"]
                accepted = q["recognized"]
            if total is None:
                total = item.get("planned_sheets") or len(target.get("sheet_ids") or []) or None
            usage = receipt.get("total_usage")
            runs[key] = dict(done=item["done"], deferred=bool(item.get("deferred")),
                             document=bool(target.get("dtype")),
                             total=total, accepted=accepted or 0, rows=receipt.get("result_rows") or 0,
                             usage=usage if isinstance(usage, dict) else {})
    return runs.values()


def progress_counts(jobs):
    return dict(count=len(jobs), done=sum(job["done"] for job in jobs),
                total=sum(job["total"] or 0 for job in jobs),
                unknown=sum(job["total"] is None for job in jobs),
                accepted=sum(job["accepted"] for job in jobs))


def overview(states, queues):
    jobs = collect_runs(states, queues, recent_only=True)

    def tokens(field):
        values = [run["usage"].get(field) for run in jobs]
        measured = [value for value in values if isinstance(value, int)]
        return sum(measured) if measured else None

    return dict(**progress_counts(jobs),
                deferred=sum(job["deferred"] for job in jobs),
                rows=sum(job["rows"] for job in jobs),
                incoming=tokens("input_tokens"), outgoing=tokens("output_tokens"))


def snapshot(owner="", *, scoped=False, after=0):
    scope = " WHERE owner=?" if scoped else ""
    params = (owner,) if scoped else ()
    last = {who: (ts, stage, json.loads(data)) for who, ts, stage, data in read(log_file(),
            "SELECT owner,ts,stage,data FROM events WHERE id IN (SELECT max(id) FROM events" + scope +
            " GROUP BY owner)", params)}
    rows = read(queue.queue_file(), "SELECT conversation,state FROM queue" +
                (" WHERE conversation=?" if scoped else ""), params)
    states = {who: json.loads(raw) for who, raw in rows}
    items = [describe_queue(who, state, last.get(who)) for who, state in states.items()]
    for item in items:
        jobs = collect_runs(states, [item])
        item["progress"] = progress_counts(jobs)
        item["progress"]["documents"] = sum(job["document"] for job in jobs)
    items.sort(key=lambda item: (item["active"], item["updated"]), reverse=True)
    labels = {who: state["monitor_labels"] for who, state in states.items() if state.get("monitor_labels")}
    return {"queues": items, "overview": overview(states, items), "events": events(owner, after, labels=labels)}


def tail(follow):
    cursor = 0
    while True:
        for event in reversed(snapshot(after=cursor)["events"]):
            cursor = event["id"]
            date = datetime.fromtimestamp(event["ts"]).strftime("%d.%m.%Y %H:%M:%S")
            accepted = event.get("accepted_later_at")
            later = "Пачка позднее принята в " + datetime.fromtimestamp(accepted).strftime("%d.%m.%Y %H:%M:%S") if accepted else ""
            print(date, event["owner"][:8], event["name"] or "", event["stage"], event["detail"], later, flush=True)
        if not follow:
            return
        time.sleep(2)


def queue_profile(site):
    """Use the Antigravity MCP launcher, including its normal credential setup."""
    path = Path.home() / ".gemini/config/mcp_config.json"
    if not path.is_file():
        return None
    entries = json.loads(path.read_text(encoding="utf-8-sig")).get("mcpServers", {})
    for name in ("velikie-opisi-public", "velikie-opisi-public-prod"):
        entry = entries.get(name, {})
        if entry.get("command") and site_url((entry.get("env") or {}).get("VO_URL", DEFAULT_URL)) == site:
            return entry
    return None


@asynccontextmanager
async def profile_session(entry):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    configured = entry.get("env") or {}
    site = site_url(configured.get("VO_URL", DEFAULT_URL))
    env = os.environ.copy()
    if site != site_url(env.get("VO_URL", DEFAULT_URL)):
        env.pop("VO_API_KEY", None)
    env.update(configured)
    env["VO_URL"] = site
    parameters = StdioServerParameters(command=entry["command"], args=entry.get("args", []), env=env)
    with open(os.devnull, "w") as errors:
        async with stdio_client(parameters, errlog=errors) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                with anyio.fail_after(150):
                    await session.initialize()
                yield session


async def queue_request(session, arguments):
    async with asyncio.timeout(150):
        result = await session.call_tool("inventory_recognition_queue", arguments)
    if result.is_error:
        raise RuntimeError("Сайт отклонил запрос")
    data = result.structured_content
    if data is None and len(result.content) == 1 and result.content[0].type == "text":
        data = json.loads(result.content[0].text)
    if not isinstance(data, dict):
        raise RuntimeError("Сайт отклонил запрос")
    return data


async def control_through_profile(entry, arguments):
    async with profile_session(entry) as session:
        return await queue_request(session, arguments)


def queue_action(owner, action, run):
    from .ocr_runner import control

    rows = read(queue.queue_file(), "SELECT state FROM queue WHERE conversation=?", (owner,))
    if not rows:
        return 404, {"message": "Очередь не найдена."}
    state = json.loads(rows[0][0])
    if not queue.job(state) and (action == "pause" or not queue.deferred_job(state)):
        return 409, {"message": "В очереди нет незавершённых запусков."}
    site = site_url(state.get("site") or os.environ.get("VO_URL", DEFAULT_URL))
    profile = queue_profile(site) if action != "pause" else None
    if profile:
        args = {"action": action, "conversation": owner, "with_monitor": False}
        if run is not None:
            args["recognition_id"] = run
        result = asyncio.run(control_through_profile(profile, args))
    else:
        if action != "pause" and "VO_API_KEY" in os.environ and site != site_url(os.environ.get("VO_URL", DEFAULT_URL)):
            return 409, {"message": "Откройте монитор из профиля MCP, с которого была запущена очередь."}
        result = control(action, conversation=owner, recognition_id=run, site=site, link_monitor=False)
    if result.get("login_required"):
        raise ocr_agent.LoginRequired("auth")
    if action == "cancel":
        message = "Запуск отменён на сайте." if result.get("cancelled") else "Этот запуск уже завершён."
    elif action == "pause":
        message = "Очередь остановится после текущей пачки." if result.get("active") else "Очередь на паузе."
    elif result.get("started"):
        message = "Очередь возобновлена."
    else:
        return 409, {"message": "Очередь ещё останавливается. Попробуйте после завершения пачки."}
    return 200, {"message": message}


def start_site_sync(conversation=None):
    stop = Event()

    async def refresh():
        blocked_until = {}
        while not stop.is_set():
            try:
                async with AsyncExitStack() as stack:
                    sessions = {}
                    while not stop.is_set():
                        rows = read(queue.queue_file(), "SELECT conversation,state FROM queue"
                                    + (" WHERE conversation=?" if conversation else ""), (conversation,) if conversation else ())
                        pending = {}
                        for owner, raw in rows:
                            state = json.loads(raw)
                            if state.get("site") and (queue.job(state) or queue.deferred_job(state)):
                                site = site_url(state["site"])
                                pending.setdefault(site, []).append((owner, state.get("next_site_sync", 0)))
                        profiles = {site: queue_profile(site) for site in pending}
                        if any(profiles.get(site) != entry for site, (entry, _) in sessions.items()):
                            break  # Close stale sessions before switching profiles.
                        for site, owners in pending.items():
                            for owner, due in owners:
                                if stop.is_set():
                                    return
                                if not profiles[site] or time.time() < max(due, blocked_until.get(site, 0)):
                                    continue
                                if site not in sessions:
                                    session = await stack.enter_async_context(profile_session(profiles[site]))
                                    sessions[site] = (profiles[site], session)
                                result = await queue_request(sessions[site][1], {
                                    "action": "reconcile", "conversation": owner, "with_monitor": False})
                                if result.get("retry_after"):
                                    blocked_until[site] = time.time() + result["retry_after"]
                        await asyncio.to_thread(stop.wait, 90)
            except (sqlite3.Error, OSError, ValueError, RuntimeError, ExceptionGroup):
                await asyncio.to_thread(stop.wait, 90)

    Thread(target=lambda: asyncio.run(refresh()), daemon=True).start()
    return stop


class Monitor(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log the private monitor URL.

    def do_GET(self):
        if self.headers.get("Host") != self.server.address:
            return self.send_error(403)
        route, _, owner = self.path.partition("?")
        if route == self.server.base:
            body = self.server.html
            content_type = "text/html"
        elif route == self.server.base + "data" and (not owner or queue.valid_conversation(owner)):
            scoped = self.server.conversation is not None
            if scoped and owner and owner != self.server.conversation:
                return self.send_error(404)
            try:
                data = snapshot(self.server.conversation or owner, scoped=scoped)
                if scoped:
                    data["scope"] = self.server.conversation
                body = json.dumps(data, ensure_ascii=False).encode()
            except (sqlite3.Error, OSError, ValueError):
                return self.send_error(503)
            content_type = "application/json"
        else:
            return self.send_error(404)
        self.reply(200, body, content_type)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2048:
                return self.send_error(400)
            self.connection.settimeout(5)
            raw = self.rfile.read(size)
        except (OSError, ValueError):
            return self.send_error(400)
        if self.headers.get("Host") != self.server.address or self.headers.get("Origin") != "http://" + self.server.address:
            return self.send_error(403)
        if self.path != self.server.base + "control":
            return self.send_error(404)
        if self.headers.get_content_type() != "application/json":
            return self.send_error(415)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                return self.send_error(400)
            owner, action, run = body.get("owner"), body.get("action"), body.get("recognition_id")
            if not queue.valid_conversation(owner) or action not in ("pause", "resume", "cancel"):
                return self.send_error(400)
            if (action == "cancel" and (type(run) is not int or run <= 0)) or (action != "cancel" and run is not None):
                return self.send_error(400)
        except ValueError:
            return self.send_error(400)
        if self.server.conversation and owner != self.server.conversation:
            return self.send_error(404)
        try:
            status, result = queue_action(owner, action, run)
        except ocr_agent.LoginRequired:
            status, result = 409, {"message": "В терминале рабочего стола Antigravity выполните agy login или повторите установку MCP с --client antigravity --login-agy. Затем возобновите очередь.",
                                   "login_required": True}
        except ocr_agent.NetworkFailure:
            status, result = 503, {"message": "Не удалось проверить вход в Antigravity CLI. Повторите позже."}
        except (sqlite3.Error, OSError, RuntimeError, ValueError, ExceptionGroup) as exc:
            status, result = 409, {"message": REASONS[reason(exc)] + ". Проверьте состояние очереди и повторите."}
        self.reply(status, json.dumps(result, ensure_ascii=False).encode(), "application/json")

    def reply(self, status, body, content_type):
        self.server.seen = time.monotonic()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def server(conversation=None):
    http = ThreadingHTTPServer(("127.0.0.1", 0), Monitor)
    http.conversation = conversation
    http.address = "127.0.0.1:" + str(http.server_port)
    http.base = "/" + secrets.token_urlsafe(24) + "/"
    http.html = files(__package__).joinpath("ocr_monitor.html").read_bytes()
    http.seen = time.monotonic()
    http.timeout = 2
    return http


def launch(conversation):
    """Return a scoped URL once the detached monitor is listening."""
    command = [sys.executable, "-m", "velikie_opisi_mcp.ocr_monitor", "--conversation", conversation, "--no-browser"]
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=os.name != "nt",
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except OSError as exc:
        raise MonitorStartError("Не удалось запустить процесс монитора") from exc

    ready = Future()

    def read_address():
        try:
            with proc.stdout as output:
                address = output.readline(120).strip().decode("ascii", errors="replace")
        except OSError as exc:
            ready.set_exception(exc)
        else:
            ready.set_result(address)
        finally:
            proc.wait()

    Thread(target=read_address, daemon=True).start()
    try:
        address = ready.result(timeout=MONITOR_START_TIMEOUT)
        if MONITOR_ADDRESS.fullmatch(address) and proc.poll() is None:
            return address
        error = "Процесс монитора завершился или вернул неверный адрес"
    except TimeoutError:
        error = f"Монитор не открыл локальный порт за {MONITOR_START_TIMEOUT} секунд"
    except OSError:
        error = "Не удалось получить адрес от процесса монитора"
    with suppress(OSError):
        if proc.poll() is None:
            proc.terminate()
    raise MonitorStartError(error)


class ManualMonitor:
    """Only controls the dashboard owned by this application window."""

    def __init__(self):
        self.http = None
        self.worker = None
        self.site_sync = None

    @property
    def url(self):
        return "http://" + self.http.address + self.http.base if self.http else None

    def start(self):
        if self.http is None:
            self.http = server()
            self.worker = Thread(target=self.http.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
            self.worker.start()
            self.site_sync = start_site_sync()
        return self.url

    def stop(self):
        if self.http is not None:
            self.site_sync.set()
            self.http.shutdown()
            self.worker.join()
            self.http.server_close()
            self.http = self.worker = None


class UserServiceMonitor:
    """Controls the same Linux user service as the terminal commands."""

    name = "velikie-opisi-ocr-monitor"

    def __init__(self):
        standard = Path(f"/run/user/{os.getuid()}")
        self.runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or standard)
        manager_socket = "systemd/private"
        if not (self.runtime / manager_socket).is_socket() and (standard / manager_socket).is_socket():
            self.runtime = standard
        self.url_file = self.runtime / self.name / "url"

    @property
    def url(self):
        try:
            url = self.url_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return None
        return url if MONITOR_ADDRESS.fullmatch(url) else None

    def start(self):
        self._command("start")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if url := self.url:
                return url
            time.sleep(.05)
        raise TimeoutError("Служба не вернула адрес монитора.")

    def stop(self):
        self._command("stop")

    def environment(self):
        env = {**os.environ, "XDG_RUNTIME_DIR": str(self.runtime)}
        # A remote desktop can have its own D-Bus session. Use the systemd user manager's bus.
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        return env

    def _command(self, action):
        try:
            subprocess.run(["systemctl", "--user", action, self.name + ".service"], check=True,
                           capture_output=True, timeout=8, env=self.environment())
        except (OSError, subprocess.SubprocessError) as error:
            verb = "включить" if action == "start" else "выключить"
            raise OSError(f"Не удалось {verb} пользовательскую службу монитора.") from error


def app(user_service=False):
    if user_service and not sys.platform.startswith("linux"):
        raise SystemExit("Режим пользовательской службы доступен на Linux с systemd.")
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError:
        raise SystemExit("Для окна управления установите Tkinter. Из терминала доступен --no-browser.") from None
    try:
        window = tk.Tk()
    except tk.TclError:
        raise SystemExit("Для окна управления нужен графический сеанс. Из терминала доступен --no-browser.") from None

    monitor = UserServiceMonitor() if user_service else ManualMonitor()
    window.title("Монитор распознавания ВО")
    window.resizable(False, False)
    panel = ttk.Frame(window, padding=16)
    panel.grid()
    state = tk.StringVar(value="Монитор выключен")
    address = tk.StringVar(value="")
    ttk.Label(panel, textvariable=state).grid(row=0, columnspan=3, sticky="w")
    ttk.Entry(panel, textvariable=address, state="readonly", width=60).grid(row=1, columnspan=3, sticky="ew", pady=(6, 10))

    def refresh():
        url = monitor.url
        running = bool(url)
        state.set("Монитор включён" if running else "Монитор выключен")
        if address.get() != (url or ""):
            address.set(url or "")
        start.configure(state="disabled" if running else "normal")
        for button in (open_log, stop):
            button.configure(state="normal" if running else "disabled")

    def enable():
        try:
            monitor.start()
        except OSError as error:
            messagebox.showerror(window.title(), str(error), parent=window)
        refresh()

    def disable():
        try:
            monitor.stop()
        except OSError as error:
            messagebox.showerror(window.title(), str(error), parent=window)
        refresh()

    def browse():
        if url := monitor.url:
            webbrowser.open(url)
        refresh()

    start = ttk.Button(panel, text="Включить", command=enable)
    open_log = ttk.Button(panel, text="Открыть журнал", command=browse)
    stop = ttk.Button(panel, text="Выключить", command=disable)
    for column, button in enumerate((start, open_log, stop)):
        button.grid(row=2, column=column, padx=3)
    refresh()

    def watch_service():
        refresh()
        window.after(1000, watch_service)

    if user_service:
        window.after(1000, watch_service)
    try:
        window.mainloop()
    finally:
        if not user_service:
            monitor.stop()


def main():
    parser = argparse.ArgumentParser(description="Локальный журнал распознавания ВО")
    parser.add_argument("--tail", action="store_true", help="Наблюдать в терминале")
    parser.add_argument("--once", action="store_true", help="Вывести последние события и завершить работу")
    parser.add_argument("--no-browser", action="store_true", help="Показать локальный адрес без открытия вкладки")
    parser.add_argument("--conversation", help="Показать только очередь с указанным UUID")
    parser.add_argument("--app", action="store_true", help="Открыть окно управления монитором")
    parser.add_argument("--service", action="store_true", help="Управлять установленной пользовательской службой из окна")
    parser.add_argument("--url-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.app:
        if args.tail or args.once or args.no_browser or args.conversation or args.url_file:
            parser.error("Для --app допустим только дополнительный параметр --service")
        return app(user_service=args.service)
    if args.service:
        parser.error("Параметр --service требует --app")
    if args.conversation and (not queue.valid_conversation(args.conversation) or args.tail or args.once):
        parser.error("Укажите UUID очереди для веб-монитора")
    try:
        if args.tail or args.once:
            return tail(not args.once)
        with server(args.conversation) as http:
            url = "http://" + http.address + http.base
            if args.url_file:
                with args.url_file.open("x", encoding="ascii") as address_file:
                    address_file.write(url + "\n")
            else:
                print(url, flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            idle_timeout = 1800 if args.conversation else 300
            site_sync = start_site_sync(args.conversation)
            try:
                while (args.no_browser and not args.conversation) or time.monotonic() - http.seen < idle_timeout:
                    http.handle_request()
            finally:
                site_sync.set()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
