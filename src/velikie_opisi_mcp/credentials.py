"""Save a VO MCP key in the current user's OS credential store."""

import getpass
import os
import re
import sys
import warnings
from urllib.parse import urlsplit

DEFAULT_URL = "https://inv.velikie.org"
SERVICE = "velikie-opisi-mcp"
NATIVE_BACKENDS = {
    "keyring.backends.Windows", "keyring.backends.macOS",
    "keyring.backends.SecretService", "keyring.backends.kwallet",
}


class CredentialStoreUnavailable(RuntimeError):
    pass


def site_url(url: str) -> str:
    parsed = urlsplit(url.rstrip("/"))
    host = parsed.hostname or ""
    local = host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not host:
        raise ValueError("VO_URL must be a site URL without credentials, query or fragment")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("VO_URL requires HTTPS (HTTP is allowed only on localhost)")
    return parsed._replace(netloc=parsed.netloc.lower()).geturl()


def native_store():
    try:
        from keyring.backend import get_all_keyring

        candidates = [store for store in get_all_keyring() if type(store).__module__ in NATIVE_BACKENDS]
        if candidates:
            return max(candidates, key=lambda store: store.priority)
    except Exception:
        pass
    raise CredentialStoreUnavailable("Системное хранилище ключей недоступно. Для Linux нужна открытая связка ключей в графическом сеансе.")


def saved_key(url: str) -> str | None:
    try:
        return native_store().get_password(SERVICE, url)
    except Exception:
        # Public catalogue access and explicit environment credentials still work without a keyring.
        return None


def prompt_for_key(url: str, *, replace: bool = False) -> None:
    if not sys.stdin.isatty():
        if replace:
            raise CredentialStoreUnavailable("Откройте установщик в терминале для скрытого ввода ключа.")
        return
    if not replace and "VO_API_KEY" in os.environ:
        return
    store = native_store()
    try:
        if not replace and store.get_password(SERVICE, url):
            return
    except Exception:
        raise CredentialStoreUnavailable("Не удалось открыть системное хранилище ключей.") from None
    print(f"Ключ MCP создаётся в профиле ВО на {url}.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Вставьте ключ MCP (ввод скрыт, Enter — пропустить): ").strip()
    except (getpass.GetPassWarning, EOFError):
        raise CredentialStoreUnavailable("Не удалось включить скрытый ввод ключа.") from None
    if not key:
        return
    if not re.fullmatch(r"vo_mcp_[a-f0-9]{48}", key):
        raise ValueError("Это не ключ MCP ВО. Скопируйте ключ из профиля и запустите установщик ещё раз.")
    try:
        store.set_password(SERVICE, url, key)
    except Exception:
        raise CredentialStoreUnavailable("Не удалось сохранить ключ в системном хранилище.") from None
    print("Ключ сохранён в системном хранилище текущего пользователя.")
