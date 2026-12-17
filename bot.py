"""Telegram personal assistant. One polling process; durable local journal."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from personal import VERSION
from personal.connectors import ConnectorError, GoogleCalendar, Messenger
from personal.engine import Engine, Outcome
from personal.store import Store
from personal.voice import VoiceError, VoiceTranscriber
from personal.business import BusinessChats, RoutedMessenger, BUSINESS_UPDATES, available_alias
from personal.phone import call_page_url, valid_call_contact

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
LOG = logging.getLogger("personal")
TZ = ZoneInfo("Europe/Moscow")
KEYBOARD = {"keyboard": [[{"text": "📅 Календарь"}, {"text": "✅ Задачи"}],
                         [{"text": "📝 Заметки"}, {"text": "⚙️ Настройки"}]],
            "resize_keyboard": True, "is_persistent": True,
            "input_field_placeholder": "Напиши поручение или запиши голосовое"}
HEALTH = {"ready": False}


def owned(update, owner, bot_username=""):
    """Only owner private commands; explicit owner /bind is accepted in groups."""
    if not owner or not isinstance(update, dict): return False
    cb = update.get("callback_query")
    if cb:
        m = cb.get("message", {})
        return cb.get("from", {}).get("id") == owner and m.get("chat", {}).get("type") == "private" and m.get("chat", {}).get("id") == owner
    m = update.get("message", {})
    if m.get("from", {}).get("id") != owner: return False
    chat = m.get("chat", {})
    if chat.get("type") == "private": return chat.get("id") == owner
    if any(m.get(k) for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name")):
        return False
    parts = (m.get("text") or "").split(maxsplit=1)
    command, _, target = (parts[0] if parts else "").partition("@")
    addressed_here = not target or bool(bot_username) and target.casefold() == bot_username.casefold()
    return chat.get("type") in ("group", "supergroup") and command == "/bind" and addressed_here


def clean_text(value, limit=3500):
    return str(value or "").replace("\x00", "")[:limit]


class Bot:
    def __init__(self, client, store, owner, token, engine, voice, calendar, speech=None):
        self.client, self.store, self.owner, self.token = client, store, owner, token
        self.engine, self.voice, self.calendar = engine, voice, calendar
        self.speech = speech
        self.stopping = asyncio.Event()
        self.wakeup = asyncio.Event()
        self.integration = {}
        self.username = ""
        self.bot_id = 0
        self.web = None
        self.business = BusinessChats(store, owner, self.api)
        self.telegram_account = None
        self.installed_at = self.store.get_state("installed_at")
        if self.installed_at is None:
            self.installed_at = int(time.time())
            self.store.set_state("installed_at", self.installed_at)

    async def api(self, method, data=None, timeout=30):
        try:
            r = await self.client.post(f"https://api.telegram.org/bot{self.token}/{method}", json=data or {}, timeout=timeout)
            body = r.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid Telegram response")
            if not r.is_success or not body.get("ok"):
                # Never place the URL (which includes a token) or provider body in logs.
                status = body.get("error_code") if type(body.get("error_code")) is int else r.status_code
                error = ConnectorError(f"Telegram не выполнил действие (код {status}).", uncertain=method == "sendMessage" and (r.status_code >= 500 or status >= 500))
                description = str(body.get("description", "")).upper()
                known = ("BUSINESS_PEER_USAGE_MISSING", "BUSINESS_CONNECTION_INVALID", "BUSINESS_PEER_INVALID", "BOT_ACCESS_FORBIDDEN")
                error.telegram_code = next((code for code in known if code in description), "")
                if not error.telegram_code:
                    error.telegram_code = ("BUSINESS_CONNECTION_INVALID" if "BUSINESS CONNECTION NOT FOUND" in description else
                                           "CHAT_NOT_FOUND" if "CHAT NOT FOUND" in description else
                                           "RATE_LIMITED" if status == 429 else "FORBIDDEN" if status == 403 else "")
                raise error
            return body.get("result")
        except (httpx.HTTPError, ValueError):
            raise ConnectorError("Telegram временно недоступен.", uncertain=method == "sendMessage")

    async def say(self, text, markup=None, chat_id=None):
        return await self.api("sendMessage", {"chat_id": chat_id or self.owner, "text": clean_text(text),
                              "reply_markup": markup or KEYBOARD, "disable_web_page_preview": True})

    def voice_replies_enabled(self):
        status = self.integration.get("speech", {}).get("status", "ready")
        available = self.speech.can_speak() if callable(getattr(self.speech, "can_speak", None)) else status == "ready"
        return bool(self.speech and self.store.get_state("voice_replies", True) and available)

    async def initialize_account(self):
        account = self.telegram_account
        if account is None:
            return {"status": "not_configured"}
        try:
            result = await account.connect()
            if result.get("connected"):
                self.store.set_state("telegram_transport", "account")
                result = await account.refresh_directory()
            return result
        except ConnectorError:
            # The adapter exposes safe metadata and never requests a login code
            # during startup. A failed connection must not select another sender.
            return account.status()

    async def send_voice_reply(self, text):
        """Send one synthesized reply only to the owner; never retry audio sends.

        Delivery failures are handled by present(), independently of the already
        recorded result of the user's action.
        """
        started = time.perf_counter()
        audio = await self.speech.synthesize(text)
        LOG.info("speech_timing channel=telegram elapsed_ms=%d", round((time.perf_counter() - started) * 1000))
        if not isinstance(audio, bytes) or not audio or len(audio) > 20 * 1024 * 1024:
            raise ConnectorError("Не удалось подготовить голосовой ответ.")
        try:
            response = await self.client.post(
                f"https://api.telegram.org/bot{self.token}/sendVoice",
                data={"chat_id": str(self.owner), "reply_markup": json.dumps(KEYBOARD, ensure_ascii=False)},
                files={"voice": ("reply.ogg", audio, "audio/ogg")},
                timeout=httpx.Timeout(45, connect=10),
                follow_redirects=False,
            )
            body = response.json()
            if not response.is_success or not isinstance(body, dict) or not body.get("ok"):
                raise ConnectorError("Не удалось доставить голосовой ответ.")
            return body.get("result")
        except (httpx.HTTPError, ValueError):
            raise ConnectorError("Не удалось доставить голосовой ответ.") from None

    async def try_voice_reply(self, text):
        try:
            await self.send_voice_reply(text)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # No exception body: HTTP exceptions may include the bot token.
            LOG.warning("voice_reply_unavailable type=%s", type(exc).__name__)
            return False

    async def reply_text_fallback(self, text, markup=None):
        try:
            await self.say(text, markup)
        except ConnectorError:
            # A failed receipt is not a failed calendar/task/message action.
            LOG.warning("reply_notice_not_delivered")

    async def initialize(self):
        me = await self.api("getMe")
        self.username = me.get("username", "")
        self.bot_id = me.get("id", 0)
        business_enabled = me.get("can_connect_to_business") is True
        if not business_enabled:
            try:
                await self.api("setMySettings", {"can_connect_to_business": True})
                verified = await self.api("getMe")
                business_enabled = verified.get("can_connect_to_business") is True
            except ConnectorError:
                LOG.warning("secretary_mode_requires_setup")
        webhook = await self.api("getWebhookInfo")
        if webhook.get("url"):
            raise RuntimeError("Existing webhook is configured; polling startup refused")
        # Probe integrations without reading calendar event contents or sending messages.
        checks = [self.voice.warmup(), self.calendar.probe(), self.engine.probe()]
        if self.speech is not None:
            checks.append(self.speech.warmup())
        checks.append(self.initialize_account())
        results = await asyncio.gather(*checks, return_exceptions=True)
        voice_result, calendar_result, ai_result = results[:3]
        speech_result = results[3] if self.speech is not None else {"status": "not_configured"}
        account_result = results[-1]
        self.integration = {
            "voice": voice_result if isinstance(voice_result, dict) else {"status": "unavailable"},
            "calendar": calendar_result if isinstance(calendar_result, dict) else {"status": "unavailable"},
            "ai": ai_result if isinstance(ai_result, dict) else {"status": "unavailable"},
            "speech": speech_result if isinstance(speech_result, dict) else {"status": "unavailable"},
            "max": {"status": "configured" if os.getenv("MAX_BOT_TOKEN") else "not_configured"},
            "telegram_business": {"status": "ready" if business_enabled else "requires_botfather"},
            "telegram_account": account_result if isinstance(account_result, dict) else {"status": "unavailable"},
        }
        # A public, synthetic read checks the real server tools without sending
        # any owner data or taking an external action. Check once per release.
        if hasattr(self.engine, "web"):
            previous_web = self.store.get_state("web_probe", {})
            if previous_web.get("version") == VERSION and previous_web.get("status") in ("ready", "unavailable") and time.time() - previous_web.get("checked_at", 0) < 86400:
                self.engine.web.status = previous_web["status"]
                self.integration["web"] = {"status": previous_web["status"]}
            else:
                try:
                    result = await asyncio.wait_for(self.engine.web.search("Найди официальную страницу Example Domain на example.com через поиск, затем прочитай её и назови заголовок. Нужна только одна короткая фраза со ссылкой."), timeout=55)
                    self.integration["web"] = {"status": "ready" if result.get("sources") else "unavailable"}
                except Exception:
                    self.integration["web"] = {"status": "unavailable"}
                    self.engine.web.status = "unavailable"
                self.store.set_state("web_probe", {"version": VERSION, "checked_at": time.time(), **self.integration["web"]})
        if hasattr(self.engine, "set_capabilities"):
            self.engine.set_capabilities(self.integration)
        personal_status = await self.business.refresh_known_connection()
        LOG.info("telegram_connection_check status=%s chats=%d can_reply=%s", personal_status.get("status"),
                 int(personal_status.get("chat_count", 0)), bool(personal_status.get("can_reply")))
        # Log availability only; connector dictionaries may contain account IDs.
        LOG.info("integration_check %s", json.dumps({"bot_username": self.username,
            **{name: {"status": state.get("status", "unavailable")} for name, state in self.integration.items()}}, ensure_ascii=False))
        if self.integration["calendar"].get("error"):
            # Connector errors are static user-facing strings, never raw provider
            # bodies or credentials; they make reconnect failures diagnosable.
            LOG.warning("calendar_connection %s", self.integration["calendar"]["error"])
        commands = [{"command": "start", "description": "Главное меню"},
                    {"command": "web", "description": "Открыть разговор и подключения"},
                    {"command": "calendar", "description": "Ближайшие события"},
                    {"command": "tasks", "description": "Личные задачи"},
                    {"command": "notes", "description": "Заметки и идеи"},
                    {"command": "history", "description": "История поручений"},
                    {"command": "settings", "description": "Настройки и подключения"}]
        commands.append({"command": "contact", "description": "Выбрать адресата в Telegram"})
        await self.api("setMyCommands", {"commands": commands, "scope": {"type": "chat", "chat_id": self.owner}})
        menu_button = {"type": "web_app", "text": "Помощник", "web_app": {"url": self.web.public_url}} if self.web else {"type": "commands"}
        await self.api("setChatMenuButton", {"chat_id": self.owner, "menu_button": menu_button})
        interrupted = self.store.recover_interrupted()
        if interrupted:
            LOG.warning("interrupted_commands count=%s", len(interrupted))
            self.store.set_state("interrupted_notice", True)
        HEALTH["ready"] = True
        LOG.info("assistant_ready version=%s voice=%s", VERSION, self.integration["voice"].get("status"))

    async def poll(self):
        failures = 0
        while not self.stopping.is_set():
            try:
                updates = await self.api("getUpdates", {"offset": self.store.get_state("telegram_offset", 0), "timeout": 25,
                         "limit": 30, "allowed_updates": ["message", "edited_message", "callback_query", "my_chat_member", *BUSINESS_UPDATES]}, timeout=35)
                for update in updates:
                    uid = update["update_id"]
                    # Third-party chat messages are cached as tool data only.
                    # No chat message, including the owner's message elsewhere,
                    # is promoted to an assistant command.
                    await self.business.handle(update)
                    if owned(update, self.owner, self.username):
                        m = update.get("message", {})
                        # Do not execute old unhandled club commands on first migration.
                        fresh = not m or m.get("date", 0) >= self.installed_at
                        if fresh:
                            self.store.enqueue_update(update)
                            self.wakeup.set()
                    # Durable enqueue precedes acknowledgement to Telegram.
                    self.store.set_state("telegram_offset", uid + 1)
                failures = 0
            except ConnectorError:
                failures += 1
                if failures in (1, 5, 15): LOG.warning("telegram_poll_unavailable attempts=%s", failures)
                await asyncio.sleep(min(2 * failures, 20))

    async def worker(self):
        while not self.stopping.is_set():
            command = self.store.next_command()
            if not command:
                self.wakeup.clear()
                try: await asyncio.wait_for(self.wakeup.wait(), timeout=1)
                except asyncio.TimeoutError: pass
                continue
            uid = command["update_id"]
            try:
                detail = await self.handle(command["update"])
                if isinstance(detail, dict):
                    self.store.set_command_status(uid, detail.get("status", "failed"), clean_text(detail.get("detail"), 1000))
                else:
                    self.store.set_command_status(uid, "succeeded", clean_text(detail or "Обработано", 1000))
            except (ConnectorError, VoiceError) as e:
                self.store.set_command_status(uid, "unknown" if getattr(e, "uncertain", False) else "failed", clean_text(e, 500))
                original_message = command["update"].get("message", {})
                is_voice = bool(original_message.get("voice") or original_message.get("audio"))
                try: await self.present(Outcome("error", str(e)), as_voice=is_voice)
                except ConnectorError: LOG.warning("error_notice_not_delivered")
            except Exception:
                # No exception bodies: HTTP/client exceptions can include credentials.
                self.store.set_command_status(uid, "unknown", "Не удалось подтвердить результат")
                LOG.error("command_interrupted update_id=%s", uid)
                original_message = command["update"].get("message", {})
                is_voice = bool(original_message.get("voice") or original_message.get("audio"))
                try: await self.present(Outcome("error", "Не удалось подтвердить результат. Проверь «Историю»; автоматически повторять действие не буду."), as_voice=is_voice)
                except ConnectorError: pass

    async def handle(self, update):
        if not owned(update, self.owner, self.username): return "Неавторизованное сообщение пропущено"
        if self.store.get_state("interrupted_notice"):
            self.store.set_state("interrupted_notice", False)
            await self.say("После перезапуска осталось неподтверждённое поручение. Проверь историю: автоматически повторять его не буду.")
        cb = update.get("callback_query")
        if cb:
            try: await self.api("answerCallbackQuery", {"callback_query_id": cb["id"]})
            except ConnectorError: pass
            return await self.callback(cb.get("data", ""))
        m = update["message"]
        if m.get("users_shared"):
            result = self.business.accept_shared_users(m)
            await self.say(result["text"])
            return result["text"]
        if m.get("chat_shared"):
            shared = m["chat_shared"]
            if shared.get("request_id") != 7301: return "Неизвестный выбор группы"
            chat_id = shared.get("chat_id")
            if type(chat_id) is not int: return "Некорректный выбор группы"
            chat = await self.api("getChat", {"chat_id": chat_id})
            member = await self.api("getChatMember", {"chat_id": chat_id, "user_id": self.bot_id})
            if chat.get("type") not in ("group", "supergroup") or member.get("status") not in ("administrator", "member"):
                await self.say("Telegram ещё не дал боту доступ к выбранной группе. Добавь его в группу и выбери её снова.")
                return "Группа требует доступа"
            alias = clean_text(chat.get("title") or shared.get("title") or "Группа", 70)
            alias = available_alias(self.store, alias, str(chat_id), chat_id, chat.get("username", ""))
            self.store.bind_target(alias, "telegram", str(chat_id))
            await self.say(f"Группа «{alias}» подключена. Теперь можно попросить прочитать новые сообщения или написать в неё. Поручения принимаю только здесь или на экране помощника.")
            return "Подключена выбранная группа"
        text = (m.get("text") or "").strip()
        if any(m.get(k) for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name")):
            await self.say("Это пересланное сообщение. Напиши поручение своим сообщением и добавь нужный текст.")
            return "Нужно поручение для пересланного сообщения"
        if m["chat"]["type"] != "private":
            parts = text.split(maxsplit=1)
            alias = parts[1].strip() if len(parts) == 2 else ""
            if not alias:
                await self.say("Укажи название: /bind Тренеры", chat_id=m["chat"]["id"], markup={"remove_keyboard": True})
                return "Нужно имя чата"
            self.store.bind_target(alias[:80], "telegram", str(m["chat"]["id"]))
            await self.say(f"Чат подключён как «{alias[:80]}». Поручения принимаю в личном диалоге.", chat_id=m["chat"]["id"], markup={"remove_keyboard": True})
            return "Подключён чат"
        menu = {"📅 Календарь": "/calendar", "✅ Задачи": "/tasks", "📝 Заметки": "/notes", "⚙️ Настройки": "/settings"}
        text = menu.get(text, text)
        command = text.split(" ", 1)[0].split("@")[0]
        if text == "/start group":
            await self.select_group(); return "Выбор группы"
        if text == "/start contact" or command == "/contact":
            await self.select_contact(); return "Выбор адресата"
        if command in ("/start", "/help"):
            if self.web:
                await self.open_web()
                return "Открыт вход в помощника"
            voice_hint = "На голосовые отвечаю голосом." if self.voice_replies_enabled() else "На голосовые отвечаю текстом."
            await self.say("Твой личный помощник\n\nЗапиши голосовое или напиши, что сделать.\n\n«Запиши завтра в 12 встречу с арендодателем»\n«Перенеси её на 15 часов»\n«Добавь задачу заказать форму»\n«Запомни идею для школы…»\n\n" + voice_hint + " Текстовые поручения отмечаю 👍 в тихом режиме. Если чего-то не хватает — уточню. Время — московское.")
            return "Открыто главное меню"
        if command == "/web":
            await self.open_web(); return "Открыт вход в помощника"
        if command == "/calendar": return await self.calendar_menu()
        if command == "/tasks": return await self.tasks_menu()
        if command == "/notes": return await self.notes_menu()
        if command == "/settings": return await self.settings_menu()
        if command == "/history": return await self.history_menu()
        if command == "/cancel":
            self.store.set_state("pending_delete", None)
            self.store.set_state("pending_clarification", None)
            await self.say("Отменено."); return "Подтверждение отменено"
        if command == "/bind":
            await self.chats_menu(); return "Инструкция подключения чатов"
        if text.startswith("/"):
            await self.say("Открой меню или скажи поручение обычными словами."); return "Неизвестная команда"
        if m.get("voice") or m.get("audio"):
            meta = m.get("voice") or m.get("audio")
            if meta.get("duration", 0) > 180 or meta.get("file_size", 0) > 20 * 1024 * 1024:
                raise VoiceError("Пришли голосовое до трёх минут и 20 МБ.")
            file = await self.api("getFile", {"file_id": meta["file_id"]})
            path = file.get("file_path", "")
            if not path or path.startswith(("/", "http")) or ".." in path.split("/"):
                raise VoiceError("Не удалось получить голосовое из Telegram.")
            chunks, size = [], 0
            try:
                async with self.client.stream("GET", f"https://api.telegram.org/file/bot{self.token}/{path}", timeout=45) as r:
                    if r.status_code != 200: raise VoiceError("Не удалось скачать голосовое.")
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > 20 * 1024 * 1024: raise VoiceError("Голосовое слишком большое.")
                        chunks.append(chunk)
            except httpx.HTTPError:
                raise VoiceError("Telegram не передал голосовое. Попробуй ещё раз.")
            text = await self.voice.transcribe(b"".join(chunks), filename=Path(path).name)
        if not text:
            await self.say("Пока принимаю голосовые и текст. Напиши, что нужно сделать с этим файлом.")
            return "Нужно текстовое поручение"
        engine_started = time.perf_counter()
        outcome = await self.engine.run(update["update_id"], text)
        LOG.info("turn_timing channel=telegram engine_ms=%d outcome=%s", round((time.perf_counter() - engine_started) * 1000), outcome.kind)
        await self.present(outcome, m.get("message_id"), as_voice=bool(m.get("voice") or m.get("audio")))
        if outcome.kind == "error":
            # Keep failures as failures in the user-visible command journal.
            self.store.set_command_status(update["update_id"], "failed", outcome.text[:1000])
            return {"status": "failed", "detail": outcome.text}
        return outcome.text

    async def present(self, outcome, message_id=None, as_voice=False):
        contacts = [item for value in (getattr(outcome, "call_contacts", None) or [])[:3]
                    if (item := valid_call_contact(value)) is not None]
        if contacts:
            buttons = []
            if self.web:
                for contact in contacts:
                    link = call_page_url(self.web.public_url, contact)
                    if link:
                        buttons.append([{"text": "☎ Позвонить · " + contact["name"][:38], "url": link}])
            await self.reply_text_fallback(outcome.text, {"inline_keyboard": buttons} if buttons else None)
            if as_voice and self.voice_replies_enabled():
                await self.try_voice_reply("Нашла телефон. Номер и кнопку «Позвонить» отправила в чат." if buttons else "Нашла телефон. Номер отправила в чат.")
            return
        wants_voice = bool(as_voice and self.store.get_state("voice_replies", True))
        if wants_voice:
            text = outcome.text or "Готово."
            if outcome.confirmation:
                markup = {"inline_keyboard": [[{"text": "Удалить событие", "callback_data": "delete:" + outcome.confirmation}, {"text": "Оставить", "callback_data": "cancel"}]]}
                await self.reply_text_fallback(text, markup)
                if self.voice_replies_enabled():
                    await self.try_voice_reply("Для удаления события нужно твоё подтверждение. Нажми нужную кнопку под сообщением.")
                return
            if len(text) > 600 or "https://" in text or "http://" in text:
                await self.reply_text_fallback(text)
                if self.voice_replies_enabled():
                    brief = {
                        "error": "Не удалось завершить поручение. Подробности написал в сообщении.",
                        "question": "Нужно уточнение. Вопрос написал в сообщении.",
                        "done": "Готово. Подробности написал в сообщении.",
                    }.get(outcome.kind, "Подготовил ответ. Подробности написал в сообщении, чтобы тебе было удобно их посмотреть.")
                    await self.try_voice_reply(brief)
                return
            if self.voice_replies_enabled() and await self.try_voice_reply(text):
                return
            await self.reply_text_fallback(text)
            return
        if outcome.confirmation:
            await self.say(outcome.text, {"inline_keyboard": [[{"text": "Удалить событие", "callback_data": "delete:" + outcome.confirmation}, {"text": "Оставить", "callback_data": "cancel"}]]})
        elif outcome.kind == "done" and self.store.get_state("quiet", True) and message_id:
            try: await self.api("setMessageReaction", {"chat_id": self.owner, "message_id": message_id, "reaction": [{"type": "emoji", "emoji": "👍"}]})
            except ConnectorError: await self.say("Готово.")
        else:
            await self.say(outcome.text or "Готово.")

    async def calendar_menu(self):
        today = datetime.now(TZ).date()
        data = await self.calendar.list_events(today.isoformat(), (today + timedelta(days=6)).isoformat())
        rows = []
        for e in data.get("events", [])[:20]:
            start = str(e.get("start", ""))
            try:
                when = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(TZ).strftime("%d.%m · %H:%M") if "T" in start else datetime.strptime(start, "%Y-%m-%d").strftime("%d.%m · весь день")
            except ValueError: when = start[:16]
            rows.append(f"{when} — {clean_text(e.get('title'), 120)}")
        await self.say("📅 Ближайшие 7 дней\n\n" + ("\n".join(rows) or "Событий пока нет.") + "\n\nЧтобы добавить или перенести встречу, скажи об этом голосом.",
            {"inline_keyboard": [[{"text": "Открыть Google Calendar", "url": "https://calendar.google.com/calendar/u/0/r"}], [{"text": "Обновить", "callback_data": "calendar"}]]})
        return "Просмотр календаря"

    async def tasks_menu(self):
        tasks = self.store.list_tasks()
        rows, buttons = [], []
        for t in tasks[:15]:
            title = clean_text(t["title"], 100)
            rows.append(f"• {title}" + (f" · {t['due']}" if t.get("due") else ""))
            buttons.append([{"text": "✓ " + title[:35], "callback_data": "taskdone:" + t["id"]}])
        buttons.append([{"text": "Добавить задачу", "callback_data": "taskadd"}])
        await self.say("✅ Личные задачи\n\n" + ("\n".join(rows) or "Всё выполнено.") + "\n\nНажми ✓, чтобы отметить выполненную.", {"inline_keyboard": buttons})
        return "Просмотр задач"

    async def notes_menu(self):
        notes = self.store.find_notes()
        rows = [f"• {clean_text(n['title'], 100)}\n{clean_text(n['body'], 220)}" for n in notes[:8]]
        await self.say("📝 Заметки и идеи\n\n" + ("\n\n".join(rows) or "Пока пусто. Скажи: «Запомни…».") + "\n\nЧтобы найти старую заметку, спроси о ней обычными словами.", {"inline_keyboard": [[{"text": "Добавить заметку", "callback_data": "noteadd"}]]})
        return "Просмотр заметок"

    async def history_menu(self):
        labels = {"succeeded": "✓", "failed": "⚠", "unknown": "?", "processing": "…", "queued": "…"}
        rows = [f"{labels.get(c['status'], '?')} {clean_text(c.get('detail') or c['status'], 270)}" for c in self.store.recent_commands(8)]
        await self.say("История поручений\n\n" + ("\n\n".join(rows) or "Поручений пока нет."))
        return "Просмотр истории"

    async def settings_menu(self):
        quiet = self.store.get_state("quiet", True)
        voice_replies = self.store.get_state("voice_replies", True)
        speech = self.speech.config_status() if callable(getattr(self.speech, "config_status", None)) else {}
        voice_name = clean_text(speech.get("voice_name") or "Ирина", 100)
        await self.say("⚙️ Настройки\n\nТекстовые ответы: " + ("тихий режим — отметка 👍" if quiet else "короткое подтверждение") + "\nГолосовые ответы: " + ("включены" if voice_replies else "выключены") + "\nГолос: " + voice_name + ", женский\nВремя: Москва\nАвтоматические сводки: выключены\n\nЗадачи и заметки сохраняются в помощнике.",
          {"inline_keyboard": [[{"text": "Включить короткие ответы" if quiet else "Включить тихий режим", "callback_data": "quiet"}],
          [{"text": "Голосовые ответы: включены 🎙" if voice_replies else "Голосовые ответы: выключены", "callback_data": "voice_replies"}],
          [{"text": "Подключения", "callback_data": "connections"}, {"text": "Чаты", "callback_data": "chats"}],
          [{"text": "История поручений", "callback_data": "history"}]]})
        return "Просмотр настроек"

    async def chats_menu(self):
        if self.telegram_account is not None:
            account = self.telegram_account.status()
            text = ("Твой Telegram подключён. В каталоге " + str(account.get("directory_count", 0)) + " диалогов.\n\n"
                    "Скажи, кому написать и что передать. Отправлю от твоего имени. Если имена совпадут, уточню адресата."
                    if account.get("connected") else
                    "Чтобы писать людям и в группы от твоего имени, нужен один вход в личный аккаунт. "
                    "Открой «Подключения → Мой аккаунт Telegram». Выбирать каждый чат отдельно не нужно.")
            markup = {"inline_keyboard": [[{"text": "Подключения", "web_app": {"url": self.web.public_url}}]]} if self.web else None
            await self.say(text, markup)
            return "Просмотр подключения Telegram"
        await self.business.refresh_known_connection()
        targets = self.store.list_targets()
        rows = [f"• {clean_text(t['alias'], 80)} ({t['platform']})" for t in targets]
        personal = self.business.status()
        setup = "\nСначала в @BotFather включи для этого бота Secretary Mode — возможность подключать его к аккаунтам.\n" if self.integration.get("telegram_business", {}).get("status") == "requires_botfather" else ""
        await self.say("Разрешённые чаты: " + str(len(targets)) + "\n\n" + ("\n".join(rows) or "Пока нет.") +
            "\n\nЛичные диалоги Telegram: " + ("аккаунт подключён" if personal["status"] == "connected" else "нужно подключить аккаунт") +
            setup +
            "\nВ настройках Telegram найди подключение чат-бота к аккаунту (режим секретаря / Telegram для бизнеса). Выбери @" + (self.username or "jumaagent_bot") +
            " и нужные личные чаты. Появятся новые сообщения после подключения; прежняя история не загружается. Автоответы выключены. Текст выбранных сообщений обрабатывается ИИ, когда ты просишь разобрать переписку." +
            "\n\nЕсли аккаунт уже подключён, но нужного человека нет в списке, нажми «Выбрать человека». Выбор сообщает, кому писать; права и доступность отправки Telegram проверяет отдельно." +
            "\n\nДля группы нажми «Подключить группу». В группу помощник пишет от имени бота." +
            "\n\nMAX: требуется отдельное подключение бота. Доступ ко всему личному аккаунту MAX не настроен.",
            {"inline_keyboard": [[{"text": "Выбрать человека", "callback_data": "contact"}],
                                 [{"text": "Подключить группу", "callback_data": "group"}]]})

    async def open_web(self):
        if not self.web:
            await self.say("Экран разговора ещё не настроен."); return
        await self.say("Твой помощник\n\nОткрой экран разговора: один раз нажми «Начать разговор», дальше отвечай вслух. Там же — подключения, задачи и заметки.\n\nДля отдельного входа в Safari используй вторую кнопку. Ссылка личная, действует 5 минут и только один раз.",
            {"inline_keyboard": [[{"text": "Открыть помощника", "web_app": {"url": self.web.public_url}}],
                                 [{"text": "Войти через браузер", "url": self.web.mint_login_url()}]]})

    async def select_group(self):
        rights = {name: False for name in ("is_anonymous", "can_delete_messages", "can_manage_video_chats", "can_restrict_members",
                   "can_promote_members", "can_change_info", "can_invite_users", "can_post_stories", "can_edit_stories", "can_delete_stories")}
        rights["can_manage_chat"] = True
        await self.say("Выбери группу, к которой хочешь дать помощнику доступ. Он сможет читать новые сообщения; отправлять будет только по твоему поручению. Текст сообщений обрабатывается ИИ, когда ты просишь разобрать переписку.",
            {"keyboard": [[{"text": "Выбрать группу", "request_chat": {"request_id": 7301, "chat_is_channel": False,
              "request_title": True, "user_administrator_rights": rights, "bot_administrator_rights": rights}}]],
             "resize_keyboard": True, "one_time_keyboard": True})

    async def select_contact(self):
        await self.business.refresh_known_connection()
        await self.say("Выбери человека в Telegram. Я запомню, кому адресовать твоё поручение. После выбора напиши сообщение заново; ничего автоматически отправлять не буду. Для отправки от твоего имени нужен подключённый личный Telegram и разрешённый диалог.",
                       self.business.contact_picker())

    async def callback(self, data):
        if data == "calendar": return await self.calendar_menu()
        if data == "history": return await self.history_menu()
        if data == "quiet":
            self.store.set_state("quiet", not self.store.get_state("quiet", True))
            return await self.settings_menu()
        if data == "voice_replies":
            self.store.set_state("voice_replies", not self.store.get_state("voice_replies", True))
            return await self.settings_menu()
        if data == "chats": await self.chats_menu(); return "Просмотр чатов"
        if data == "contact": await self.select_contact(); return "Выбор адресата"
        if data == "group": await self.select_group(); return "Выбор группы"
        if data == "connections":
            cal = await self.calendar.probe()
            self.integration["calendar"] = cal
            if hasattr(self.engine, "set_capabilities"):
                self.engine.set_capabilities(self.integration)
            voice = self.integration.get("voice", {}).get("status", "unavailable")
            ai = self.integration.get("ai", {}).get("status", "unavailable")
            speech_settings = self.speech.config_status() if callable(getattr(self.speech, "config_status", None)) else self.integration.get("speech", {})
            speech = speech_settings.get("status", "unavailable")
            targets = self.store.list_targets()
            account = self.telegram_account.status() if self.telegram_account is not None else {}
            if self.store.get_state("telegram_transport") == "account":
                telegram = ("подключён, " + str(account.get("directory_count", 0)) + " диалогов"
                            if account.get("connected") else "нужно восстановить вход")
            else:
                telegram = "нужен вход в аккаунт; дополнительный доступ через бота " + ("есть" if self.business.status()["status"] == "connected" else "не подключён")
            await self.say("Подключения\n\nTelegram-бот: работает" +
                "\nЛичный Telegram: " + telegram +
                "\nРаспознавание речи: " + ("готово" if voice in ("ready", "available", "connected") else "требует проверки") +
                "\nGoogle Calendar: " + ("подключён" if cal.get("status") in ("connected", "ready") else "нужно обновить доступ Google") +
                "\nИИ: " + ("подключён" if ai == "ready" else "требует проверки") +
                "\nГолосовые ответы: " + ("готовы" if speech == "ready" else "настроены, доступ проверится при первом ответе" if speech == "configured" else "требуют проверки") +
                "\nЭкран разговора: " + ("доступен по /web" if self.web else "не настроен") +
                "\nMAX: " + ("токен настроен" if os.getenv("MAX_BOT_TOKEN") else "ещё не подключён"))
            return "Проверка подключений"
        if data in ("taskadd", "noteadd"):
            await self.say("Скажи или напиши: «Добавь задачу…»" if data == "taskadd" else "Скажи или напиши: «Запомни…»")
            return "Ввод новой записи"
        if data.startswith("taskdone:"):
            result = self.store.complete_task(data.partition(":")[2])
            if result.get("ok") is False: raise ConnectorError("Эта задача не найдена.")
            await self.tasks_menu(); return "Задача выполнена"
        if data.startswith("delete:"):
            outcome = await self.engine.confirm_delete(data.partition(":")[2]); await self.present(outcome)
            if outcome.kind == "error":
                return {"status": "failed", "detail": outcome.text}
            return outcome.text
        if data == "cancel":
            self.store.set_state("pending_delete", None); await self.say("Оставил событие.")
            return "Удаление отменено"
        await self.say("Кнопка устарела. Открой главное меню.")
        return "Устаревшая кнопка"


async def main():
    from personal.speech import SpeechSynthesizer
    from personal.cloud_speech import CloudSpeech
    from personal.yandex_speech import YandexSpeech
    from personal.speech_router import SpeechRouter
    from personal.telegram_account import TelegramAccount
    from personal.web import WebAssistant
    from personal.google_oauth import GoogleOAuth
    from personal.notes_bootstrap import import_working_note
    from personal.note_maintenance import maintain_working_note

    token = os.environ.get("AGENT_BOT_TOKEN", "")
    owner = int(os.environ.get("ADMIN_ID", "0"))
    if not token or owner <= 0:
        raise RuntimeError("AGENT_BOT_TOKEN and ADMIN_ID are required")
    data_path = Path(os.getenv("ASSISTANT_DATA_DIR", "/data"))
    if os.getenv("RAILWAY_PROJECT_ID") and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
        raise RuntimeError("A persistent Railway volume is required")
    store = Store(str(data_path / "assistant.sqlite3"))
    async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
        stored_google = store.get_state("google_calendar_credentials")
        calendar = GoogleCalendar(client, json.dumps(stored_google) if stored_google else os.getenv("GOOGLE_TOKEN_JSON", ""), os.getenv("GOOGLE_CALENDAR_ID", "primary"))
        messenger = Messenger(client, token, os.getenv("MAX_BOT_TOKEN", ""))
        voice = VoiceTranscriber(client, os.getenv("STT_MODEL_PATH", "/opt/voice-model"), os.getenv("OPENAI_API_KEY", ""))
        local_speech = SpeechSynthesizer(model_path=os.getenv("TTS_MODEL_PATH", "/opt/tts/ru_RU-irina-medium.onnx"))
        speech = SpeechRouter(local_speech, CloudSpeech(client, store), YandexSpeech(client, store), store=store)
        account = TelegramAccount(data_path / "telegram_account.json", owner)
        engine = Engine(client, store, calendar, messenger, os.getenv("ANTHROPIC_KEY", ""), os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"))
        bot = Bot(client, store, owner, token, engine, voice, calendar, speech=speech)
        bot.telegram_account = account
        engine.business = bot.business
        engine.telegram_account = account
        engine.messenger = RoutedMessenger(messenger, bot.business, account)
        public_url = os.getenv("ASSISTANT_PUBLIC_URL", "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN", "web-production-3f358.up.railway.app")).rstrip("/")
        bot.google_oauth = GoogleOAuth(bot, public_url)
        web = WebAssistant(bot, public_url, ready=lambda: HEALTH["ready"])
        bot.web = web
        await web.start("0.0.0.0", int(os.getenv("PORT", "8080")))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT): loop.add_signal_handler(sig, bot.stopping.set)
        await bot.initialize()
        imported = await import_working_note(store, engine.birthdays, os.getenv("ASSISTANT_NOTE_IMPORT_JSON", ""))
        if imported["status"] != "not_requested":
            LOG.info("working_note_import %s", json.dumps(imported, ensure_ascii=True))
        maintained = await maintain_working_note(store, engine.birthdays, os.getenv("ASSISTANT_NOTE_MAINTENANCE_JSON", ""))
        if maintained["status"] != "not_requested":
            LOG.info("working_note_maintenance %s", json.dumps(maintained, ensure_ascii=True))
        polling, worker = asyncio.create_task(bot.poll()), asyncio.create_task(bot.worker())
        await bot.stopping.wait()
        HEALTH["ready"] = False
        polling.cancel()
        try: await asyncio.wait_for(asyncio.shield(worker), timeout=25)
        except (asyncio.TimeoutError, asyncio.CancelledError): worker.cancel()
        await asyncio.gather(polling, worker, return_exceptions=True)
        await web.stop()
        await account.close()
    store.close()


if __name__ == "__main__":
    try: asyncio.run(main())
    except Exception as exc:
        LOG.error("startup_failed type=%s", type(exc).__name__)
        raise SystemExit(1)

