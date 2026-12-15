"""Read-only local OCR monitor. No MCP requests, credentials or model access."""
import argparse
from concurrent.futures import Future
from contextlib import closing, suppress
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
from threading import Thread
import time
import webbrowser

from . import antigravity_queue as queue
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
    if data.get("issue"):
        parts.append(REASONS.get(data["issue"], REASONS["other"]))
    return " · ".join(parts)


def monitor_name(name, labels):
    label = labels.get(name)
    return f"{name} · {label}" if label else name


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
    return result


def describe_queue(owner, state, last):
    jobs = state.get("jobs", [])
    current = queue.job(state)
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
    if hold == "cancelled":
        status = "Отменено на сайте"
    elif hold:
        status = "Пауза · " + REASONS[reason(hold)]
    elif not current:
        status = "Завершено"
    elif quota_wait:
        status = "Квота исчерпана · ожидаем обновления"
    elif stage == "error":
        status = STAGES[stage]
    elif retry and retry > time.time():
        status = STAGES.get(stage, "Ожидание") if stage != "stop" else "Ожидание"
    elif stage and stage != "stop":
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
                active=bool(active), started=active.get("started_at"), retry=retry, batch=item.get("batch_id"),
                quota_waiting=bool(quota_wait), quota_reset_at=(quota_wait or {}).get("reset_at"),
                updated=max(ts, active.get("started_at", 0), int(state.get("last_batch_at") or 0)),
                count=len(jobs), done=sum(bool(j["done"]) for j in jobs),
                recognized=progress.get("recognized"), total=progress.get("total"), rows=receipt.get("result_rows"),
                incoming=usage.get("input_tokens"), outgoing=usage.get("output_tokens"),
                short=remaining(short), short_reset_at=short.get("reset"),
                weekly=remaining(weekly), weekly_reset_at=weekly.get("reset"))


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
    items.sort(key=lambda item: (item["active"], item["updated"]), reverse=True)
    labels = {who: state["monitor_labels"] for who, state in states.items() if state.get("monitor_labels")}
    return {"queues": items, "events": events(owner, after, labels=labels)}


def tail(follow):
    cursor = 0
    while True:
        for event in reversed(snapshot(after=cursor)["events"]):
            cursor = event["id"]
            date = datetime.fromtimestamp(event["ts"]).strftime("%d.%m.%Y %H:%M:%S")
            print(date, event["owner"][:8], event["name"] or "", event["stage"], event["detail"], flush=True)
        if not follow:
            return
        time.sleep(2)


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
                body = json.dumps(snapshot(self.server.conversation or owner, scoped=scoped), ensure_ascii=False).encode()
            except (sqlite3.Error, OSError, ValueError):
                return self.send_error(503)
            content_type = "application/json"
        else:
            return self.send_error(404)
        self.server.seen = time.monotonic()
        self.send_response(200)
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

    @property
    def url(self):
        return "http://" + self.http.address + self.http.base if self.http else None

    def start(self):
        if self.http is None:
            self.http = server()
            self.worker = Thread(target=self.http.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
            self.worker.start()
        return self.url

    def stop(self):
        if self.http is not None:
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
            while (args.no_browser and not args.conversation) or time.monotonic() - http.seen < idle_timeout:
                http.handle_request()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
