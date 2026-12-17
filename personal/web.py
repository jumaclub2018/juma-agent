"""Owner-only browser gateway; requests never send Telegram receipts.

HTTP requests only enqueue durable turns. Disconnecting a browser, stopping
polling, or closing the HTTP listener cannot silently retry or cancel a write.
The Engine remains the authority for tools and external effects. Owner-only
note routes also allow direct edits with optimistic version checks.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import time
import uuid
import wave
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlsplit

from aiohttp import web

from . import VERSION
from .voice import VoiceError
from .phone import valid_call_contact
from .live import LiveVoice
from .connectors import ConnectorError
from .store import NoteNotFoundError

LOG = logging.getLogger("personal.web")
COOKIE_NAME = "__Host-personal_session"
SESSION_SECONDS = 12 * 60 * 60
LOGIN_SECONDS = 5 * 60
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_JSON_BYTES = 64 * 1024
MAX_TEXT_CHARS = 12000
MAX_RECENT_JOBS = 200
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
TERMINAL = {"succeeded", "failed", "unknown"}
OWNER_SESSION = web.RequestKey("owner_session", dict)


def _digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def _uuid(value) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("Invalid identifier")
    parsed = uuid.UUID(value)
    if str(parsed) != value.lower() or parsed.int == 0:
        raise ValueError("Invalid identifier")
    return str(parsed)


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _error(status: int, code: str, message: str, **extra) -> web.Response:
    return web.json_response({"error": code, "message": message, **extra}, status=status)


class WebAssistant:
    """One Bot, one owner, one pending browser turn.

    ``mint_login_url()`` is synchronous and must only be called by the bot's
    already-authenticated owner command, or by this gateway's protected route.
    ``ready`` may read the host process's readiness flag. TLS terminates at the
    deployment proxy; cookies remain Secure regardless of the internal socket.
    """

    def __init__(self, bot, public_url: str, *, ready: Callable[[], bool] | None = None,
                 static_dir: str | Path = "/app/web", shutdown_grace: float = 5.0):
        self.bot = bot
        self.store = bot.store
        self.owner = bot.owner
        if isinstance(self.owner, bool) or not isinstance(self.owner, int) or self.owner <= 0:
            raise ValueError("A configured owner is required")
        parsed = urlsplit(public_url)
        # A fixed HTTPS origin prevents attacker-selected redirects and Origin
        # comparisons against a URL path. Local HTTP is only for local testing.
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}
                or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"})):
            raise ValueError("public_url must be a fixed HTTPS origin")
        self.public_url = f"{parsed.scheme}://{parsed.netloc}"
        self.origin = self.public_url
        self._ready_callback = ready
        self.static_dir = Path(static_dir)
        self.shutdown_grace = max(0.0, min(float(shutdown_grace), 15.0))
        self._login_tokens: dict[str, float] = {}
        self._sessions: dict[str, dict] = {}
        self._telegram_seen: dict[str, float] = {}
        self._turn_lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task] = {}
        self._pending_id: str | None = None
        self._speech_task: asyncio.Task | None = None
        self._voice_config_lock = asyncio.Lock()
        self._telegram_config_lock = asyncio.Lock()
        self._note_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._stopping = False
        self.live_voice = LiveVoice(self)
        self.app = web.Application(client_max_size=MAX_AUDIO_BYTES,
                                   middlewares=[self._security])
        self.app.add_routes([
            web.get("/", self._index),
            web.get("/app.js", self._script),
            web.get("/live.js", self._live_script),
            web.get("/api/live/ws", self._live_socket),
            web.get("/speech-player.js", self._speech_script),
            web.get("/voice-settings.js", self._voice_settings_script),
            web.get("/telegram-account.js", self._telegram_account_script),
            web.get("/app.css", self._stylesheet),
            web.get("/call", self._call_page),
            web.get("/call.js", self._call_script),
            web.get("/healthz", self._health),
            web.get("/readyz", self._health),
            web.get("/api/status", self._status),
            web.post("/api/login", self._login),
            web.post("/api/telegram", self._telegram_login),
            web.post("/api/browser-link", self._browser_link),
            web.post("/api/turn", self._text_turn),
            web.post("/api/voice", self._voice_turn),
            web.get("/api/turn/{turn_id}", self._get_turn),
            web.post("/api/confirm", self._confirm),
            web.post("/api/notes/{note_id}/update", self._note_update),
            web.post("/api/notes/{note_id}/birthdays", self._note_birthdays),
            web.post("/api/speech", self._speech),
            web.post("/api/voice-settings/voices", self._voice_choices),
            web.post("/api/voice-settings/configure", self._voice_configure),
            web.post("/api/voice-settings/disable", self._voice_disable),
            web.post("/api/telegram-account/{action}", self._telegram_account_action),
            web.post("/api/google/configure", self._google_configure),
            web.post("/api/google/start", self._google_start),
            web.get("/oauth/google/callback", self._google_callback),
        ])
        self._recover_jobs()

    def _ready(self) -> bool:
        if self._stopping:
            return False
        try:
            return bool(self._ready_callback() if self._ready_callback
                        else getattr(self.bot, "integration", {}))
        except Exception:
            return False

    async def start(self, host: str, port: int) -> None:
        if self._runner is not None:
            raise RuntimeError("Web gateway already started")
        self._stopping = False
        # No access log: login credentials, user text, IDs and cookies must never
        # appear in request logging, including malicious query strings.
        self._runner = web.AppRunner(self.app, access_log=None, shutdown_timeout=2,
                                     handler_cancellation=False)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host, port)
        await self._site.start()
        self.live_voice.start()

    async def stop(self) -> None:
        self._stopping = True
        await self.live_voice.stop()
        if self._runner is not None:
            try:
                await asyncio.wait_for(self._runner.cleanup(), timeout=6)
            except asyncio.TimeoutError:
                LOG.warning("web_listener_cleanup_timeout")
            self._runner = None
            self._site = None
        running = [task for task in self._tasks.values() if not task.done()]
        if running:
            # asyncio.wait deliberately does not cancel pending external actions.
            _, pending = await asyncio.wait(running, timeout=self.shutdown_grace)
            for turn_id, task in tuple(self._tasks.items()):
                if task in pending:
                    self._mark_unknown(turn_id, "Выполнение прервано остановкой сервиса. Проверь результат перед новым поручением.")
        self._login_tokens.clear()
        self._sessions.clear()
        self._telegram_seen.clear()

    def _expire_auth(self) -> None:
        now = time.time()
        self._login_tokens = {key: expiry for key, expiry in self._login_tokens.items() if expiry > now}
        self._sessions = {key: data for key, data in self._sessions.items() if data["expires"] > now}
        self._telegram_seen = {key: expiry for key, expiry in self._telegram_seen.items() if expiry > now}

    def mint_login_url(self) -> str:
        """Issue a five-minute, single-use bearer secret in the fragment only."""
        self._expire_auth()
        if len(self._login_tokens) >= 32:
            del self._login_tokens[next(iter(self._login_tokens))]
        token = secrets.token_urlsafe(32)
        self._login_tokens[_digest(token)] = time.time() + LOGIN_SECONDS
        return f"{self.public_url}/#login={token}"

    def _session(self, request: web.Request) -> dict | None:
        self._expire_auth()
        token = request.cookies.get(COOKIE_NAME, "")
        if not TOKEN_PATTERN.fullmatch(token):
            return None
        session = self._sessions.get(_digest(token))
        return session if session and session["owner"] == self.owner else None

    def _new_session(self) -> web.Response:
        self._expire_auth()
        if len(self._sessions) >= 32:
            del self._sessions[next(iter(self._sessions))]
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self._sessions[_digest(token)] = {"owner": self.owner, "csrf": csrf,
                                            "expires": time.time() + SESSION_SECONDS}
        response = web.json_response({"authenticated": True, "csrf_token": csrf,
                                      "expires_in": SESSION_SECONDS})
        response.set_cookie(COOKIE_NAME, token, max_age=SESSION_SECONDS, path="/",
                            secure=True, httponly=True, samesite="Strict")
        return response

    @web.middleware
    async def _security(self, request: web.Request, handler):
        try:
            if request.path.startswith("/api/"):
                bootstrap = request.path in {"/api/login", "/api/telegram"}
                if request.method not in {"GET", "HEAD", "OPTIONS"}:
                    if request.headers.get("Origin") != self.origin:
                        response = _error(403, "origin", "Открой помощника по его собственной ссылке.")
                        return self._headers(response)
                if not bootstrap:
                    session = self._session(request)
                    if session is None:
                        response = _error(401, "unauthorized", "Открой личную ссылку из своего Telegram.")
                        return self._headers(response)
                    request[OWNER_SESSION] = session
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        csrf = request.headers.get("X-CSRF-Token", "")
                        if not hmac.compare_digest(csrf.encode(), session["csrf"].encode()):
                            response = _error(403, "csrf", "Обнови страницу помощника и повтори запрос.")
                            return self._headers(response)
            response = await handler(request)
        except web.HTTPException as exc:
            response = _error(exc.status, "http_error", "Запрос не может быть обработан.")
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never log exception bodies, request URLs, headers, bodies or tokens.
            LOG.error("web_request_failed")
            response = _error(500, "internal", "Не удалось обработать запрос. Проверь состояние поручения перед повтором.")
        return self._headers(response)

    def _headers(self, response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; "
            f"connect-src 'self' {self.origin.replace('https://', 'wss://', 1).replace('http://', 'ws://', 1)}; img-src 'self' data:; media-src 'self' blob:; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org https://*.t.me"
        )
        return response

    async def _read_limited(self, request, limit):
        if request.content_length is not None and request.content_length > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)
        chunks, size = [], 0
        async for chunk in request.content.iter_chunked(16384):
            size += len(chunk)
            if size > limit:
                raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
            chunks.append(chunk)
        return b"".join(chunks)

    async def _json(self, request, required: set[str], optional: set[str] = frozenset()):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        raw = await self._read_limited(request, MAX_JSON_BYTES)
        try:
            data = json.loads(raw, object_pairs_hook=_json_object,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if not isinstance(data, dict) or not required <= data.keys() or data.keys() - (required | optional):
                raise ValueError()
        except (ValueError, UnicodeError, RecursionError):
            raise web.HTTPBadRequest() from None
        return data

    async def _login(self, request):
        data = await self._json(request, {"token"})
        token = data["token"]
        self._expire_auth()
        if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
            return _error(401, "login_expired", "Личная ссылка недействительна. Получи новую в Telegram.")
        expiry = self._login_tokens.pop(_digest(token), None)
        if expiry is None or expiry <= time.time():
            return _error(401, "login_expired", "Личная ссылка истекла или уже использована. Получи новую в Telegram.")
        return self._new_session()

    async def _telegram_login(self, request):
        data = await self._json(request, {"init_data"})
        raw = data["init_data"]
        try:
            if not isinstance(raw, str) or not raw or len(raw) > 16000:
                raise ValueError()
            pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True,
                              errors="strict", max_num_fields=40)
            fields = _json_object(pairs)
            received_hash = fields.pop("hash")
            if not re.fullmatch(r"[0-9a-f]{64}", received_hash):
                raise ValueError()
            if any(not re.fullmatch(r"[a-z_]+", key) or "\n" in value for key, value in fields.items()):
                raise ValueError()
            check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
            # Telegram's HMAC flow excludes only hash; an optional signature
            # remains part of the signed fields (the Ed25519 flow is different).
            secret = hmac.new(b"WebAppData", self.bot.token.encode(), hashlib.sha256).digest()
            expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, received_hash):
                raise ValueError()
            if not re.fullmatch(r"[0-9]{1,12}", fields["auth_date"]):
                raise ValueError()
            age = time.time() - int(fields["auth_date"])
            if not 0 <= age <= LOGIN_SECONDS:
                raise ValueError()
            user = json.loads(fields["user"], object_pairs_hook=_json_object)
            if not isinstance(user, dict) or type(user.get("id")) is not int or user.get("is_bot"):
                raise ValueError()
        except (ValueError, KeyError, TypeError, UnicodeError, AttributeError):
            return _error(401, "telegram_auth", "Не удалось проверить вход из Telegram. Открой помощника заново.")
        if user["id"] != self.owner:
            return _error(403, "owner_only", "Этот помощник доступен только владельцу.")
        self._expire_auth()
        if received_hash in self._telegram_seen:
            return _error(401, "telegram_replay", "Этот вход уже использован. Открой помощника заново.")
        if len(self._telegram_seen) >= 64:
            return _error(429, "auth_busy", "Подожди немного перед следующим входом.")
        self._telegram_seen[received_hash] = time.time() + LOGIN_SECONDS
        return self._new_session()

    async def _browser_link(self, request):
        return web.json_response({"url": self.mint_login_url(), "expires_in": LOGIN_SECONDS})

    async def _google_configure(self, request):
        data = await self._json(request, {"client_json"})
        oauth = getattr(self.bot, "google_oauth", None)
        if oauth is None:
            return _error(503, "google_setup", "Подключение Google пока не настроено.")
        if not isinstance(data["client_json"], dict):
            return _error(400, "google_config", "Нужен JSON файл веб-приложения Google OAuth.")
        try:
            result = oauth.configure(data["client_json"])
        except Exception:
            return _error(400, "google_config", "Не удалось проверить настройки веб-приложения Google OAuth.")
        # configure() may parse credentials, but its output must not echo them.
        return web.json_response({"ok": bool(result.get("ok", True)) if isinstance(result, dict) else True,
                                  "google_oauth": self._google_status()})

    async def _google_start(self, request):
        oauth = getattr(self.bot, "google_oauth", None)
        if oauth is None:
            return _error(503, "google_setup", "Подключение Google пока не настроено.")
        try:
            url = oauth.start()
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname != "accounts.google.com" or parsed.username or parsed.password:
                raise ValueError()
        except Exception:
            return _error(400, "google_setup", "Сначала настрой веб-приложение Google OAuth.")
        return web.json_response({"url": url})

    def _google_status(self):
        oauth = getattr(self.bot, "google_oauth", None)
        if oauth is None:
            return {"configured": False, "redirect_uri": f"{self.public_url}/oauth/google/callback"}
        try:
            value = oauth.status()
            return {"configured": bool(value.get("configured")),
                    "redirect_uri": f"{self.public_url}/oauth/google/callback"}
        except Exception:
            return {"configured": False, "redirect_uri": f"{self.public_url}/oauth/google/callback"}

    async def _google_callback(self, request):
        # The OAuth module verifies its own one-time, owner-issued state. A
        # cross-site OAuth redirect cannot rely on the SameSite=Strict cookie.
        oauth = getattr(self.bot, "google_oauth", None)
        connected = False
        if oauth is not None:
            try:
                if (any(len(request.query.getall(key, [])) > 1 for key in ("state", "code", "error"))
                        or any(len(request.query.get(key, "")) > 8192 for key in ("state", "code", "error"))):
                    raise ValueError()
                result = await oauth.complete(request.query.get("state", ""), request.query.get("code", ""),
                                              request.query.get("error", ""))
                connected = isinstance(result, dict) and result.get("ok") is True
            except Exception:
                pass
        # No upstream error text, authorization code, token or arbitrary redirect.
        response = web.Response(status=303)
        response.headers["Location"] = f"{self.public_url}/#google={'connected' if connected else 'error'}"
        return response

    async def _index(self, request):
        return self._static("index.html")

    async def _script(self, request):
        return self._static("app.js")

    async def _live_script(self, request):
        return self._static("live.js")

    async def _live_socket(self, request):
        return await self.live_voice.serve(request, request[OWNER_SESSION])

    async def _speech_script(self, request):
        return self._static("speech-player.js")

    async def _voice_settings_script(self, request):
        return self._static("voice-settings.js")

    async def _telegram_account_script(self, request):
        return self._static("telegram-account.js")

    async def _stylesheet(self, request):
        return self._static("app.css")

    async def _call_page(self, request):
        return self._static("call.html")

    async def _call_script(self, request):
        return self._static("call.js")

    def _static(self, filename):
        # Only fixed file names are reachable. No user-controlled path.
        path = self.static_dir / filename
        if not path.is_file():
            return _error(503, "app_unavailable", "Интерфейс помощника ещё готовится.")
        return web.FileResponse(path)

    async def _health(self, request):
        ready = self._ready()
        return web.json_response({"service": "personal-assistant", "version": VERSION, "ready": ready},
                                 status=200 if ready else 503)

    def _integration(self, name):
        value = getattr(self.bot, "integration", {}).get(name, {})
        return value if isinstance(value, dict) else {}

    def _voice_settings(self):
        speech = getattr(self.bot, "speech", None)
        if callable(getattr(speech, "config_status", None)):
            return speech.config_status()
        return {"provider": "piper", "status": self._integration("speech").get("status", "unavailable"),
                "voice_name": "Ирина", "gender": "female", "cloud": {"status": "not_configured"}}

    def _speech_provider(self, provider):
        # A cached pre-1.5 client omits provider and still means ElevenLabs.
        # Never route a key to another provider merely because UI defaults changed.
        if not isinstance(provider, str) or provider not in {"elevenlabs", "yandex_speechkit"}:
            return None
        speech = getattr(self.bot, "speech", None)
        if callable(getattr(speech, "get_provider", None)):
            return speech.get_provider(provider)
        return getattr(speech, "cloud" if provider == "elevenlabs" else "yandex", None)

    def _can_speak(self):
        speech = getattr(self.bot, "speech", None)
        if callable(getattr(speech, "can_speak", None)):
            return speech.can_speak()
        return bool(speech and self._integration("speech").get("status") == "ready")

    async def _voice_choices(self, request):
        from .cloud_speech import CloudSpeechError
        from .yandex_speech import YandexSpeechError
        data = await self._json(request, {"api_key"}, {"provider"})
        provider = data.get("provider", "elevenlabs")
        service = self._speech_provider(provider)
        if service is None:
            return _error(503, "voice_setup", "Настройка голоса пока недоступна.")
        try:
            choices = service.voices() if provider == "yandex_speechkit" else await service.inspect_key(data["api_key"])
            return web.json_response(choices)
        except (CloudSpeechError, YandexSpeechError) as exc:
            return _error(422, exc.code, str(exc))

    async def _voice_configure(self, request):
        from .cloud_speech import CloudSpeechError
        from .yandex_speech import YandexSpeechError
        data = await self._json(request, {"api_key", "voice_id"}, {"provider"})
        provider = data.get("provider", "elevenlabs")
        service = self._speech_provider(provider)
        if service is None:
            return _error(503, "voice_setup", "Настройка голоса пока недоступна.")
        if self._voice_config_lock.locked() or self._speech_task is not None and not self._speech_task.done():
            return _error(409, "voice_busy", "Дождись завершения текущего голосового ответа.")
        async with self._voice_config_lock:
            try:
                result = await service.configure(data["api_key"], data["voice_id"])
                speech = getattr(self.bot, "speech", None)
                if callable(getattr(speech, "select_provider", None)):
                    result = speech.select_provider(provider)
                self.bot.integration["speech"] = result
                preview = service.take_preview()
                payload = {"voice_settings": self._voice_settings()}
                if isinstance(preview, bytes) and len(preview) <= 512000:
                    self._validate_wav(preview)
                    payload["preview_wav_base64"] = base64.b64encode(preview).decode("ascii")
                return web.json_response(payload)
            except (CloudSpeechError, YandexSpeechError) as exc:
                return _error(422, exc.code, str(exc))

    async def _voice_disable(self, request):
        from .cloud_speech import CloudSpeechError
        from .yandex_speech import YandexSpeechError
        await self._json(request, set())
        speech = getattr(self.bot, "speech", None)
        if not callable(getattr(speech, "use_local", None)):
            return _error(503, "voice_setup", "Настройка голоса пока недоступна.")
        if self._voice_config_lock.locked() or self._speech_task is not None and not self._speech_task.done():
            return _error(409, "voice_busy", "Дождись завершения текущего голосового ответа.")
        async with self._voice_config_lock:
            try:
                self.bot.integration["speech"] = await speech.use_local()
                return web.json_response({"voice_settings": self._voice_settings()})
            except (CloudSpeechError, YandexSpeechError) as exc:
                return _error(422, exc.code, str(exc))

    def _telegram_account_status(self):
        account = getattr(self.bot, "telegram_account", None)
        status = account.status() if account is not None else {
            "status": "not_configured", "session_state": "not_configured",
            "app_configured": False, "connected": False, "directory_count": 0,
        }
        return {**status, "transport_enabled": self.store.get_state("telegram_transport") == "account"}

    async def _telegram_account_action(self, request):
        from .telegram_account import TelegramAccountError
        action = request.match_info["action"]
        fields = {"configure": {"api_id", "api_hash"}, "start": {"phone"},
                  "code": {"code"}, "password": {"password"}, "cancel": set(),
                  "connect": set(), "refresh": set(), "logout": set()}
        if action not in fields:
            raise web.HTTPNotFound()
        data = await self._json(request, fields[action])
        account = getattr(self.bot, "telegram_account", None)
        if account is None:
            return _error(503, "telegram_setup", "Подключение аккаунта пока недоступно.")
        if self._telegram_config_lock.locked():
            return _error(409, "telegram_busy", "Дождись завершения текущего шага подключения.")
        async with self._telegram_config_lock:
            try:
                if action == "configure":
                    result = await account.configure_app(data["api_id"], data["api_hash"])
                elif action == "start":
                    result = await account.start_login(data["phone"])
                elif action == "code":
                    result = await account.submit_code(data["code"])
                elif action == "password":
                    result = await account.submit_password(data["password"])
                elif action == "cancel":
                    result = await account.cancel_login()
                elif action == "connect":
                    result = await account.connect()
                    if result.get("connected"):
                        self.store.set_state("telegram_transport", "account")
                        result = await account.refresh_directory()
                elif action == "refresh":
                    result = await account.refresh_directory()
                else:
                    result = await account.logout()
                if result.get("connected"):
                    # Preserve this preference after disconnect/revocation/logout.
                    # A Telegram failure must never change the sender to a bot.
                    self.store.set_state("telegram_transport", "account")
                self.bot.integration["telegram_account"] = account.status()
                payload = self._telegram_account_status()
                for key in ("revoke_state", "revoked", "text"):
                    if key in result:
                        payload[key] = result[key]
                return web.json_response({"telegram_account": payload})
            except TelegramAccountError as exc:
                self.bot.integration["telegram_account"] = account.status()
                return _error(422, exc.reason, str(exc), telegram_account=self._telegram_account_status())

    def _students_status(self):
        service = getattr(self.bot.engine, "birthdays", None)
        if service is None:
            return None
        try:
            result = service.status()
            status = result.get("status", "unavailable") if isinstance(result, dict) else "unavailable"
        except Exception:
            status = "unavailable"
        if status not in {"ready", "configured", "connected", "unavailable", "not_configured"}:
            status = "unavailable"
        description = ("Даты рождения из базы клуба. Можно дополнить сохранённый список участников."
                       if status in {"ready", "connected"} else
                       "Подключение настроено. Даты проверяются при обновлении списка."
                       if status == "configured" else
                       "База учеников сейчас недоступна. Сохранённые списки остаются на месте."
                       if status == "unavailable" else "База учеников ещё не подключена.")
        return {"status": status, "label": "База JUMA", "description": description}

    async def _note_data(self, request, *, edit=False):
        required = {"request_id", "expected_revision"}
        if edit:
            required |= {"title", "body"}
        data = await self._json(request, required)
        try:
            data["request_id"] = _uuid(data["request_id"])
        except (ValueError, TypeError, AttributeError):
            raise web.HTTPBadRequest() from None
        note_id = request.match_info["note_id"]
        if (not re.fullmatch(r"[0-9a-f]{16}", note_id)
                or not isinstance(data["expected_revision"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", data["expected_revision"])):
            raise web.HTTPBadRequest()
        if edit and (not isinstance(data["title"], str) or not data["title"].strip()
                     or len(data["title"]) > 500 or "\x00" in data["title"]
                     or not isinstance(data["body"], str) or len(data["body"]) > 16000
                     or "\x00" in data["body"]):
            raise web.HTTPBadRequest()
        return note_id, data

    async def _note_update(self, request):
        note_id, data = await self._note_data(request, edit=True)
        key = "web:note-update:" + data["request_id"]
        args = {"note_id": note_id, **{k: v for k, v in data.items() if k != "request_id"}}
        async with self._note_lock:
            try:
                receipt = self.store.start_action(key, "web_note_update", args)
            except ValueError:
                return _error(409, "request_conflict", "Этот запрос уже использован для другого изменения.")
            if receipt["status"] == "succeeded":
                return web.json_response(receipt["result"])
            if receipt["status"] == "failed":
                saved = receipt.get("result") or {}
                return _error(saved.get("http_status", 409), saved.get("error", "note_changed"),
                              saved.get("message", "Обнови список и повтори изменение."))
            if receipt["status"] != "new":
                return _error(409, "note_pending", "Изменение уже начато. Обнови список, чтобы проверить результат.")
            note = self.store.get_note(note_id)
            if note is None:
                result = {"http_status": 404, "error": "note_missing", "message": "Заметка не найдена. Обнови список."}
            elif note.get("revision") != data["expected_revision"]:
                result = {"http_status": 409, "error": "note_changed",
                          "message": "Заметка уже изменилась. Твой текст сохранён в редакторе; обнови список перед новой правкой."}
            else:
                try:
                    updated = self.store.update_note(note_id, data["title"], data["body"], data["expected_revision"])
                except (ValueError, KeyError):
                    result = {"http_status": 409, "error": "note_changed", "message": "Заметка уже изменилась. Обнови список перед новой правкой."}
                else:
                    payload = {"note": updated}
                    self.store.finish_action(key, "succeeded", payload)
                    return web.json_response(payload)
            self.store.finish_action(key, "failed", result)
            return _error(result["http_status"], result["error"], result["message"])

    async def _note_birthdays(self, request):
        note_id, data = await self._note_data(request)
        service = getattr(self.bot.engine, "birthdays", None)
        if service is None:
            return _error(503, "students_unavailable", "База учеников ещё не подключена. Список сохранён без изменений.")
        try:
            result = await service.enrich_note(note_id, data["expected_revision"],
                                               "web:note-birthdays:" + data["request_id"])
            return web.json_response(result)
        except (KeyError, NoteNotFoundError):
            return _error(404, "note_missing", "Заметка не найдена. Обнови список.")
        except ValueError:
            return _error(409, "note_changed", "Заметка уже изменилась. Обнови список перед добавлением дат рождения.")
        except ConnectorError as exc:
            return _error(422, "birthday_lookup", str(exc)[:300])

    async def _status(self, request):
        targets = self.store.list_targets()
        telegram_count = sum(target.get("platform") == "telegram" for target in targets)
        max_count = sum(target.get("platform") == "max" for target in targets)
        business = {"status": "not_connected", "can_reply": False, "chat_count": 0}
        service = getattr(self.bot, "business", None)
        if service is not None:
            try:
                value = service.status()
                if isinstance(value, dict):
                    business = value
            except Exception:
                pass
        business_connected = business.get("status") == "connected"
        telegram_description = ("Доступны новые сообщения выбранных личных чатов. Отправка зависит от прав подключения."
                                if business_connected else "Работает бот и явно подключённые чаты. Личные переписки не подключены.")
        if callable(getattr(service, "diagnose", None)):
            try:
                diagnosis = service.diagnose()
                if isinstance(diagnosis.get("text"), str):
                    telegram_description = diagnosis["text"][:800]
            except Exception:
                pass
        telegram_verified = business.get("verification") != "unavailable"
        account = self._telegram_account_status()
        account_selected = account.get("transport_enabled")
        account_connected = bool(account.get("connected"))
        if account_selected:
            telegram_description = ("Аккаунт подключён. Называй адресата и текст — сообщения отправляются от твоего имени."
                                    if account_connected else "Вход в личный аккаунт нужно восстановить в настройках ниже.")
        personal_chats = []
        if business_connected and callable(getattr(service, "list_chats", None)):
            try:
                for chat in service.list_chats()[:200]:
                    if isinstance(chat, dict) and isinstance(chat.get("alias"), str):
                        personal_chats.append({"alias": chat["alias"][:200], "platform": "telegram", "kind": "personal"})
            except Exception:
                pass
        calendar_status = self._integration("calendar").get("status", "not_configured")
        calendar_connected = calendar_status == "connected"
        max_status = self._integration("max").get("status", "not_configured")
        web_status = getattr(getattr(self.bot.engine, "web", None), "status", "not_configured")
        if web_status not in {"ready", "configured", "unavailable", "not_configured"}:
            web_status = "unavailable"
        records = [self.store.get_state(self._state_key(key)) for key in reversed(self._job_index()[-10:])]
        pending = self.store.get_state(self._state_key(self._pending_id)) if self._pending_id else None
        return web.json_response({
            "authenticated": True, "csrf_token": request[OWNER_SESSION]["csrf"], "ready": self._ready(),
            "version": VERSION, "timezone": "Europe/Moscow",
            "connections": {
                "calendar": {"status": calendar_status, "label": "Google Календарь",
                             "description": "Личные события доступны." if calendar_connected else "Доступ к календарю нужно восстановить."},
                "telegram": {"status": ("connected" if account_connected else "unavailable") if account_selected else "unavailable" if business_connected and not telegram_verified else "connected" if business_connected else "bot_only", "label": "Telegram",
                             "description": telegram_description,
                             "connected_chats": account.get("directory_count", 0) if account_selected else telegram_count,
                             "personal_chats": account.get("directory_count", 0) if account_selected else max(0, int(business.get("chat_count", 0))),
                             "can_reply": account_connected if account_selected else bool(business_connected and telegram_verified and business.get("can_reply")),
                             "transport": "account" if account_selected else "business_bot",
                             "reason": business.get("reason", ""),
                             "connection_state": business.get("connection_state", ""),
                             "verification": business.get("verification", "not_checked"),
                             "discovery": business.get("discovery", "not_connected"),
                             "secretary_mode": self._integration("telegram_business").get("status", "not_checked"),
                             "history": "not_enabled" if account_selected else "new_messages_only" if business_connected else "not_available",
                             "automatic_replies": False},
                "max": {"status": max_status, "label": "MAX", "connected_chats": max_count,
                        "description": "Доступны подключённые чаты бота. Личные переписки аккаунта недоступны."
                        if max_status == "configured" else "Бот MAX не подключён. Доступа к личному аккаунту нет."},
                "web": {"status": web_status, "label": "Интернет",
                        "description": "Поиск и чтение публичных сайтов. Действия в аккаунтах пока не подключены."},
                **({"juma_students": self._students_status()} if getattr(self.bot.engine, "birthdays", None) is not None else {}),
            },
            "capabilities": {
                "voice_input": self._integration("voice").get("status") == "ready",
                "voice_output": self._can_speak(),
                "voice_name": self._voice_settings().get("voice_name"),
                "voice_gender": self._voice_settings().get("gender"),
                "ai": self._integration("ai").get("status") == "ready",
                "personal_telegram": account_connected if account_selected else business_connected, "full_telegram_history": False,
                "personal_max": False, "phone_control": False,
                "manual_call_links": True,
                "web_search": web_status == "ready",
            },
            "tasks": self.store.list_tasks(), "notes": self.store.find_notes(),
            "google_oauth": self._google_status(),
            "voice_settings": self._voice_settings(),
            "live_voice": self.live_voice.status(),
            "telegram_account": account,
            "chats": [{"alias": target.get("alias", ""), "platform": target.get("platform", ""), "kind": "bot"}
                      for target in targets if not str(target.get("chat_id", "")).startswith("business:")] + personal_chats,
            "pending_turn": self._public_job(pending) if pending else None,
            "recent_turns": [self._public_job(record) for record in records if isinstance(record, dict)],
        })

    @staticmethod
    def _state_key(turn_id):
        return f"web:job:{turn_id}"

    @staticmethod
    def _action_key(turn_id):
        return f"web:receipt:{turn_id}"

    def _job_index(self):
        value = self.store.get_state("web:jobs", [])
        return value[-MAX_RECENT_JOBS:] if isinstance(value, list) else []

    def _record_job(self, job):
        self.store.set_state(self._state_key(job["id"]), job)
        index = self._job_index()
        if job["id"] not in index:
            self.store.set_state("web:jobs", (index + [job["id"]])[-MAX_RECENT_JOBS:])

    @staticmethod
    def _public_job(job):
        return {key: job.get(key) for key in (
            "id", "turn_id", "conversation", "status", "phase", "transcript", "outcome", "created_at", "updated_at"
        )}

    def _recover_jobs(self):
        for turn_id in self._job_index():
            job = self.store.get_state(self._state_key(turn_id))
            if not isinstance(job, dict) or job.get("status") != "running":
                continue
            receipt = self.store.start_action(self._action_key(turn_id), "web_turn", job["receipt"])
            if receipt["status"] in TERMINAL and isinstance(receipt.get("result"), dict):
                self._record_job(receipt["result"])
            else:
                self._mark_unknown(turn_id, "Предыдущее выполнение прервано перезапуском. Проверь результат; поручение не повторялось.")

    def _mark_unknown(self, turn_id, text):
        try:
            job = self.store.get_state(self._state_key(turn_id))
            if not isinstance(job, dict) or job.get("status") != "running":
                return
            self._complete(job, "unknown", {"kind": "error", "text": text, "mutations": 0,
                                            "confirmation": None, "sources": []})
        except Exception:
            LOG.error("web_job_receipt_unavailable")

    def _complete(self, job, status, outcome):
        job = {**job, "status": status, "phase": "finished", "outcome": outcome, "updated_at": time.time()}
        # The atomic action record wins if a restart happens before state updates.
        self.store.finish_action(self._action_key(job["id"]), status, job)
        self._record_job(job)
        return job

    async def _text_turn(self, request):
        data = await self._json(request, {"turn_id", "conversation", "text"})
        text = data["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS or "\x00" in text:
            return _error(400, "text", "Поручение должно содержать от 1 до 12000 символов.")
        return await self._submit(data["turn_id"], data["conversation"], "text", text)

    @staticmethod
    def _validate_wav(audio):
        if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
            raise ValueError()
        try:
            with wave.open(io.BytesIO(audio), "rb") as reader:
                channels, rate, frames = reader.getnchannels(), reader.getframerate(), reader.getnframes()
                if (channels not in {1, 2} or reader.getsampwidth() != 2 or not 8000 <= rate <= 48000
                        or reader.getcomptype() != "NONE" or not 0 < frames <= rate * 180):
                    raise ValueError()
                if len(reader.readframes(frames)) != frames * channels * 2:
                    raise ValueError()
        except (wave.Error, EOFError):
            raise ValueError() from None

    async def _voice_turn(self, request):
        if request.content_type not in {"audio/wav", "audio/x-wav", "audio/wave"}:
            return _error(415, "audio_format", "Нужна запись в формате WAV PCM16.")
        audio = await self._read_limited(request, MAX_AUDIO_BYTES)
        try:
            self._validate_wav(audio)
        except ValueError:
            return _error(400, "audio_format", "Запись повреждена или длиннее трёх минут. Запиши поручение ещё раз.")
        return await self._submit(request.headers.get("X-Turn-Id"), request.headers.get("X-Conversation-Id"), "voice", audio)

    async def _confirm(self, request):
        data = await self._json(request, {"conversation", "token"}, {"turn_id"})
        token = data["token"]
        if not isinstance(token, str) or not 1 <= len(token) <= 200 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            return _error(400, "confirmation", "Подтверждение недействительно.")
        turn_id = data.get("turn_id") or str(uuid.uuid5(uuid.NAMESPACE_URL, f"personal-confirm:{data['conversation']}:{token}"))
        return await self._submit(turn_id, data["conversation"], "confirmation", token)

    async def _submit(self, turn_id, conversation, kind, payload):
        try:
            turn_id, conversation = _uuid(turn_id), _uuid(conversation)
        except (ValueError, AttributeError):
            return _error(400, "identifier", "Обнови страницу: идентификатор поручения повреждён.")
        receipt_args = {"conversation": conversation, "kind": kind, "payload_hash": _digest(payload)}
        async with self._turn_lock:
            prior = self.store.get_state(self._state_key(turn_id))
            if prior:
                if prior.get("receipt") != receipt_args:
                    return _error(409, "turn_conflict", "Этот номер поручения уже использован с другим содержимым.")
                if prior.get("status") == "running" and turn_id not in self._tasks:
                    self._mark_unknown(turn_id, "Предыдущее выполнение прервано. Проверь результат; поручение не повторялось.")
                    prior = self.store.get_state(self._state_key(turn_id))
                return web.json_response(self._public_job(prior), status=202 if prior["status"] == "running" else 200)
            if self._pending_id and self._pending_id in self._tasks:
                pending = self.store.get_state(self._state_key(self._pending_id))
                return _error(409, "busy", "Предыдущее поручение ещё выполняется.", pending_turn=self._public_job(pending))
            if not self._ready():
                return _error(503, "not_ready", "Помощник ещё готовится. Попробуй немного позже.")
            try:
                receipt = self.store.start_action(self._action_key(turn_id), "web_turn", receipt_args)
            except ValueError:
                return _error(409, "turn_conflict", "Этот номер поручения уже использован с другим содержимым.")
            if receipt["status"] != "new":
                result = receipt.get("result")
                if not isinstance(result, dict):
                    now = time.time()
                    result = {"id": turn_id, "turn_id": turn_id, "conversation": conversation,
                              "status": "running", "phase": "unconfirmed", "transcript": "", "outcome": None,
                              "created_at": now, "updated_at": now, "receipt": receipt_args}
                    self._record_job(result)
                    self._mark_unknown(turn_id, "Предыдущее выполнение не подтверждено. Поручение не повторялось.")
                    result = self.store.get_state(self._state_key(turn_id))
                else:
                    self._record_job(result)
                return web.json_response(self._public_job(result))
            now = time.time()
            job = {"id": turn_id, "turn_id": turn_id, "conversation": conversation, "status": "running",
                   "phase": "transcribing" if kind == "voice" else "processing",
                   "transcript": payload if kind in {"text", "live_text"} else "", "outcome": None,
                   "created_at": now, "updated_at": now, "receipt": receipt_args}
            self._record_job(job)  # Durable acknowledgement always precedes work.
            self._pending_id = turn_id
            task = asyncio.create_task(self._run_job(job, kind, payload), name="personal-web-turn")
            self._tasks[turn_id] = task
            return web.json_response(self._public_job(job), status=202)

    async def _get_turn(self, request):
        try:
            turn_id = _uuid(request.match_info["turn_id"])
        except ValueError:
            return _error(400, "identifier", "Неверный номер поручения.")
        job = self.store.get_state(self._state_key(turn_id))
        if not isinstance(job, dict):
            return _error(404, "turn_missing", "Поручение не найдено.")
        return web.json_response(self._public_job(job))

    @staticmethod
    def _outcome(value):
        data = asdict(value) if is_dataclass(value) else value if isinstance(value, dict) else vars(value)
        kind = data.get("kind")
        if kind not in {"done", "answer", "question", "error"} or not isinstance(data.get("text"), str):
            raise ValueError("Invalid engine outcome")
        sources = []
        for source in (data.get("sources") or [])[:10]:
            if not isinstance(source, dict):
                continue
            url, title = source.get("url"), source.get("title", "Источник")
            if not isinstance(url, str) or len(url) > 2048:
                continue
            try:
                parsed = urlsplit(url)
                if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
                    sources.append({"url": url, "title": str(title)[:200]})
            except ValueError:
                continue
        confirmation = data.get("confirmation")
        contacts = [item for value in (data.get("call_contacts") or [])[:3]
                    if (item := valid_call_contact(value)) is not None]
        return {"kind": kind, "text": data["text"][:MAX_TEXT_CHARS],
                "mutations": max(0, int(data.get("mutations", 0))),
                "confirmation": confirmation if isinstance(confirmation, str) and len(confirmation) <= 200 else None,
                "sources": sources, "call_contacts": contacts}

    async def _run_job(self, job, kind, payload):
        turn_id = job["id"]
        started = time.perf_counter()
        transcribed = started
        try:
            if self._stopping:
                self._mark_unknown(turn_id, "Сервис остановлен до начала выполнения. Поручение не повторялось.")
                return
            if kind == "voice":
                try:
                    payload = await self.bot.voice.transcribe(payload, "voice.wav")
                except VoiceError as exc:
                    self._complete(job, "failed", {"kind": "error", "text": str(exc)[:1000], "mutations": 0,
                                                    "confirmation": None, "sources": []})
                    return
                if not isinstance(payload, str) or not payload.strip() or len(payload) > MAX_TEXT_CHARS:
                    raise ValueError("Invalid transcription")
                if self._stopping:
                    self._mark_unknown(turn_id, "Сервис остановлен после распознавания. Действия по этому голосовому поручению не запускались.")
                    return
                job = {**job, "transcript": payload, "phase": "processing", "updated_at": time.time()}
                self._record_job(job)
                transcribed = time.perf_counter()
            scope = f"web:{job['conversation']}"
            if kind == "confirmation":
                result = await self.bot.engine.confirm_delete(payload, conversation=scope)
            elif kind == "live_text":
                # Only the authenticated live review bridge selects this kind.
                result = await self.bot.engine.run(f"{scope}:{turn_id}", payload, conversation=scope, reviewed_live=True)
            else:
                result = await self.bot.engine.run(f"{scope}:{turn_id}", payload, conversation=scope)
            outcome = self._outcome(result)
            self._complete(job, "failed" if outcome["kind"] == "error" else "succeeded", outcome)
            LOG.info("turn_timing channel=web input=%s stt_ms=%d engine_ms=%d total_ms=%d outcome=%s",
                     kind, round((transcribed - started) * 1000), round((time.perf_counter() - transcribed) * 1000),
                     round((time.perf_counter() - started) * 1000), outcome["kind"])
        except asyncio.CancelledError:
            self._mark_unknown(turn_id, "Выполнение прервано. Часть действий могла выполниться; проверь результат перед повтором.")
            raise
        except Exception:
            self._mark_unknown(turn_id, "Не удалось подтвердить результат поручения. Проверь календарь и историю перед новым поручением.")
            LOG.error("web_turn_unconfirmed")
        finally:
            self._tasks.pop(turn_id, None)
            if self._pending_id == turn_id:
                self._pending_id = None

    async def _speech(self, request):
        data = await self._json(request, {"text"})
        text = data["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > 800:
            return _error(400, "speech_text", "Голосовой ответ должен быть короче 800 символов.")
        speech = getattr(self.bot, "speech", None)
        if speech is None or not callable(getattr(speech, "synthesize_wav", None)):
            return _error(503, "speech_unavailable", "Озвучивание сейчас недоступно. Текст ответа сохранён.")
        if self._voice_config_lock.locked() or self._speech_task is not None and not self._speech_task.done():
            return _error(409, "speech_busy", "Предыдущий голосовой ответ ещё готовится.")
        self._speech_task = asyncio.create_task(speech.synthesize_wav(text), name="personal-web-speech")
        task = self._speech_task
        started = time.perf_counter()
        try:
            # A closed browser cannot release Piper's concurrency lock early.
            audio = await asyncio.shield(task)
            if not isinstance(audio, bytes) or len(audio) > MAX_AUDIO_BYTES:
                raise ValueError()
            self._validate_wav(audio)
            LOG.info("speech_timing channel=web elapsed_ms=%d", round((time.perf_counter() - started) * 1000))
            return web.Response(body=audio, content_type="audio/wav")
        except asyncio.CancelledError:
            # Consume a later exception without logging model input or secrets.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise
        except Exception:
            return _error(503, "speech_unavailable", "Не удалось озвучить ответ. Текст ответа сохранён.")


