"""Telegram personal assistant. One polling process; durable local journal."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from personal import VERSION
from personal.connectors import ConnectorError, GoogleCalendar, Messenger
from personal.engine import Engine, Outcome
from personal.store import Store
from personal.voice import VoiceError, VoiceTranscriber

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


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/healthz", "/readyz"):
            self.send_response(404); self.end_headers(); return
        ready = bool(HEALTH.get("ready"))
        body = json.dumps({"service": "personal-assistant", "version": VERSION, "ready": ready}).encode()
        self.send_response(200 if ready else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *_):
        pass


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
    def __init__(self, client, store, owner, token, engine, voice, calendar):
        self.client, self.store, self.owner, self.token = client, store, owner, token
        self.engine, self.voice, self.calendar = engine, voice, calendar
        self.stopping = asyncio.Event()
        self.wakeup = asyncio.Event()
        self.integration = {}
        self.username = ""
        self.installed_at = self.store.get_state("installed_at")
        if self.installed_at is None:
            self.installed_at = int(time.time())
            self.store.set_state("installed_at", self.installed_at)

    async def api(self, method, data=None, timeout=30):
        try:
            r = await self.client.post(f"https://api.telegram.org/bot{self.token}/{method}", json=data or {}, timeout=timeout)
            body = r.json()
            if not r.is_success or not body.get("ok"):
                # Never place the URL (which includes a token) or provider body in logs.
                raise ConnectorError(f"Telegram не выполнил действие (код {r.status_code}).", uncertain=method == "sendMessage" and r.status_code >= 500)
            return body.get("result")
        except (httpx.HTTPError, ValueError):
            raise ConnectorError("Telegram временно недоступен.", uncertain=method == "sendMessage")

    async def say(self, text, markup=None, chat_id=None):
        return await self.api("sendMessage", {"chat_id": chat_id or self.owner, "text": clean_text(text),
                              "reply_markup": markup or KEYBOARD, "disable_web_page_preview": True})

    async def initialize(self):
        me = await self.api("getMe")
        self.username = me.get("username", "")
        webhook = await self.api("getWebhookInfo")
        if webhook.get("url"):
            raise RuntimeError("Existing webhook is configured; polling startup refused")
        # Probe integrations without reading calendar event contents or sending messages.
        voice_result, calendar_result, ai_result = await asyncio.gather(
            self.voice.warmup(), self.calendar.probe(), self.engine.probe(), return_exceptions=True)
        self.integration = {
            "voice": voice_result if isinstance(voice_result, dict) else {"status": "unavailable"},
            "calendar": calendar_result if isinstance(calendar_result, dict) else {"status": "unavailable"},
            "ai": ai_result if isinstance(ai_result, dict) else {"status": "unavailable"},
            "max": {"status": "configured" if os.getenv("MAX_BOT_TOKEN") else "not_configured"},
        }
        # Log availability only; connector dictionaries may contain account IDs.
        LOG.info("integration_check %s", json.dumps({"bot_username": self.username,
            **{name: {"status": state.get("status", "unavailable")} for name, state in self.integration.items()}}, ensure_ascii=False))
        if self.integration["calendar"].get("error"):
            # Connector errors are static user-facing strings, never raw provider
            # bodies or credentials; they make reconnect failures diagnosable.
            LOG.warning("calendar_connection %s", self.integration["calendar"]["error"])
        commands = [{"command": "start", "description": "Главное меню"},
                    {"command": "calendar", "description": "Ближайшие события"},
                    {"command": "tasks", "description": "Личные задачи"},
                    {"command": "notes", "description": "Заметки и идеи"},
                    {"command": "history", "description": "История поручений"},
                    {"command": "settings", "description": "Настройки и подключения"}]
        await self.api("setMyCommands", {"commands": commands, "scope": {"type": "chat", "chat_id": self.owner}})
        await self.api("setChatMenuButton", {"chat_id": self.owner, "menu_button": {"type": "commands"}})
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
                         "limit": 30, "allowed_updates": ["message", "callback_query"]}, timeout=35)
                for update in updates:
                    uid = update["update_id"]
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
                try: await self.say(str(e))
                except ConnectorError: LOG.warning("error_notice_not_delivered")
            except Exception:
                # No exception bodies: HTTP/client exceptions can include credentials.
                self.store.set_command_status(uid, "unknown", "Не удалось подтвердить результат")
                LOG.error("command_interrupted update_id=%s", uid)
                try: await self.say("Не удалось подтвердить результат. Проверь «Историю»; автоматически повторять действие не буду.")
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
        if command in ("/start", "/help"):
            await self.say("Твой личный помощник\n\nЗапиши голосовое или напиши, что сделать.\n\n«Запиши завтра в 12 встречу с арендодателем»\n«Перенеси её на 15 часов»\n«Добавь задачу заказать форму»\n«Запомни идею для школы…»\n\nВыполненное отмечаю 👍. Если чего-то не хватает — уточню. Время — московское.")
            return "Открыто главное меню"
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
        outcome = await self.engine.run(update["update_id"], text)
        await self.present(outcome, m.get("message_id"))
        if outcome.kind == "error":
            # Keep failures as failures in the user-visible command journal.
            self.store.set_command_status(update["update_id"], "failed", outcome.text[:1000])
            return {"status": "failed", "detail": outcome.text}
        return outcome.text

    async def present(self, outcome, message_id=None):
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
        await self.say("⚙️ Настройки\n\nОтветы: " + ("тихий режим — отметка 👍" if quiet else "короткое подтверждение") + "\nВремя: Москва\nАвтоматические сводки: выключены\n\nЗадачи и заметки сохраняются в помощнике.",
          {"inline_keyboard": [[{"text": "Включить короткие ответы" if quiet else "Включить тихий режим", "callback_data": "quiet"}],
          [{"text": "Подключения", "callback_data": "connections"}, {"text": "Чаты", "callback_data": "chats"}],
          [{"text": "История поручений", "callback_data": "history"}]]})
        return "Просмотр настроек"

    async def chats_menu(self):
        targets = self.store.list_targets()
        rows = [f"• {clean_text(t['alias'], 80)} ({t['platform']})" for t in targets]
        await self.say("Подключённые чаты\n\n" + ("\n".join(rows) or "Пока нет.") + "\n\nДля Telegram добавь этого бота в нужную группу и напиши там от своего аккаунта:\n/bind Тренеры\n\nПосле этого здесь можно сказать: «Напиши в Тренеры…». Сообщение уйдёт от бота.\n\nMAX подключается отдельно через официальный токен бота.")

    async def callback(self, data):
        if data == "calendar": return await self.calendar_menu()
        if data == "history": return await self.history_menu()
        if data == "quiet":
            self.store.set_state("quiet", not self.store.get_state("quiet", True))
            return await self.settings_menu()
        if data == "chats": await self.chats_menu(); return "Просмотр чатов"
        if data == "connections":
            cal = await self.calendar.probe()
            self.integration["calendar"] = cal
            voice = self.integration.get("voice", {}).get("status", "unavailable")
            ai = self.integration.get("ai", {}).get("status", "unavailable")
            await self.say("Подключения\n\nTelegram: подключён\nГолос: " + ("на сервере" if voice in ("ready", "available", "connected") else "требует проверки") +
                "\nGoogle Calendar: " + ("подключён" if cal.get("status") in ("connected", "ready") else "нужно обновить доступ Google") +
                "\nИИ: " + ("подключён" if ai == "ready" else "требует проверки") +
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
    token = os.environ.get("AGENT_BOT_TOKEN", "")
    owner = int(os.environ.get("ADMIN_ID", "0"))
    if not token or owner <= 0:
        raise RuntimeError("AGENT_BOT_TOKEN and ADMIN_ID are required")
    data_path = Path(os.getenv("ASSISTANT_DATA_DIR", "/data"))
    if os.getenv("RAILWAY_PROJECT_ID") and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
        raise RuntimeError("A persistent Railway volume is required")
    store = Store(str(data_path / "assistant.sqlite3"))
    server = ThreadingHTTPServer(("0.0.0.0", int(os.getenv("PORT", "8080"))), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
        calendar = GoogleCalendar(client, os.getenv("GOOGLE_TOKEN_JSON", ""), os.getenv("GOOGLE_CALENDAR_ID", "primary"))
        messenger = Messenger(client, token, os.getenv("MAX_BOT_TOKEN", ""))
        voice = VoiceTranscriber(client, os.getenv("STT_MODEL_PATH", "/opt/voice-model"), os.getenv("OPENAI_API_KEY", ""))
        engine = Engine(client, store, calendar, messenger, os.getenv("ANTHROPIC_KEY", ""), os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"))
        bot = Bot(client, store, owner, token, engine, voice, calendar)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT): loop.add_signal_handler(sig, bot.stopping.set)
        await bot.initialize()
        polling, worker = asyncio.create_task(bot.poll()), asyncio.create_task(bot.worker())
        await bot.stopping.wait()
        HEALTH["ready"] = False
        polling.cancel()
        try: await asyncio.wait_for(asyncio.shield(worker), timeout=25)
        except (asyncio.TimeoutError, asyncio.CancelledError): worker.cancel()
        await asyncio.gather(polling, worker, return_exceptions=True)
    store.close(); server.shutdown()


if __name__ == "__main__":
    try: asyncio.run(main())
    except Exception as exc:
        LOG.error("startup_failed type=%s", type(exc).__name__)
        raise SystemExit(1)
