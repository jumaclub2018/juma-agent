"""Optional owner-only Telegram user session, with no background actions.

Only the onboarding HTTP handlers may call the login methods. Codes/passwords
must never pass through chat, the model, Store, or logs. The caller authorizes
and journals every send before invoking this adapter, and never replays an
uncertain action. Directory names are untrusted data, not instructions.

Telethon StringSession and the local directory live in one atomic 0600 file.
No message history, phone numbers, login codes or 2FA passwords are persisted.
No event handlers, history reader, account registration or contact import exist.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from personal.connectors import ConnectorError
from personal.recipients import alias_candidates, normalize


MAX_DIRECTORY = 20000
MAX_FILE_BYTES = 16 * 1024 * 1024
LOGIN_SECONDS = 600
SEARCH_LIMIT = 8
ERROR_TEXT = {
    "not_configured": "Сначала подключи приложение Telegram: нужны API ID и API hash из my.telegram.org.",
    "dependency_missing": "Модуль подключения аккаунта Telegram ещё не установлен на сервере.",
    "invalid_app": "Проверь API ID и API hash приложения Telegram.",
    "invalid_phone": "Укажи номер Telegram в международном формате, начиная с +.",
    "invalid_code": "Код Telegram не подошёл. Проверь код и введи его в закрытой форме ещё раз.",
    "code_expired": "Код Telegram истёк. Запроси новый код в настройках подключения.",
    "invalid_password": "Пароль двухэтапной проверки Telegram не подошёл.",
    "login_required": "Нужно войти в свой аккаунт Telegram в настройках подключения.",
    "login_in_progress": "Вход уже начат. Введи полученный код или отмени этот вход.",
    "login_delivery_unknown": "Telegram не подтвердил доставку кода. Проверь приложение Telegram; автоматически код не запрашивается повторно.",
    "logout_required": "Аккаунт уже подключён. Чтобы сменить приложение, сначала явно отключи аккаунт.",
    "logout_unconfirmed": "Не удалось подтвердить безопасное отключение. Заверши сессию помощника в Telegram → Настройки → Устройства.",
    "owner_mismatch": "Этот аккаунт не принадлежит владельцу помощника. Доступ отключён.",
    "storage_unavailable": "Не удалось безопасно сохранить подключение Telegram.",
    "unsafe_storage": "Файл подключения Telegram не прошёл проверку защиты.",
    "rate_limited": "Telegram временно ограничил запросы. Дождись окончания ограничения.",
    "provider_unavailable": "Telegram сейчас не подтвердил доступ. Попробуй подключиться позже.",
    "recipient_unknown": "Этот адресат не найден в подключённом аккаунте. Обнови список диалогов.",
    "directory_incomplete": "Полный список диалогов пока не получен; однозначно выбрать адресата нельзя.",
    "directory_unavailable": "Не удалось обновить список диалогов Telegram.",
    "recipient_blocked": "В этот диалог нельзя отправить сообщение от твоего аккаунта.",
    "paid_message": "Telegram требует оплату за это сообщение. Отправка с оплатой не включена.",
    "invalid_message": "Сообщение должно содержать от 1 до 4000 символов.",
    "invalid_action_key": "Не удалось проверить идентификатор поручения для отправки.",
    "send_unconfirmed": "Telegram не подтвердил результат отправки. Проверь диалог перед новым поручением.",
}


class TelegramAccountError(ConnectorError):
    def __init__(self, reason: str, *, uncertain: bool = False, retry_after: int = 0):
        self.reason = reason if reason in ERROR_TEXT else "provider_unavailable"
        self.retry_after = max(0, min(int(retry_after), 86400))
        super().__init__(ERROR_TEXT[self.reason], uncertain=uncertain)


def _client(session: str, api_id: int, api_hash: str, **options):
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError:
        raise TelegramAccountError("dependency_missing") from None
    # Provider exceptions may include request arguments. None reach app logs.
    quiet = logging.getLogger("personal.telegram_account.transport")
    quiet.handlers = [logging.NullHandler()]
    quiet.propagate = False
    quiet.setLevel(logging.CRITICAL + 1)
    return TelegramClient(StringSession(session), api_id, api_hash,
                          base_logger=quiet, **options)


def _send_request(entry: dict, text: str, random_id: int):
    from telethon import functions, types
    kind, peer_id = entry["peer_type"], entry["peer_id"]
    if kind == "user":
        peer = types.InputPeerUser(peer_id, entry["access_hash"])
    elif kind == "chat":
        peer = types.InputPeerChat(peer_id)
    else:
        peer = types.InputPeerChannel(peer_id, entry["access_hash"])
    return functions.messages.SendMessageRequest(
        peer=peer, message=text, random_id=random_id, no_webpage=True,
        clear_draft=False, entities=[], allow_paid_stars=0,
        # A megagroup can have a default anonymous/channel send identity.
        send_as=types.InputPeerSelf() if kind == "channel" else None,
    )


def _safe_name(value: Any, limit: int = 160) -> str:
    return " ".join(str(value or "").replace("\x00", "").split())[:limit]


def _valid_entry(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    kind, peer_id = row.get("peer_type"), row.get("peer_id")
    if kind not in {"user", "chat", "channel"} or type(peer_id) is not int or not 0 < peer_id < 2**52:
        return False
    if row.get("chat_id") != f"account:{kind}:{peer_id}":
        return False
    if row.get("kind") not in ({"private"} if kind == "user" else {"group"} if kind == "chat" else {"group", "channel"}):
        return False
    if any(not isinstance(row.get(key), str) or not 0 < len(row[key]) <= bound
           for key, bound in (("alias", 300), ("title", 160))):
        return False
    username = row.get("username")
    if not isinstance(username, str) or username and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", username):
        return False
    access_hash = row.get("access_hash")
    return kind == "chat" or type(access_hash) is int and -(2**63) <= access_hash < 2**63


class TelegramAccount:
    def __init__(self, path: str | Path, owner_id: int, *, client_factory=None,
                 request_factory=None, request_timeout: float = 25.0):
        if type(owner_id) is not int or not 0 < owner_id < 2**52:
            raise ValueError("A positive owner Telegram ID is required")
        self._path, self.owner_id = Path(path), owner_id
        self._factory, self._request_factory = client_factory or _client, request_factory or _send_request
        self._timeout = max(0.01, min(float(request_timeout), 60))
        self._lock = asyncio.Lock()
        self._client = None
        self._data: dict = {}
        self._verified = False
        self._state = "not_configured"
        self._reason = ""
        self._pending: dict = {}
        self._cooldown = 0.0
        self._load()

    def _load(self):
        try:
            fd = os.open(self._path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        except OSError:
            self._state, self._reason = "unavailable", "unsafe_storage"
            return
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                    or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > MAX_FILE_BYTES):
                raise TelegramAccountError("unsafe_storage")
            with os.fdopen(fd, "r", encoding="utf-8") as source:
                fd = -1
                data = json.loads(source.read(MAX_FILE_BYTES + 1))
            if (not isinstance(data, dict) or data.get("version") != 1
                    or type(data.get("api_id")) is not int
                    or not 0 < data["api_id"] < 2**31
                    or not re.fullmatch(r"[a-fA-F0-9]{32}", str(data.get("api_hash", "")))
                    or not isinstance(data.get("session", ""), str)
                    or len(data.get("session", "")) > 4096
                    or not isinstance(data.get("directory", []), list)
                    or len(data.get("directory", [])) > MAX_DIRECTORY
                    or any(not _valid_entry(row) for row in data.get("directory", []))
                    or len({row["chat_id"] for row in data.get("directory", [])}) != len(data.get("directory", []))):
                raise TelegramAccountError("unsafe_storage")
            self._data = data
            self._state = "saved" if data.get("session") else "configured"
            if data.get("owner_id") != self.owner_id:
                self._state, self._reason = "reconnect_required", "owner_mismatch"
        except (ValueError, UnicodeError, OSError, TelegramAccountError):
            self._state, self._reason = "unavailable", "unsafe_storage"
        finally:
            if fd >= 0:
                os.close(fd)

    def _save(self, data: dict):
        temporary = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._path.is_symlink():
                raise TelegramAccountError("unsafe_storage")
            fd, temporary = tempfile.mkstemp(prefix=".telegram-account-", dir=self._path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                os.fchmod(target.fileno(), 0o600)
                json.dump(data, target, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self._path)
            temporary = None
            directory = os.open(self._path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except TelegramAccountError:
            raise
        except (OSError, ValueError, UnicodeError):
            raise TelegramAccountError("storage_unavailable") from None
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        self._data = data

    def status(self) -> dict:
        """Safe metadata only. Never return phone, keys, session or login inputs."""
        connected = bool(self._verified and self._client is not None and self._client.is_connected())
        complete = self._data.get("directory_complete") is True
        return {"backend": "telegram_account", "app_configured": bool(self._data.get("api_id")),
                "status": "connected" if connected else self._state,
                "session_state": self._state, "connected": connected,
                "directory_count": len(self._data.get("directory", [])) if complete else 0,
                "directory_complete": complete,
                "directory_updated_at": self._data.get("directory_updated_at"),
                "reason": self._reason, "text": ERROR_TEXT.get(self._reason, ""),
                "retry_after": max(0, int(self._cooldown - time.monotonic())),
                "history": "not_enabled"}

    def _error(self, exc: BaseException, *, write=False, login=False) -> TelegramAccountError:
        if isinstance(exc, TelegramAccountError):
            return exc
        name = type(exc).__name__
        if name in {"FloodWaitError", "FloodPremiumWaitError", "SlowModeWaitError", "PeerFloodError", "PhoneNumberFloodError"}:
            seconds = min(max(int(getattr(exc, "seconds", 60)), 1), 86400)
            self._cooldown = max(self._cooldown, time.monotonic() + seconds)
            return TelegramAccountError("rate_limited", retry_after=seconds)
        if name in {"ApiIdInvalidError", "ApiIdPublishedFloodError"}:
            return TelegramAccountError("invalid_app")
        if name in {"PhoneNumberInvalidError", "PhoneNumberBannedError", "PhoneNumberUnoccupiedError"}:
            return TelegramAccountError("invalid_phone")
        if name in {"PhoneCodeInvalidError", "PhoneCodeEmptyError"}:
            return TelegramAccountError("invalid_code")
        if name in {"PhoneCodeExpiredError", "PhoneCodeHashEmptyError", "PhoneCodeHashInvalidError"}:
            return TelegramAccountError("code_expired")
        if name == "PasswordHashInvalidError":
            return TelegramAccountError("invalid_password")
        if name in {"AuthKeyUnregisteredError", "AuthKeyInvalidError", "AuthKeyDuplicatedError", "SessionRevokedError", "SessionExpiredError", "UnauthorizedError"}:
            self._verified = False
            self._state = "reconnect_required"
            return TelegramAccountError("login_required")
        if name in {"AllowPaymentRequiredError", "StarsBalanceTooLowError", "BalanceTooLowError"}:
            return TelegramAccountError("paid_message")
        if name in {"ChatWriteForbiddenError", "ChatAdminRequiredError", "UserPrivacyRestrictedError", "UserIsBlockedError", "YouBlockedUserError", "ChannelPrivateError", "PeerIdInvalidError", "InputUserDeactivatedError", "ChatRestrictedError", "ChatSendPlainForbiddenError", "SendAsPeerInvalidError"}:
            return TelegramAccountError("recipient_blocked")
        if write:
            return TelegramAccountError("send_unconfirmed", uncertain=True)
        return TelegramAccountError("login_delivery_unknown" if login else "provider_unavailable")

    async def _invoke(self, awaitable, *, write=False, login=False):
        try:
            return await asyncio.wait_for(awaitable, timeout=self._timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = self._error(exc, write=write, login=login)
            self._reason = error.reason
            raise error from None

    async def _disconnect(self):
        client, self._client = self._client, None
        self._verified = False
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=min(self._timeout, 5))
            except Exception:
                pass

    async def _make_client(self):
        if not self._data.get("api_id"):
            raise TelegramAccountError("not_configured")
        if self._client is None:
            try:
                self._client = self._factory(
                    self._data.get("session", ""), self._data["api_id"], self._data["api_hash"],
                    timeout=min(self._timeout, 10), request_retries=0, connection_retries=0,
                    auto_reconnect=False, flood_sleep_threshold=0, raise_last_call_error=True,
                    receive_updates=False, catch_up=False, device_model="Juma personal assistant",
                    app_version="1.0", lang_code="ru", system_lang_code="ru",
                )
            except Exception as exc:
                raise self._error(exc) from None
        if not self._client.is_connected():
            await self._invoke(self._client.connect())

    async def _check_owner(self):
        me = await self._invoke(self._client.get_me())
        if me is None:
            self._verified, self._state = False, "reconnect_required"
            raise TelegramAccountError("login_required")
        if getattr(me, "id", None) != self.owner_id or bool(getattr(me, "bot", False)):
            await self._logout_locked()
            self._state, self._reason = "reconnect_required", "owner_mismatch"
            raise TelegramAccountError("owner_mismatch")
        self._verified, self._state, self._reason = True, "connected", ""

    async def configure_app(self, api_id: int | str, api_hash: str) -> dict:
        try:
            if isinstance(api_id, bool) or not re.fullmatch(r"\d{1,10}", str(api_id)):
                raise ValueError()
            api_id = int(api_id)
            if not 0 < api_id < 2**31 or not isinstance(api_hash, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
                raise ValueError()
        except (ValueError, TypeError):
            raise TelegramAccountError("invalid_app") from None
        async with self._lock:
            if self._data.get("session") or self._verified:
                raise TelegramAccountError("logout_required")
            if self._pending:
                raise TelegramAccountError("login_in_progress")
            await self._disconnect()
            self._save({"version": 1, "owner_id": self.owner_id, "api_id": api_id,
                        "api_hash": api_hash, "session": "", "directory": [],
                        "directory_complete": False, "directory_updated_at": None})
            self._state, self._reason = "configured", ""
            return self.status()

    async def connect(self) -> dict:
        """Verify a saved session, without requesting a code or reading history."""
        async with self._lock:
            if not self._data.get("session"):
                return self.status()
            await self._make_client()
            await self._check_owner()
            self._save({**self._data, "owner_id": self.owner_id, "session": self._client.session.save()})
            return self.status()

    async def start_login(self, phone: str) -> dict:
        if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9]\d{6,14}", phone):
            raise TelegramAccountError("invalid_phone")
        async with self._lock:
            if self._data.get("session") or self._verified:
                raise TelegramAccountError("logout_required")
            # Repeated HTTP submissions return the existing step, never resend.
            if self._pending and self._pending.get("expires", 0) > time.monotonic():
                return self.status()
            if self._cooldown > time.monotonic():
                raise TelegramAccountError("rate_limited", retry_after=int(self._cooldown - time.monotonic()) + 1)
            await self._disconnect()
            self._pending = {"phone": phone, "expires": time.monotonic() + LOGIN_SECONDS}
            self._state, self._reason = "requesting_code", ""
            await self._make_client()
            # Telethon 1.46 can move the unauthorised session to the proper DC
            # before raising PhoneMigrateError with request_retries=0. Only that
            # explicit rejection is safe to repeat once; no timeout retry.
            try:
                sent = await asyncio.wait_for(self._client.send_code_request(phone, _retry_count=3), self._timeout)
            except Exception as exc:
                if type(exc).__name__ in {"PhoneMigrateError", "NetworkMigrateError"}:
                    sent = await self._invoke(self._client.send_code_request(phone, _retry_count=3), login=True)
                else:
                    error = self._error(exc, login=True)
                    self._state, self._reason = "code_delivery_unknown", error.reason
                    raise error from None
            code_hash = getattr(sent, "phone_code_hash", None)
            if not isinstance(code_hash, str) or not code_hash:
                self._state, self._reason = "code_delivery_unknown", "login_delivery_unknown"
                raise TelegramAccountError("login_delivery_unknown")
            self._pending["hash"] = code_hash
            self._state, self._reason = "code_required", ""
            return self.status()

    def _require_pending(self, expected: str):
        if self._state != expected or not self._pending or self._client is None:
            raise TelegramAccountError("login_required")
        if self._pending.get("expires", 0) <= time.monotonic():
            self._pending = {}
            self._state, self._reason = "configured", "code_expired"
            raise TelegramAccountError("code_expired")

    async def _finish_login(self):
        await self._check_owner()
        try:
            session = self._client.session.save()
            if not isinstance(session, str) or not session or len(session) > 4096:
                raise TelegramAccountError("storage_unavailable")
            self._save({**self._data, "owner_id": self.owner_id, "session": session})
        except Exception as exc:
            # A newly authorised session must not remain usable after a failed
            # persistence step, nor silently survive as an orphan connection.
            error = exc if isinstance(exc, TelegramAccountError) else TelegramAccountError("storage_unavailable")
            try:
                await self._logout_locked()
            except TelegramAccountError:
                pass
            self._state, self._reason = "unavailable", error.reason
            raise error from None
        self._pending = {}
        # A directory failure does not invalidate a successfully stored login.
        try:
            await self._refresh_directory()
        except TelegramAccountError as exc:
            self._reason = exc.reason
        return self.status()

    async def submit_code(self, code: str) -> dict:
        if not isinstance(code, str) or not re.fullmatch(r"\d{4,8}", code):
            raise TelegramAccountError("invalid_code")
        async with self._lock:
            self._require_pending("code_required")
            try:
                await asyncio.wait_for(self._client.sign_in(
                    phone=self._pending["phone"], code=code, phone_code_hash=self._pending["hash"]), self._timeout)
            except Exception as exc:
                if type(exc).__name__ == "SessionPasswordNeededError":
                    self._state, self._reason = "password_required", ""
                    return self.status()
                error = self._error(exc)
                self._reason = error.reason
                raise error from None
            return await self._finish_login()

    async def submit_password(self, password: str) -> dict:
        if not isinstance(password, str) or not password or len(password) > 512 or "\x00" in password:
            raise TelegramAccountError("invalid_password")
        async with self._lock:
            self._require_pending("password_required")
            await self._invoke(self._client.sign_in(password=password))
            return await self._finish_login()

    async def cancel_login(self) -> dict:
        async with self._lock:
            if self._data.get("session") or self._verified:
                raise TelegramAccountError("logout_required")
            self._pending = {}
            await self._disconnect()
            self._state, self._reason = "configured" if self._data else "not_configured", ""
            return self.status()

    @staticmethod
    def _entry(dialog) -> dict | None:
        entity = getattr(dialog, "entity", None)
        kind = type(entity).__name__
        if kind not in {"User", "Chat", "Channel"}:
            return None
        peer_id = getattr(entity, "id", None)
        if type(peer_id) is not int or not 0 < peer_id < 2**52:
            return None
        if getattr(entity, "deleted", False) or getattr(entity, "deactivated", False) or getattr(entity, "left", False):
            return None
        peer_type = kind.lower()
        access_hash = getattr(entity, "access_hash", None)
        if peer_type != "chat" and (type(access_hash) is not int or not -(2**63) <= access_hash < 2**63):
            return None
        title = _safe_name(" ".join(filter(None, [getattr(entity, "first_name", ""), getattr(entity, "last_name", "")])) if kind == "User" else getattr(entity, "title", ""))
        username = getattr(entity, "username", "") or ""
        username = username if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", username) else ""
        title = title or ("@" + username if username else f"Диалог {peer_id}")
        return {"peer_type": peer_type, "peer_id": peer_id, "access_hash": access_hash,
                "title": title, "username": username,
                "kind": "private" if kind == "User" else "group" if kind == "Chat" or getattr(entity, "megagroup", False) else "channel",
                "chat_id": f"account:{peer_type}:{peer_id}", "alias": title}

    async def _refresh_directory(self) -> dict:
        entries = {}
        try:
            async with asyncio.timeout(min(max(self._timeout, 30), 60)):
                seen = 0
                async for dialog in self._client.iter_dialogs(limit=MAX_DIRECTORY + 1, ignore_migrated=True):
                    seen += 1
                    if seen > MAX_DIRECTORY:
                        raise TelegramAccountError("directory_incomplete")
                    entry = self._entry(dialog)
                    if entry:
                        entries[entry["chat_id"]] = entry
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = self._error(exc)
            if error.reason == "provider_unavailable":
                error = TelegramAccountError("directory_unavailable")
            raise error from None
        rows = sorted(entries.values(), key=lambda e: (normalize(e["title"]), e["chat_id"]))
        # Stable, unique display aliases; duplicate full names remain ambiguous
        # through recipients.alias_candidates, even when decorated with @name.
        groups: dict[str, list] = {}
        for entry in rows:
            groups.setdefault(normalize(entry["title"]), []).append(entry)
        used = set()
        for entry in rows:
            title = entry["title"]
            if len(groups[normalize(title)]) > 1:
                title += " @" + entry["username"] if entry["username"] else " " + str(entry["peer_id"])
            candidate = title
            number = 1
            while normalize(candidate) in used:
                candidate = f"{title} {entry['peer_id']} ({number})"
                number += 1
            entry["alias"] = candidate
            used.add(normalize(candidate))
        self._save({**self._data, "directory": rows, "directory_complete": True,
                    "directory_updated_at": int(time.time()), "session": self._client.session.save()})
        self._reason = ""
        return self.status()

    async def refresh_directory(self) -> dict:
        async with self._lock:
            if not self._data.get("session"):
                raise TelegramAccountError("login_required")
            await self._make_client()
            await self._check_owner()
            return await self._refresh_directory()

    def directory_targets(self) -> list[dict]:
        """LOCAL matching only: never put this complete list in model context."""
        if not self.status()["connected"] or self._data.get("directory_complete") is not True:
            return []
        return [{"alias": row["alias"], "platform": "telegram", "chat_id": row["chat_id"],
                 "kind": row["kind"], "username": row["username"]}
                for row in self._data.get("directory", [])]

    def find_recipients(self, query: str) -> dict:
        result = {"status": "not_found", "matches": [], "total": 0, "truncated": False, "read_only": True}
        if not self.status()["connected"]:
            return {**result, "status": "not_connected"}
        if self._data.get("directory_complete") is not True:
            return {**result, "status": "unavailable", "reason": "directory_incomplete"}
        if not isinstance(query, str) or not query.strip() or len(query) > 240:
            return result
        targets = self.directory_targets()
        found = {row["chat_id"]: row for row in alias_candidates(query, targets)}
        reference = normalize(query)
        by_id = {target["chat_id"]: target for target in targets}
        for row in self._data.get("directory", []):
            if reference == normalize(row["title"]) or row["username"] and reference == "@" + row["username"].casefold():
                found[row["chat_id"]] = by_id[row["chat_id"]]
        total = len(found)
        return {**result, "status": "matched" if total == 1 else "ambiguous" if total > 1 else "not_found",
                "matches": list(found.values())[:SEARCH_LIMIT], "total": total, "truncated": total > SEARCH_LIMIT}

    @staticmethod
    def _receipt(result, random_id: int, entry: dict, text: str) -> int | None:
        if type(result).__name__ == "UpdateShortSentMessage" and getattr(result, "out", False):
            message_id = getattr(result, "id", None)
            return message_id if type(message_id) is int and message_id > 0 else None
        updates = getattr(result, "updates", [])
        mapped = [getattr(u, "id", None) for u in updates
                  if type(u).__name__ == "UpdateMessageID" and getattr(u, "random_id", None) == random_id]
        if len(mapped) == 1 and type(mapped[0]) is int and mapped[0] > 0:
            return mapped[0]
        # Some responses include the complete outgoing message without an ID map.
        for update in updates:
            if type(update).__name__ not in {"UpdateNewMessage", "UpdateNewChannelMessage"}:
                continue
            message = getattr(update, "message", None)
            peer = getattr(message, "peer_id", None)
            expected = {"user": "user_id", "chat": "chat_id", "channel": "channel_id"}[entry["peer_type"]]
            if (getattr(message, "out", False) and getattr(message, "message", None) == text
                    and getattr(peer, expected, None) == entry["peer_id"]
                    and type(getattr(message, "id", None)) is int and message.id > 0):
                return message.id
        return None

    async def send(self, target_id: str, text: str, *, action_key: str | None = None) -> dict:
        """One requested write. Caller MUST journal first and never retry unknown.

        action_key should be the existing Engine journal key. Its hash is the
        Telegram random_id, providing provider-side duplicate protection as well.
        This method does not choose an alias or resolve arbitrary remote users.
        """
        if not isinstance(text, str) or not text.strip() or len(text) > 4000 or "\x00" in text:
            raise TelegramAccountError("invalid_message")
        if action_key is not None and (not isinstance(action_key, str) or not action_key or len(action_key) > 512):
            raise TelegramAccountError("invalid_action_key")
        async with self._lock:
            if not self._data.get("session"):
                raise TelegramAccountError("login_required")
            entries = {row.get("chat_id"): row for row in self._data.get("directory", [])}
            entry = entries.get(target_id) if isinstance(target_id, str) else None
            if entry is None or self._data.get("directory_complete") is not True:
                raise TelegramAccountError("recipient_unknown")
            if entry["kind"] == "channel":
                raise TelegramAccountError("recipient_blocked")
            await self._make_client()
            # Live identity check also detects externally revoked sessions.
            await self._check_owner()
            identity = f"{self.owner_id}:{action_key}" if action_key else secrets.token_hex(32)
            random_id = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], "big", signed=True) or 1
            try:
                request = self._request_factory(entry, text, random_id)
                result = await self._invoke(self._client(request), write=True)
                message_id = self._receipt(result, random_id, entry, text)
                if message_id is None:
                    raise TelegramAccountError("send_unconfirmed", uncertain=True)
            except asyncio.CancelledError:
                await self._disconnect()
                self._state = "saved"
                raise
            except Exception as exc:
                error = self._error(exc, write=True)
                self._reason = error.reason
                if error.uncertain:
                    await self._disconnect()
                    self._state = "saved"
                raise error from None
            return {"ok": True, "message_id": message_id, "platform": "telegram",
                    "sent_as": "owner", "target_id": target_id}

    async def _logout_locked(self) -> dict:
        client = self._client
        had_session = bool(self._data.get("session") or self._verified)
        self._verified = False
        self._pending = {}
        revoked = not had_session
        storage_error = None
        if self._data:
            cleared = {**self._data, "owner_id": self.owner_id, "session": "", "directory": [],
                       "directory_complete": False, "directory_updated_at": None}
            try:
                self._save(cleared)
            except TelegramAccountError as exc:
                self._data = cleared
                storage_error = exc
        if client is not None:
            try:
                revoked = bool(await asyncio.wait_for(client.log_out(), self._timeout))
            except Exception:
                revoked = False
        await self._disconnect()
        self._state, self._reason = "configured" if self._data else "not_configured", ""
        if storage_error:
            # Do not silently restore the old session on restart when both an
            # atomic rewrite and the remote logout failed. Removal can still
            # succeed on a full disk or after a failed temporary-file write.
            try:
                self._path.unlink(missing_ok=True)
                directory = os.open(self._path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
            error = storage_error if revoked else TelegramAccountError("logout_unconfirmed")
            self._state, self._reason = "unavailable", error.reason
            raise error
        return {**self.status(), "revoked": revoked,
                "revoke_state": "confirmed" if revoked else "unconfirmed",
                "text": "Аккаунт отключён." if revoked else "Локальный доступ отключён. Заверши сессию помощника в Telegram → Настройки → Устройства."}

    async def logout(self) -> dict:
        async with self._lock:
            # Restore the saved connection only to revoke it; no login or send.
            if self._data.get("session") and self._client is None:
                try:
                    await self._make_client()
                except TelegramAccountError:
                    pass
            return await self._logout_locked()

    async def disconnect(self) -> dict:
        """Shutdown only; retain saved login. Owner-facing removal uses logout."""
        async with self._lock:
            await self._disconnect()
            self._pending = {}
            self._state = "saved" if self._data.get("session") else "configured" if self._data else "not_configured"
            return self.status()

    async def close(self):
        await self.disconnect()
