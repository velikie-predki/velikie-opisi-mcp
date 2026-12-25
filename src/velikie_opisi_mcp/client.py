from __future__ import annotations

import json
import logging
import os
import re
from contextlib import ExitStack
from functools import cached_property
from http.cookiejar import CookieJar
from pathlib import Path
from threading import RLock
from typing import Any

import httpx

from .credentials import DEFAULT_URL, saved_key, site_url
from .preset_cache import PresetCache


class ApiError(RuntimeError):
    pass


class ConnectionFailed(ApiError):
    pass


class SessionExpired(ApiError):
    pass


class LoginThrottled(ApiError):
    message = "Слишком много попыток входа. Повторите через 15 минут."

    def __init__(self, retry_after=None):
        super().__init__(self.message)
        self.delay = int(retry_after) if re.fullmatch(r"[1-9][0-9]{0,3}", retry_after or "") else 900


LOGIN_REFUSALS = {
    "Недействительный ключ MCP.",
    "Сначала завершите текущую сессию MCP.",
}
CSRF_REASONS = {
    "missing_cookie": "ВО не получил cookie сессии.",
    "session_changed": "ВО открыл другую сессию.",
    "csrf_reissued": "ВО заново создал CSRF-токен сессии.",
    "missing_csrf_header": "ВО не получил заголовок CSRF.",
    "csrf_mismatch": "Переданный токен CSRF отличается от токена серверной сессии.",
}


class _NoAutomaticCookies(CookieJar):
    """HTTPX sees Set-Cookie headers before reading the response body."""

    def extract_cookies(self, response, request) -> None:
        pass


