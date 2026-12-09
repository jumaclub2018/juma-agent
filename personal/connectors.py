"""Small, explicit connectors for the personal assistant.

No SDK credentials, URLs, response bodies, or bearer tokens are included in
exceptions. A caller must journal write operations and must not automatically
repeat an operation whose outcome is marked uncertain.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import date as Date
from datetime import datetime, time as Time, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx


MOSCOW = ZoneInfo("Europe/Moscow")
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
CALENDAR_BASE_URL = "https://www.googleapis.com/calendar/v3"
TELEGRAM_BASE_URL = "https://api.telegram.org"
MAX_BASE_URL = "https://platform-api2.max.ru"
ACTION_MARKER = "ego_action"
REQUEST_TIMEOUT = 25.0
MAX_LISTED_EVENTS = 1000


class ConnectorError(Exception):
    """An intentionally safe error, with an explicit write uncertainty flag."""

    def __init__(self, message: str, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = bool(uncertain)


def _text(value: Any, label: str, *, empty: bool = False, limit: int = 10000) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ConnectorError(f"Не указано корректное поле: {label}.")
    if len(value) > limit or "\x00" in value:
        raise ConnectorError(f"Слишком длинное или некорректное поле: {label}.")
    return value


def _date(value: Any) -> Date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ConnectorError("Дата должна быть указана в формате ГГГГ-ММ-ДД.")
    try:
        return Date.fromisoformat(value)
    except ValueError:
        raise ConnectorError("Указана несуществующая дата.") from None


def _times(date: str, time: str, duration_minutes: int) -> tuple[dict, dict]:
    day = _date(date)
    if not isinstance(time, str) or not re.fullmatch(r"\d{2}:\d{2}", time):
        raise ConnectorError("Время должно быть указано в формате ЧЧ:ММ.")
    if type(duration_minutes) is not int or not 1 <= duration_minutes <= 1440:
        raise ConnectorError("Продолжительность должна быть от 1 до 1440 минут.")
    try:
        clock = Time.fromisoformat(time)
        start = datetime.combine(day, clock, MOSCOW)
        end = start + timedelta(minutes=duration_minutes)
    except (ValueError, OverflowError):
        raise ConnectorError("Указаны некорректные дата или время.") from None
    return (
        {"dateTime": start.isoformat(), "timeZone": "Europe/Moscow"},
        {"dateTime": end.isoformat(), "timeZone": "Europe/Moscow"},
    )


def _object(response: httpx.Response, *, uncertain: bool = False) -> dict:
    try:
        result = response.json()
    except (ValueError, TypeError):
        raise ConnectorError("Сервис вернул некорректный ответ.", uncertain) from None
    if not isinstance(result, dict):
        raise ConnectorError("Сервис вернул некорректный ответ.", uncertain)
    return result


def _status_error(service: str, code: int, *, write: bool = False) -> ConnectorError:
    uncertain = write and (code >= 500 or code == 408)
    if code == 401:
        message = f"Нужно заново подключить {service}: доступ не подтверждён."
    elif code == 403:
        message = f"Нет необходимых прав для действия в сервисе {service}."
    elif code in (404, 410):
        message = f"Объект не найден в сервисе {service}."
    elif code in (409, 412):
        message = f"Объект в сервисе {service} уже изменился; нужно проверить его заново."
    elif code == 429:
        message = f"Сервис {service} временно ограничил запросы."
    else:
        message = f"Сервис {service} не выполнил запрос (HTTP {code})."
    return ConnectorError(message, uncertain)


def _event(event: dict) -> dict:
    """Return only the fields needed by the planner; provider data is untrusted."""
    start = event.get("start") if isinstance(event.get("start"), dict) else {}
    end = event.get("end") if isinstance(event.get("end"), dict) else {}
    return {
        "id": event.get("id", ""),
        "title": event.get("summary", ""),
        "start": start.get("dateTime", start.get("date", "")),
        "end": end.get("dateTime", end.get("date", "")),
        "description": event.get("description", ""),
        "location": event.get("location", ""),
        "etag": event.get("etag", ""),
        "html_link": event.get("htmlLink", ""),
        "recurring_event_id": event.get("recurringEventId"),
        "has_attendees": bool(event.get("attendees")),
    }


def _same_time(actual: Any, expected: dict) -> bool:
    if not isinstance(actual, dict) or not isinstance(actual.get("dateTime"), str):
        return False
    try:
        parsed = datetime.fromisoformat(actual["dateTime"].replace("Z", "+00:00"))
        wanted = datetime.fromisoformat(expected["dateTime"])
        return parsed.tzinfo is not None and parsed == wanted
    except (ValueError, TypeError):
        return False


def _matches(event: dict, expected: dict, *, marker: bool = False) -> bool:
    if event.get("id") != expected["id"] or event.get("status") == "cancelled":
        return False
    if event.get("summary", "") != expected["summary"]:
        return False
    if not _same_time(event.get("start"), expected["start"]):
        return False
    if not _same_time(event.get("end"), expected["end"]):
        return False
    if marker:
        properties = event.get("extendedProperties")
        private = properties.get("private") if isinstance(properties, dict) else None
        if not isinstance(private, dict):
            return False
        if private.get(ACTION_MARKER) != expected["id"]:
            return False
        if event.get("description", "") != expected.get("description", ""):
            return False
    return True


class GoogleCalendar:
    """Calendar-only OAuth adapter. The supplied AsyncClient remains caller-owned."""

    def __init__(
        self, client: httpx.AsyncClient, token_json: str, calendar_id: str = "primary"
    ) -> None:
        self.client = client
        self.calendar_id = _text(calendar_id, "календарь", limit=1024)
        self.config_error: ConnectorError | None = None
        try:
            credentials = json.loads(token_json)
        except (ValueError, TypeError):
            credentials = {}
            self.config_error = ConnectorError("Некорректные настройки подключения Google Календаря.")
        if not isinstance(credentials, dict):
            credentials = {}
            self.config_error = ConnectorError("Некорректные настройки подключения Google Календаря.")
        installed = credentials.get("installed")
        installed = installed if isinstance(installed, dict) else {}
        self._refresh_token = credentials.get("refresh_token")
        self._client_id = credentials.get("client_id", installed.get("client_id"))
        self._client_secret = credentials.get("client_secret", installed.get("client_secret"))
        if self.config_error is None and not all(
            isinstance(value, str) and value.strip()
            for value in (self._refresh_token, self._client_id, self._client_secret)
        ):
            self.config_error = ConnectorError("Google Календарь не подключён: нужны данные OAuth и refresh token.")
        # Never use a token_uri from externally supplied JSON: it could leak secrets.
        self._token = credentials.get("token", credentials.get("access_token", ""))
        if not isinstance(self._token, str):
            self._token = ""
        self._expires_at = 0.0
        expiry = credentials.get("expiry")
        if isinstance(expiry, str):
            try:
                parsed = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                self._expires_at = parsed.timestamp()
            except (ValueError, OverflowError):
                pass
        self._token_lock = asyncio.Lock()
        self._base = f"{CALENDAR_BASE_URL}/calendars/{quote(self.calendar_id, safe='')}/events"

    async def _ensure_token(self) -> str:
        if self.config_error is not None:
            raise self.config_error
        async with self._token_lock:
            now = datetime.now(timezone.utc).timestamp()
            if self._token and self._expires_at > now + 60:
                return self._token
            try:
                response = await self.client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "refresh_token": self._refresh_token,
                        "grant_type": "refresh_token",
                    },
                    timeout=REQUEST_TIMEOUT,
                    follow_redirects=False,
                )
            except (httpx.HTTPError, ValueError):
                raise ConnectorError("Не удалось обновить доступ к Google Календарю.") from None
            if response.status_code != 200:
                raise ConnectorError("Нужно заново подключить Google Календарь: доступ не обновлён.")
            payload = _object(response)
            token = payload.get("access_token")
            if not isinstance(token, str) or not token or any(ord(c) < 32 for c in token):
                raise ConnectorError("Google не выдал корректный токен доступа.")
            try:
                lifetime = int(payload.get("expires_in", 3600))
            except (ValueError, TypeError, OverflowError):
                raise ConnectorError("Google вернул некорректный срок доступа.") from None
            if not 1 <= lifetime <= 86400:
                raise ConnectorError("Google вернул некорректный срок доступа.")
            self._token = token
            self._expires_at = now + lifetime
            return token

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        etag: str | None = None,
    ) -> httpx.Response:
        token = await self._ensure_token()
        headers = {"Authorization": f"Bearer {token}"}
        if etag is not None:
            headers["If-Match"] = etag
        try:
            return await self.client.request(
                method,
                url,
                headers=headers,
                params=params,
                json=body,
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            )
        except (httpx.HTTPError, ValueError):
            raise ConnectorError(
                "Не удалось получить подтверждение от Google Календаря.",
                uncertain=method != "GET",
            ) from None

    def _url(self, event_id: str) -> str:
        value = _text(event_id, "идентификатор события", limit=2048)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ConnectorError("Некорректный идентификатор события.")
        return f"{self._base}/{quote(value, safe='')}"

    async def _get(self, event_id: str, *, after_write: bool = False) -> dict:
        try:
            response = await self._request("GET", self._url(event_id))
            if response.status_code != 200:
                raise _status_error("Google Календарь", response.status_code)
            return _object(response, uncertain=after_write)
        except ConnectorError as exc:
            if after_write:
                raise ConnectorError(
                    "Google принял запрос, но результат изменения календаря пока не подтверждён.",
                    uncertain=True,
                ) from None
            raise exc

    async def probe(self) -> dict:
        """Check auth and event access without returning any event contents."""
        try:
            response = await self._request(
                "GET",
                self._base,
                params={"maxResults": 1, "fields": "kind,timeZone,accessRole"},
            )
            if response.status_code != 200:
                raise _status_error("Google Календарь", response.status_code)
            payload = _object(response)
        except ConnectorError as exc:
            return {
                "status": "unavailable",
                "calendar_id": self.calendar_id,
                "timezone": "Europe/Moscow",
                "can_write": False,
                "error": str(exc),
            }
        return {
            "status": "connected",
            "calendar_id": self.calendar_id,
            "timezone": payload.get("timeZone", "Europe/Moscow"),
            "can_write": payload.get("accessRole") in ("writer", "owner"),
        }

    async def list_events(self, date_from: str, date_to: str, query: str = "") -> dict:
        start_day, last_day = _date(date_from), _date(date_to)
        if last_day < start_day:
            raise ConnectorError("Конец периода не может быть раньше начала.")
        _text(query, "поисковый запрос", empty=True, limit=1024)
        try:
            end_day = last_day + timedelta(days=1)
        except OverflowError:
            raise ConnectorError("Указан слишком поздний конец периода.") from None
        params: dict[str, Any] = {
            "timeMin": datetime.combine(start_day, Time.min, MOSCOW).isoformat(),
            "timeMax": datetime.combine(end_day, Time.min, MOSCOW).isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "showDeleted": "false",
            "maxResults": 250,
            "timeZone": "Europe/Moscow",
            "fields": "nextPageToken,items(id,summary,start,end,description,location,etag,htmlLink,recurringEventId,status,attendees(email))",
        }
        if query:
            params["q"] = query
        events: list[dict] = []
        seen_tokens: set[str] = set()
        while True:
            response = await self._request("GET", self._base, params=params)
            if response.status_code != 200:
                raise _status_error("Google Календарь", response.status_code)
            payload = _object(response)
            items = payload.get("items", [])
            if not isinstance(items, list):
                raise ConnectorError("Google Календарь вернул некорректный список событий.")
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    raise ConnectorError("Google Календарь вернул некорректное событие.")
                if item.get("status") != "cancelled":
                    events.append(_event(item))
            next_page = payload.get("nextPageToken")
            if len(events) >= MAX_LISTED_EVENTS:
                return {
                    "events": events[:MAX_LISTED_EVENTS],
                    "truncated": bool(next_page) or len(events) > MAX_LISTED_EVENTS,
                    "timezone": "Europe/Moscow",
                }
            if not next_page:
                return {"events": events, "truncated": False, "timezone": "Europe/Moscow"}
            if not isinstance(next_page, str) or next_page in seen_tokens:
                raise ConnectorError("Google Календарь вернул некорректное продолжение списка.")
            seen_tokens.add(next_page)
            params["pageToken"] = next_page

    async def create_event(
        self,
        title: str,
        date: str,
        time: str,
        duration_minutes: int = 60,
        description: str = "",
        action_key: str = "",
    ) -> dict:
        _text(title, "название события", limit=1024)
        _text(description, "описание", empty=True, limit=50000)
        _text(action_key, "ключ операции", limit=4096)
        start, end = _times(date, time, duration_minutes)
        event_id = hashlib.sha256(action_key.encode("utf-8")).hexdigest()
        body = {
            "id": event_id,
            "summary": title,
            "start": start,
            "end": end,
            "description": description,
            "extendedProperties": {"private": {ACTION_MARKER: event_id}},
        }
        response = await self._request(
            "POST", self._base, params={"sendUpdates": "none"}, body=body
        )
        conflict = response.status_code == 409
        if not conflict and not 200 <= response.status_code < 300:
            raise _status_error("Google Календарь", response.status_code, write=True)
        actual = await self._get(event_id, after_write=True)
        if not _matches(actual, body, marker=True):
            raise ConnectorError(
                "Найденное событие не совпадает с поручением; повторная запись не выполнена.",
                uncertain=not conflict,
            )
        return {
            "status": "already_created" if conflict else "created",
            "event": _event(actual),
        }

    async def patch_event(
        self,
        event_id: str,
        date: str,
        time: str,
        duration_minutes: int = 60,
        title: str | None = None,
    ) -> dict:
        url = self._url(event_id)
        start, end = _times(date, time, duration_minutes)
        if title is not None:
            _text(title, "название события", limit=1024)
        original = await self._get(event_id)
        if original.get("status") == "cancelled":
            raise ConnectorError("Событие уже удалено.")
        if original.get("attendees"):
            raise ConnectorError("У события есть приглашённые участники. Изменить его можно вручную в календаре.")
        if original.get("recurrence"):
            raise ConnectorError("Для переноса повторяющегося события выбери конкретную дату.")
        etag = original.get("etag")
        if not isinstance(etag, str) or not etag:
            raise ConnectorError("Не удалось проверить версию события перед переносом.")
        body = {"start": dict(start), "end": dict(end)}
        # Clear an all-day date when converting an all-day event into a timed one.
        if isinstance(original.get("start"), dict) and "date" in original["start"]:
            body["start"]["date"] = None
        if isinstance(original.get("end"), dict) and "date" in original["end"]:
            body["end"]["date"] = None
        if title is not None:
            body["summary"] = title
        response = await self._request(
            "PATCH", url, params={"sendUpdates": "none"}, body=body, etag=etag
        )
        if not 200 <= response.status_code < 300:
            raise _status_error("Google Календарь", response.status_code, write=True)
        actual = await self._get(event_id, after_write=True)
        expected = {
            "id": event_id,
            "summary": title if title is not None else original.get("summary", ""),
            "start": start,
            "end": end,
        }
        if not _matches(actual, expected):
            raise ConnectorError("Перенос события пока не подтверждён.", uncertain=True)
        return {"status": "updated", "event": _event(actual)}

    async def delete_event(self, event_id: str, expected_etag: str | None = None) -> dict:
        """Caller must obtain and journal confirmation before calling this method."""
        url = self._url(event_id)
        original = await self._get(event_id)
        if original.get("status") == "cancelled":
            return {"status": "deleted", "event_id": event_id}
        if original.get("attendees"):
            raise ConnectorError("У события есть приглашённые участники. Удалить его можно вручную в календаре.")
        if original.get("recurrence"):
            raise ConnectorError("Для удаления повторяющегося события выбери конкретную дату.")
        etag = original.get("etag")
        if not isinstance(etag, str) or not etag:
            raise ConnectorError("Не удалось проверить версию события перед удалением.")
        if expected_etag is not None and etag != expected_etag:
            raise ConnectorError("Событие изменилось после запроса подтверждения. Найди его заново.")
        response = await self._request(
            "DELETE", url, params={"sendUpdates": "none"}, etag=etag
        )
        if not 200 <= response.status_code < 300:
            raise _status_error("Google Календарь", response.status_code, write=True)
        try:
            check = await self._request("GET", url)
            if check.status_code in (404, 410):
                return {"status": "deleted", "event_id": event_id}
            if check.status_code == 200 and _object(check).get("status") == "cancelled":
                return {"status": "deleted", "event_id": event_id}
        except ConnectorError:
            pass
        raise ConnectorError("Удаление события пока не подтверждено.", uncertain=True)


class Messenger:
    """Send only to explicit destinations. Resolving/allowlisting is caller-owned."""

    def __init__(
        self, client: httpx.AsyncClient, telegram_token: str, max_token: str = ""
    ) -> None:
        self.client = client
        self._telegram_token = telegram_token
        self._max_token = max_token

    async def send(self, platform: str, chat_id: str | int, text: str) -> dict:
        if platform not in ("telegram", "max"):
            raise ConnectorError("Этот мессенджер пока не подключён.")
        if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)):
            raise ConnectorError("Не указан корректный идентификатор чата.")
        chat = str(chat_id)
        numeric = re.fullmatch(r"-?\d{1,20}", chat)
        channel = platform == "telegram" and re.fullmatch(r"@[A-Za-z0-9_]{5,32}", chat)
        if not numeric and not channel:
            raise ConnectorError("Не указан корректный идентификатор чата.")
        if numeric and not -(2**63) <= int(chat) < 2**63:
            raise ConnectorError("Идентификатор чата выходит за допустимые пределы.")
        _text(text, "текст сообщения", limit=4096 if platform == "telegram" else 4000)
        token = self._telegram_token if platform == "telegram" else self._max_token
        if not isinstance(token, str) or not token or any(ord(c) < 32 for c in token):
            raise ConnectorError("Мессенджер ещё не подключён.")
        if platform == "telegram":
            url = f"{TELEGRAM_BASE_URL}/bot{quote(token, safe=':')}/sendMessage"
            request = {
                "json": {"chat_id": chat, "text": text, "link_preview_options": {"is_disabled": True}},
            }
        else:
            url = f"{MAX_BASE_URL}/messages"
            request = {
                "params": {"chat_id": chat, "disable_link_preview": "true"},
                "headers": {"Authorization": token},
                "json": {"text": text},
            }
        try:
            response = await self.client.post(
                url, **request, timeout=REQUEST_TIMEOUT, follow_redirects=False
            )
        except (httpx.HTTPError, ValueError):
            raise ConnectorError(
                "Подтверждение отправки не получено; повторно сообщение не отправляю.",
                uncertain=True,
            ) from None
        if not 200 <= response.status_code < 300:
            raise _status_error(platform.upper(), response.status_code, write=True)
        payload = _object(response, uncertain=True)
        if platform == "telegram":
            if payload.get("ok") is not True:
                code = payload.get("error_code")
                if type(code) is int and 400 <= code <= 599:
                    raise _status_error("Telegram", code, write=True)
                raise ConnectorError("Telegram не подтвердил отправку сообщения.", uncertain=True)
            result = payload.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
        else:
            message = payload.get("message")
            body = message.get("body") if isinstance(message, dict) else None
            message_id = body.get("mid") if isinstance(body, dict) else None
        if not isinstance(message_id, (str, int)) or isinstance(message_id, bool):
            raise ConnectorError("Мессенджер не вернул подтверждение отправки.", uncertain=True)
        if not str(message_id):
            raise ConnectorError("Мессенджер не вернул подтверждение отправки.", uncertain=True)
        return {
            "status": "sent",
            "platform": platform,
            "chat_id": chat,
            "message_id": str(message_id),
        }