class Client:
    """One stdio process owns one isolated website session, kept only in memory."""

    def __init__(self, base_url: str | None = None, transport: httpx.BaseTransport | None = None):
        self.site = site_url(base_url or os.environ.get("VO_URL", DEFAULT_URL))
        self.http = httpx.Client(base_url=self.site + "/", timeout=httpx.Timeout(120, connect=15), cookies=_NoAutomaticCookies(),
            follow_redirects=False, trust_env=False, transport=transport,
            headers={"User-Agent": "VelikieOpisiMCP/0.1.0", "Accept": "application/json"})
        self.cookies = httpx.Cookies()
        self.csrf: str | None = None
        self.authenticated = False
        self.build: dict[str, Any] = {}
        self.auto_login = True
        self.preset_cache = PresetCache()
        self._ready_lock = RLock()

    @cached_property
    def _saved_key(self) -> str | None:
        return saved_key(self.site)

    def _api_key(self) -> str | None:
        if "VO_API_KEY" in os.environ:
            return os.environ["VO_API_KEY"]
        return self._saved_key

    def close(self) -> None:
        self.preset_cache.clear()
        self.http.close()

    @staticmethod
    def params(values: dict[str, Any]) -> list[tuple[str, str]]:
        result = []
        for key, value in values.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                result.extend((key + "[]", str(v)) for v in value)
            elif isinstance(value, dict):
                result.append((key, json.dumps(value, ensure_ascii=True)))
            else:
                result.append((key, str(int(value)) if isinstance(value, bool) else str(value)))
        return result

    def request(self, action: str, *, params: dict | None = None, data: Any = None,
                body: Any = None, files: Any = None, post: bool = False, key: str | None = None) -> dict:
        query = self.params({"api_action": action, **(params or {})})
        try:
            # Build the outgoing Cookie and CSRF headers from one session state.
            # Ordinary requests release the lock before I/O, so batch reads stay parallel.
            with self._ready_lock:
                headers = {"X-VO-CSRF": self.csrf or ""} if post else {}
                if key is not None:
                    headers["X-VO-API-Key"] = key
                request = self.http.build_request("POST" if post else "GET", "vp_api.php", params=query,
                    data=data, json=body, files=files, headers=headers)
                self.cookies.set_cookie_header(request)
            response = self.http.send(request)
        except httpx.HTTPError as exc:
            raise ConnectionFailed("VO connection failed; the operation was not retried. Check its state before repeating.") from exc
        if action == "inventory_recognition" and response.status_code in (408, 500, 502, 503, 504):
            raise ConnectionFailed(f"VO temporarily unavailable (HTTP {response.status_code}).")
        if 300 <= response.status_code < 400:
            raise ApiError("VO returned a redirect; configure the final HTTPS site URL")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ApiError(f"VO returned a non-JSON response (HTTP {response.status_code})") from exc
        if not isinstance(payload, dict):
            raise ApiError("Invalid VO response")
        result = payload.get("result", payload)
        if not isinstance(result, dict):
            raise ApiError("Invalid VO result")
        if response.is_error or payload.get("success") is False or (isinstance(result, dict) and result.get("success") is False):
            # Never echo the HTTP request, credentials, cookies or unbounded server HTML.
            message = payload.get("error") or result.get("errors") or payload.get("errors") or f"HTTP {response.status_code}"
            # A bootstrap failure can reach the JSON fallback after HTTP headers were sent.
            if action == "inventory_recognition" and response.status_code == 200 and message == "Ошибка сервера.":
                raise ConnectionFailed("VO recognition server unavailable.")
            if response.status_code in (403, 429) and message == LoginThrottled.message:
                raise LoginThrottled(response.headers.get("Retry-After"))
            if response.status_code == 403 and isinstance(message, str) and message.startswith("Сессия истекла."):
                sent_cookie = any(part.strip().startswith("VOMCPSESSID=")
                                  for part in response.request.headers.get("Cookie", "").split(";"))
                replacement_cookie = any(cookie.name == "VOMCPSESSID" for cookie in response.cookies.jar)
                request_id = response.headers.get("X-VO-CSRF-Request-ID", "")
                if not re.fullmatch(r"[0-9a-f]{16}", request_id):
                    request_id = ""
                reason = response.headers.get("X-VO-CSRF-Reason", "")
                diagnostic = CSRF_REASONS.get(reason)
                logging.getLogger(__name__).warning(
                    "VO rejected CSRF for %s (sent_session_cookie=%s, received_session_cookie=%s, "
                    "sent_csrf_header=%s, request_id=%s, reason=%s)",
                    action, sent_cookie, replacement_cookie, bool(response.request.headers.get("X-VO-CSRF")),
                    request_id or "-", reason if diagnostic else "-",
                )
                detail = f" Код запроса: {request_id}." if request_id else ""
                if diagnostic:
                    detail += f" {diagnostic}"
                raise SessionExpired("Сессия истекла. Переподключитесь." + detail)
            if key is not None and action == "login":
                if response.status_code == 403 and isinstance(message, str) and message in LOGIN_REFUSALS:
                    raise ApiError(message)
                raise ApiError(f"Не удалось войти в ВО по ключу MCP (HTTP {response.status_code}).")
            message = str(message)
            raise ApiError((message.replace(key, "[redacted]") if key else message)[:2000])
        if int(result.get("filesFailed", 0) or 0) > 0:
            raise ApiError("Some files failed; inspect the upload process before repeating: " + str(result.get("errors", []))[:1500])
        if action in {"session", "login", "logout"}:
            if action != "logout":
                self._accept_session(response, result)
            return {k: result[k] for k in ("authenticated", "trusted", "user_id", "can_enter_closed", "sysBuild", "sysBuildSub", "job_restriction") if k in result}
        if action == "inventory_recognition" and key is not None:
            session = result.pop("mcp_session", None)
            if not isinstance(session, dict) or session.get("authenticated") is not True:
                raise ApiError("VO did not establish an MCP recognition session")
            self._accept_session(response, session)
        return result

    def _accept_session(self, response: httpx.Response, result: dict) -> None:
        csrf = result.get("csrf")
        if not isinstance(csrf, str) or not csrf:
            raise ApiError("ВО не вернул токен сессии.")
        authenticated = bool(result.get("authenticated"))
        with self._ready_lock:
            if self.authenticated and not authenticated:
                logging.getLogger(__name__).warning("VO session changed from authenticated to anonymous")
            if csrf != self.csrf or authenticated != self.authenticated:
                self.preset_cache.clear()
            self.cookies.extract_cookies(response)
            self.csrf = csrf
            self.authenticated = authenticated
            self.build = {k: result[k] for k in ("sysBuild", "sysBuildSub") if k in result}

    def session(self) -> dict:
        with self._ready_lock:
            return self.request("session")

    def ready(self) -> None:
        with self._ready_lock:
            if not self.csrf:
                self.session()
            if self.auto_login and self._api_key():
                self.auto_login = False
                self.login()

    def login(self) -> dict:
        with self._ready_lock:
            key = self._api_key()
            if not key:
                raise ApiError("Сохраните ключ через установщик ВО или задайте VO_API_KEY в окружении MCP.")
            self.preset_cache.clear()
            state = self.session()
            self.auto_login = False
            if self.authenticated:
                return state
            return self.request("login", post=True, key=key)

    def ensure_authenticated(self) -> dict:
        """Check the server session before starting a new operation with side effects."""
        with self._ready_lock:
            reconnect = self.authenticated or self.auto_login
            state = self.session()
            if not self.authenticated and reconnect and self._api_key():
                state = self.login()
            if not self.authenticated:
                raise ApiError("Войдите в ВО по ключу MCP.")
            return state

    def logout(self) -> dict:
        with self._ready_lock:
            self.preset_cache.clear()
            self.auto_login = False
            self.session()
            result = self.request("logout", post=True)
            self.cookies.clear()
            self.csrf = None
            self.authenticated = False
            return result

    def read(self, action: str, **params: Any) -> dict:
        self.ready()
        return self.request(action, params=params)

    def inventory_recognition(self, body: dict) -> dict:
        with self._ready_lock:
            key = self._api_key() if self.auto_login or self.authenticated else None
            if self.authenticated and self.csrf:
                try:
                    return self.request("inventory_recognition", body=body, post=True)
                except SessionExpired:
                    if not key:
                        raise
            elif not key:
                raise ApiError("Для распознавания сохраните ключ MCP через установщик ВО или задайте VO_API_KEY.")

            result = self.request("inventory_recognition", body=body, post=True, key=key)
            self.preset_cache.clear()
            self.auto_login = False
            return result

    def ajax(self, oper: str, params: dict | None = None, *, rows: list[dict] | None = None,
             data: dict | None = None, files: Any = None, json_body: dict | None = None,
             required_preset: str = "") -> dict:
        self.ready()
        if oper != "find" and not self.authenticated:
            raise ApiError("Login is required")
        if set(params or {}) & {"oper", "api_action", "mod", "vpsudo", "k"}:
            raise ApiError("Reserved request parameter")
        if rows is not None and json_body is not None:
            raise ApiError("Provide either CRUD rows or JSON body")
        def send() -> dict:
            return self.request("ajax", params={"oper": oper, **self.build, **(params or {})},
                body=rows if rows is not None else json_body, data=data, files=files, post=True)

        values = params or {}
        no_body = rows is None and data is None and files is None and json_body is None
        crud_read = oper.startswith("crud") and values.get("crud") == "r" and not values.get("action")
        document_export = (oper == "presetManage" and values.get("action") == "export"
                           and values.get("fromDocument") in (1, "1"))
        process_read = (oper, values.get("action")) in (("docManage", "processGetStatus"), ("docImport", "readPreviews"))
        if oper == "find" or (no_body and (crud_read or document_export or process_read)):
            # A CSRF refusal is issued before AJAX dispatch. Refresh and replay only reads.
            csrf, authenticated = self.csrf, self.authenticated
            try:
                return send()
            except SessionExpired:
                with self._ready_lock:
                    if csrf == self.csrf:
                        self.session()
                        if authenticated and not self.authenticated:
                            self.login()
                    elif authenticated and not self.authenticated:
                        raise
                return send()
        if oper == "presetManage":
            action = values.get("action")
            if action in {"save", "delete", "copy", "import"}:
                with self._ready_lock:
                    return self.preset_cache.mutate(send)
            named_read = (action == "list"
                or (action == "export" and not values.get("fromDocument") and values.get("srcTitle"))
                or (action == "load" and values.get("cat") == 2 and values.get("type", 0) == 0))
            if named_read and no_body:
                # Even a cached preset must not outlive a rotated login key.
                with self._ready_lock:
                    if not self.session().get("can_enter_closed", False):
                        raise ApiError("Login or closed-area access expired")
                    key = json.dumps(values, sort_keys=True, ensure_ascii=True)
                    return self.preset_cache.read(key, send, required_preset)
        return send()

    def upload(self, oper: str, params: dict, path: str, field: str) -> dict:
        return self.upload_files(oper, params, [Path(path)], field)

    def upload_files(self, oper: str, params: dict, paths: list[Path], field: str) -> dict:
        with ExitStack() as streams:
            files = []
            for path in paths:
                source = path.expanduser().resolve(strict=True)
                if not source.is_file():
                    raise ApiError("A regular local file is required")
                stream = streams.enter_context(source.open("rb"))
                files.append((field + "[]", (source.name, stream, "application/octet-stream")))
            return self.ajax(oper, params, files=files)
