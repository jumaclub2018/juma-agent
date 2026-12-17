import asyncio
import hashlib
import hmac
import io
import json
import tempfile
import time
import types
import unittest
import uuid
import wave
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp.test_utils import TestClient, TestServer

from personal.engine import Outcome
from personal.business import BusinessChats
from personal.connectors import ConnectorError
from personal.store import Store
from personal.web import COOKIE_NAME, MAX_AUDIO_BYTES, WebAssistant


OWNER = 123456
ORIGIN = "https://assistant.example"
BOT_TOKEN = "123:synthetic-bot-token"


def wav_bytes():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\0\0" * 1600)
    return buffer.getvalue()


def telegram_data(owner=OWNER, date=None, **extra):
    fields = {"auth_date": str(int(time.time()) if date is None else date),
              "query_id": str(uuid.uuid4()), "user": json.dumps({"id": owner, "first_name": "Владелец"}), **extra}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        for name, content in (("index.html", "<!doctype html><title>Помощник</title>"),
                              ("app.js", "'use strict';"), ("speech-player.js", "'use strict';"),
                              ("voice-settings.js", "'use strict';"), ("telegram-account.js", "'use strict';"),
                              ("app.css", "body{color:black}")):
            (self.path / name).write_text(content)
        self.store = Store(self.path / "personal.sqlite3")
        self.engine = types.SimpleNamespace(
            run=AsyncMock(return_value=Outcome("done", "Записал.", 1)),
            confirm_delete=AsyncMock(return_value=Outcome("done", "Удалено.", 1)),
        )
        self.bot = types.SimpleNamespace(
            owner=OWNER, token=BOT_TOKEN, store=self.store, engine=self.engine,
            voice=types.SimpleNamespace(transcribe=AsyncMock(return_value="Запиши задачу купить хлеб")),
            speech=types.SimpleNamespace(synthesize_wav=AsyncMock(return_value=wav_bytes())),
            api=AsyncMock(),
            integration={"voice": {"status": "ready"}, "speech": {"status": "ready"},
                         "ai": {"status": "ready"}, "calendar": {"status": "unavailable", "calendar_id": "private-account-id"},
                         "max": {"status": "not_configured"}},
        )
        self.gateway = WebAssistant(self.bot, ORIGIN, ready=lambda: True, static_dir=self.path, shutdown_grace=0.01)
        server = TestServer(self.gateway.app)
        await server.start_server(access_log=None)
        self.client = TestClient(server)
        await self.client.start_server()
        self.auth = {}

    async def asyncTearDown(self):
        await self.gateway.stop()
        await self.client.close()
        self.store.close()
        self.tmp.cleanup()

    async def login(self):
        link = self.gateway.mint_login_url()
        token = parse_qs(urlsplit(link).fragment)["login"][0]
        response = await self.client.post("/api/login", json={"token": token}, headers={"Origin": ORIGIN})
        self.assertEqual(response.status, 200)
        data = await response.json()
        cookie = response.cookies[COOKIE_NAME]
        self.auth = {"Origin": ORIGIN, "Cookie": f"{COOKIE_NAME}={cookie.value}", "X-CSRF-Token": data["csrf_token"]}
        return link, token, response

    async def post_turn(self, text="Запиши задачу купить хлеб", turn_id=None, conversation=None):
        return await self.client.post("/api/turn", json={"turn_id": turn_id or str(uuid.uuid4()),
                                      "conversation": conversation or str(uuid.uuid4()), "text": text}, headers=self.auth)

    async def wait_result(self, turn_id):
        async def poll():
            for _ in range(100):
                response = await self.client.get(f"/api/turn/{turn_id}", headers=self.auth)
                data = await response.json()
                if data.get("status") != "running":
                    return data
                await asyncio.sleep(0.005)
            self.fail("Turn did not finish")
        return await asyncio.wait_for(poll(), 2)

    async def test_public_shell_health_and_private_data_denied(self):
        self.store.add_note("Секрет", "Личное содержание", "note-key")
        for path in ("/", "/app.js", "/speech-player.js", "/voice-settings.js", "/app.css", "/healthz"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
        for path in ("/api/status", "/api/turn/" + str(uuid.uuid4())):
            response = await self.client.get(path)
            self.assertEqual(response.status, 401)
            self.assertNotIn("Личное", await response.text())
        for path in ("/api/turn", "/api/voice", "/api/speech", "/api/confirm", "/api/browser-link", "/api/google/start",
                     "/api/voice-settings/voices", "/api/voice-settings/configure", "/api/voice-settings/disable"):
            response = await self.client.post(path, json={}, headers={"Origin": ORIGIN})
            self.assertEqual(response.status, 401)
        self.engine.run.assert_not_awaited()
        self.bot.api.assert_not_awaited()

    async def test_login_is_one_time_hashed_fragment_and_secure_cookie(self):
        link, token, response = await self.login()
        self.assertEqual(urlsplit(link).query, "")
        self.assertEqual(urlsplit(link).netloc, "assistant.example")
        self.assertNotIn(token, repr(self.gateway._login_tokens))
        cookie = response.cookies[COOKIE_NAME]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["max-age"], "43200")
        self.assertEqual(cookie["path"], "/")
        self.assertNotIn(cookie.value, repr(self.gateway._sessions))
        again = await self.client.post("/api/login", json={"token": token}, headers={"Origin": ORIGIN})
        self.assertEqual(again.status, 401)
        status = await self.client.get("/api/status", headers=self.auth)
        self.assertEqual(status.status, 200)
        self.assertEqual((await status.json())["csrf_token"], self.auth["X-CSRF-Token"])

    async def test_login_expiration_and_session_expiration(self):
        with patch("personal.web.time.time", return_value=1000):
            link = self.gateway.mint_login_url()
        token = parse_qs(urlsplit(link).fragment)["login"][0]
        with patch("personal.web.time.time", return_value=1301):
            response = await self.client.post("/api/login", json={"token": token}, headers={"Origin": ORIGIN})
        self.assertEqual(response.status, 401)
        await self.login()
        for session in self.gateway._sessions.values():
            session["expires"] = 0
        response = await self.client.get("/api/status", headers=self.auth)
        self.assertEqual(response.status, 401)

    async def test_origin_and_csrf_are_required_before_mutations(self):
        token = parse_qs(urlsplit(self.gateway.mint_login_url()).fragment)["login"][0]
        for origin in (None, "null", ORIGIN + ".evil", "http://assistant.example"):
            headers = {} if origin is None else {"Origin": origin}
            response = await self.client.post("/api/login", json={"token": token}, headers=headers)
            self.assertEqual(response.status, 403)
        await self.login()
        for headers in ({**self.auth, "Origin": "https://elsewhere.example"},
                        {key: value for key, value in self.auth.items() if key != "X-CSRF-Token"},
                        {**self.auth, "X-CSRF-Token": "wrong"}):
            response = await self.client.post("/api/browser-link", json={}, headers=headers)
            self.assertEqual(response.status, 403)
        self.engine.run.assert_not_awaited()

    async def test_signed_telegram_owner_only_forgery_age_and_replay(self):
        signed = telegram_data()
        forged = signed.replace(str(OWNER), "999999")
        for init_data, expected in ((forged, 401), (telegram_data(owner=999999), 403),
                                    (telegram_data(date=int(time.time()) - 301), 401),
                                    (telegram_data(date=int(time.time()) + 60), 401),
                                    (signed + "&user=forged", 401)):
            response = await self.client.post("/api/telegram", json={"init_data": init_data}, headers={"Origin": ORIGIN})
            self.assertEqual(response.status, expected)
        valid = await self.client.post("/api/telegram", json={"init_data": signed}, headers={"Origin": ORIGIN})
        self.assertEqual(valid.status, 200)
        repeated = await self.client.post("/api/telegram", json={"init_data": signed}, headers={"Origin": ORIGIN})
        self.assertEqual(repeated.status, 401)
        signed_with_signature = telegram_data(signature="synthetic-signature-field")
        response = await self.client.post("/api/telegram", json={"init_data": signed_with_signature}, headers={"Origin": ORIGIN})
        self.assertEqual(response.status, 200)

    async def test_status_is_honest_and_does_not_expose_provider_secrets(self):
        await self.login()
        self.store.add_task("Хлеб", None, "task1")
        self.store.add_note("Идея", "Текст заметки", "note1")
        self.store.bind_target("Рабочий чат", "telegram", -1000001)
        response = await self.client.get("/api/status", headers=self.auth)
        data = await response.json()
        self.assertEqual(data["connections"]["telegram"]["status"], "bot_only")
        self.assertEqual(data["connections"]["telegram"]["connected_chats"], 1)
        self.assertFalse(data["capabilities"]["personal_telegram"])
        self.assertFalse(data["capabilities"]["personal_max"])
        self.assertEqual(data["tasks"][0]["title"], "Хлеб")
        self.assertEqual(data["notes"][0]["body"], "Текст заметки")
        self.assertNotIn("private-account-id", json.dumps(data))
        self.assertNotIn(BOT_TOKEN, json.dumps(data))
        self.assertNotIn("-1000001", json.dumps(data))
        self.store.bind_target("Личный чат", "telegram", "business:connection:123")
        self.bot.business = types.SimpleNamespace(
            status=lambda: {"status": "connected", "can_reply": True, "chat_count": 1},
            list_chats=lambda: [{"alias": "Личный чат", "kind": "personal", "platform": "telegram"}],
        )
        self.bot.engine.web = types.SimpleNamespace(status="ready")
        data = await (await self.client.get("/api/status", headers=self.auth)).json()
        self.assertTrue(data["capabilities"]["personal_telegram"])
        self.assertFalse(data["capabilities"]["full_telegram_history"])
        self.assertEqual(data["connections"]["telegram"]["personal_chats"], 1)
        self.assertEqual(data["connections"]["telegram"]["connected_chats"], 2)
        self.assertEqual([chat["alias"] for chat in data["chats"]].count("Личный чат"), 1)
        self.assertEqual(data["connections"]["web"]["status"], "ready")
        self.assertTrue(data["capabilities"]["web_search"])
        self.assertEqual(data["timezone"], "Europe/Moscow")

    async def test_duplicate_turn_reuses_receipt_and_changed_payload_is_rejected(self):
        await self.login()
        turn_id, conversation = str(uuid.uuid4()), str(uuid.uuid4())
        response = await self.post_turn(turn_id=turn_id, conversation=conversation)
        self.assertEqual(response.status, 202)
        result = await self.wait_result(turn_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["outcome"]["text"], "Записал.")
        duplicate = await self.post_turn(turn_id=turn_id, conversation=conversation)
        self.assertEqual(duplicate.status, 200)
        changed = await self.post_turn("Запиши другую задачу", turn_id, conversation)
        self.assertEqual(changed.status, 409)
        cross_conversation = await self.post_turn(turn_id=turn_id, conversation=str(uuid.uuid4()))
        self.assertEqual(cross_conversation.status, 409)
        self.engine.run.assert_awaited_once_with(f"web:{conversation}:{turn_id}", "Запиши задачу купить хлеб",
                                                conversation=f"web:{conversation}")
        self.bot.api.assert_not_awaited()

    async def test_status_distinguishes_empty_catalogue_verification_failure_and_revocation(self):
        await self.login()
        connection = {"id": "secret-business-connection", "user": {"id": OWNER}, "is_enabled": True,
                      "date": int(time.time()) - 10, "rights": {"can_reply": True}}
        self.bot.business = BusinessChats(self.store, OWNER, self.bot.api)
        self.bot.integration["telegram_business"] = {"status": "ready"}
        await self.bot.business.handle({"business_connection": connection})
        data = await (await self.client.get("/api/status", headers=self.auth)).json()
        telegram = data["connections"]["telegram"]
        self.assertEqual(telegram["status"], "connected")
        self.assertEqual(telegram["reason"], "chat_not_discovered")
        self.assertEqual(telegram["discovery"], "no_chats_observed")
        self.assertEqual(telegram["connection_state"], "active")
        self.assertEqual(telegram["verification"], "confirmed")
        self.assertEqual(telegram["personal_chats"], 0)
        self.assertTrue(telegram["can_reply"])
        self.assertEqual(telegram["secretary_mode"], "ready")
        self.assertIn("Аккаунт подключён", telegram["description"])
        request = self.bot.business.contact_picker()["keyboard"][0][0]["request_users"]
        self.bot.business.accept_shared_users({"from": {"id": OWNER}, "chat": {"id": OWNER, "type": "private"},
            "users_shared": {"request_id": request["request_id"], "users": [{"user_id": 987654, "first_name": "Илья"}]}})
        self.bot.api.side_effect = ConnectorError("private-provider-response")
        await self.bot.business.refresh_known_connection()
        data = await (await self.client.get("/api/status", headers=self.auth)).json()
        telegram = data["connections"]["telegram"]
        self.assertEqual(telegram["status"], "unavailable")
        self.assertEqual(telegram["connection_state"], "verification_unavailable")
        self.assertEqual(telegram["reason"], "verification_unavailable")
        self.assertFalse(telegram["can_reply"])
        self.assertEqual(telegram["personal_chats"], 1)
        self.assertEqual(telegram["connected_chats"], 1)
        self.assertEqual([chat["alias"] for chat in data["chats"]], ["Илья"])
        serialized = json.dumps(data)
        for secret in ("secret-business-connection", "private-provider-response", "987654"):
            self.assertNotIn(secret, serialized)
        await self.bot.business.handle({"business_connection": {**connection, "is_enabled": False}})
        data = await (await self.client.get("/api/status", headers=self.auth)).json()
        self.assertEqual(data["connections"]["telegram"]["reason"], "connection_disabled")
        self.assertFalse(data["capabilities"]["personal_telegram"])
        self.assertEqual(data["connections"]["telegram"]["personal_chats"], 0)
        self.assertEqual(data["chats"], [])
        self.engine.run.assert_not_awaited()

    async def test_status_does_not_confuse_mark_read_permission_with_permission_to_send(self):
        await self.login()
        self.bot.business = BusinessChats(self.store, OWNER, self.bot.api)
        await self.bot.business.handle({"business_connection": {
            "id": "secret-business-connection", "user": {"id": OWNER}, "is_enabled": True,
            "date": int(time.time()) - 10, "rights": {"can_read_messages": True}}})
        data = await (await self.client.get("/api/status", headers=self.auth)).json()
        telegram = data["connections"]["telegram"]
        self.assertEqual(telegram["status"], "connected")
        self.assertFalse(telegram["can_reply"])
        self.assertEqual(telegram["reason"], "reply_permission_missing")
        self.assertIn("право отвечать", telegram["description"])
        self.assertFalse(data["capabilities"]["full_telegram_history"])
        self.bot.api.assert_not_awaited()

    async def test_pending_turn_persisted_before_execution_and_no_second_job(self):
        await self.login()
        started, release = asyncio.Event(), asyncio.Event()
        turn_id, conversation = str(uuid.uuid4()), str(uuid.uuid4())
        async def run(*args, **kwargs):
            self.assertEqual(self.store.get_state(f"web:job:{turn_id}")["status"], "running")
            started.set()
            await release.wait()
            return Outcome("done", "Готово.", 1)
        self.engine.run.side_effect = run
        try:
            response = await self.post_turn(turn_id=turn_id, conversation=conversation)
            self.assertEqual(response.status, 202)
            await asyncio.wait_for(started.wait(), 1)
            duplicate = await self.post_turn(turn_id=turn_id, conversation=conversation)
            self.assertEqual(duplicate.status, 202)
            other = await self.post_turn()
            self.assertEqual(other.status, 409)
            self.assertEqual((await other.json())["error"], "busy")
            status = await (await self.client.get("/api/status", headers=self.auth)).json()
            self.assertEqual(status["pending_turn"]["id"], turn_id)
            self.assertEqual(self.engine.run.await_count, 1)
        finally:
            release.set()
            await self.wait_result(turn_id)

    async def test_interrupted_receipt_becomes_unknown_and_never_reexecutes(self):
        turn_id, conversation = str(uuid.uuid4()), str(uuid.uuid4())
        text = "Запиши задачу купить хлеб"
        receipt = {"conversation": conversation, "kind": "text", "payload_hash": hashlib.sha256(text.encode()).hexdigest()}
        self.store.start_action(f"web:receipt:{turn_id}", "web_turn", receipt)
        self.store.set_state("web:jobs", [turn_id])
        self.store.set_state(f"web:job:{turn_id}", {
            "id": turn_id, "turn_id": turn_id, "conversation": conversation, "status": "running",
            "phase": "processing", "transcript": text, "outcome": None, "created_at": 1,
            "updated_at": 1, "receipt": receipt,
        })
        recovered = WebAssistant(self.bot, ORIGIN, ready=lambda: True)
        self.assertEqual(self.store.get_state(f"web:job:{turn_id}")["status"], "unknown")
        await self.login()
        response = await self.post_turn(text, turn_id, conversation)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["status"], "unknown")
        self.engine.run.assert_not_awaited()
        await recovered.stop()

    async def test_receipt_without_job_after_crash_is_not_replayed(self):
        await self.login()
        turn_id, conversation = str(uuid.uuid4()), str(uuid.uuid4())
        text = "Запиши задачу купить хлеб"
        self.store.start_action(f"web:receipt:{turn_id}", "web_turn", {
            "conversation": conversation, "kind": "text", "payload_hash": hashlib.sha256(text.encode()).hexdigest()})
        changed = await self.post_turn("Другой текст", turn_id, conversation)
        self.assertEqual(changed.status, 409)
        response = await self.post_turn(text, turn_id, conversation)
        self.assertEqual((await response.json())["status"], "unknown")
        self.engine.run.assert_not_awaited()

    async def test_shutdown_marks_unknown_without_cancelling_running_action(self):
        await self.login()
        started, release = asyncio.Event(), asyncio.Event()
        async def run(*args, **kwargs):
            started.set()
            await release.wait()
            return Outcome("done", "Сохранено.", 1)
        self.engine.run.side_effect = run
        response = await self.post_turn()
        turn_id = (await response.json())["id"]
        await asyncio.wait_for(started.wait(), 1)
        task = self.gateway._tasks[turn_id]
        await self.gateway.stop()
        self.assertFalse(task.done())
        self.assertFalse(task.cancelled())
        self.assertEqual(self.store.get_state(f"web:job:{turn_id}")["status"], "unknown")
        release.set()
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.store.get_state(f"web:job:{turn_id}")["status"], "succeeded")

    async def test_voice_validates_wav_then_transcribes_whole_audio_once(self):
        await self.login()
        turn_id, conversation = str(uuid.uuid4()), str(uuid.uuid4())
        headers = {**self.auth, "Content-Type": "audio/wav", "X-Turn-Id": turn_id, "X-Conversation-Id": conversation}
        bad = await self.client.post("/api/voice", data=b"not-wave", headers=headers)
        self.assertEqual(bad.status, 400)
        self.bot.voice.transcribe.assert_not_awaited()
        audio = wav_bytes()
        accepted = await self.client.post("/api/voice", data=audio, headers=headers)
        self.assertEqual(accepted.status, 202)
        result = await self.wait_result(turn_id)
        self.assertEqual(result["transcript"], "Запиши задачу купить хлеб")
        self.bot.voice.transcribe.assert_awaited_once_with(audio, "voice.wav")
        duplicate = await self.client.post("/api/voice", data=audio, headers=headers)
        self.assertEqual(duplicate.status, 200)
        self.assertEqual(self.bot.voice.transcribe.await_count, 1)
        too_large = await self.client.post("/api/voice", data=io.BytesIO(b"x" * (MAX_AUDIO_BYTES + 1)), headers=headers)
        self.assertEqual(too_large.status, 413)

    async def test_shutdown_during_transcription_does_not_start_new_actions(self):
        await self.login()
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            started.set()
            await release.wait()
            return "Запиши задачу купить хлеб"
        self.bot.voice.transcribe.side_effect = transcribe
        turn_id, conversation = str(uuid.uuid4()), str(uuid.uuid4())
        headers = {**self.auth, "Content-Type": "audio/wav", "X-Turn-Id": turn_id, "X-Conversation-Id": conversation}
        response = await self.client.post("/api/voice", data=wav_bytes(), headers=headers)
        self.assertEqual(response.status, 202)
        await asyncio.wait_for(started.wait(), 1)
        task = self.gateway._tasks[turn_id]
        await self.gateway.stop()
        release.set()
        await asyncio.wait_for(task, 1)
        self.engine.run.assert_not_awaited()
        self.assertEqual(self.store.get_state(f"web:job:{turn_id}")["status"], "unknown")

    async def test_confirmation_is_scoped_durable_and_not_automatically_repeated(self):
        await self.login()
        conversation = str(uuid.uuid4())
        data = {"conversation": conversation, "token": "synthetic_confirmation"}
        response = await self.client.post("/api/confirm", json=data, headers=self.auth)
        self.assertEqual(response.status, 202)
        turn_id = (await response.json())["id"]
        await self.wait_result(turn_id)
        duplicate = await self.client.post("/api/confirm", json=data, headers=self.auth)
        self.assertEqual(duplicate.status, 200)
        self.engine.confirm_delete.assert_awaited_once_with("synthetic_confirmation", conversation=f"web:{conversation}")
        self.engine.run.assert_not_awaited()

    async def test_speech_is_wav_bounded_and_never_reexecutes_or_sends(self):
        await self.login()
        response = await self.client.post("/api/speech", json={"text": "Готово."}, headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "audio/wav")
        self.assertEqual(await response.read(), wav_bytes())
        too_long = await self.client.post("/api/speech", json={"text": "Я" * 801}, headers=self.auth)
        self.assertEqual(too_long.status, 400)
        self.bot.speech.synthesize_wav.side_effect = RuntimeError("synthetic-secret-provider-token")
        failure = await self.client.post("/api/speech", json={"text": "Готово."}, headers=self.auth)
        self.assertEqual(failure.status, 503)
        self.assertNotIn("synthetic-secret", await failure.text())
        self.engine.run.assert_not_awaited()
        self.bot.api.assert_not_awaited()

    async def test_engine_failure_is_unknown_and_safe_to_poll(self):
        await self.login()
        self.engine.run.side_effect = RuntimeError("synthetic-secret-provider-token")
        with self.assertLogs("personal.web", level="ERROR") as logs:
            response = await self.post_turn()
            turn_id = (await response.json())["id"]
            result = await self.wait_result(turn_id)
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("synthetic-secret", json.dumps(result))
        self.assertNotIn("synthetic-secret", "\n".join(logs.output))

    async def test_request_schema_rejects_tools_and_cross_namespace_ids(self):
        await self.login()
        for data in ({"turn_id": "telegram:123", "conversation": str(uuid.uuid4()), "text": "Задача"},
                     {"turn_id": str(uuid.uuid4()), "conversation": str(uuid.uuid4()), "text": "Задача", "tools": ["send_message"]}):
            response = await self.client.post("/api/turn", json=data, headers=self.auth)
            self.assertEqual(response.status, 400)
        self.engine.run.assert_not_awaited()

    async def test_browser_link_is_owner_authenticated_and_same_origin(self):
        await self.login()
        response = await self.client.post("/api/browser-link", json={}, headers=self.auth)
        self.assertEqual(response.status, 200)
        link = (await response.json())["url"]
        self.assertEqual(urlsplit(link).netloc, "assistant.example")
        self.assertEqual(urlsplit(link).query, "")
        self.assertIn("login=", urlsplit(link).fragment)

    async def test_google_setup_is_csrf_protected_and_callback_has_fixed_redirect(self):
        await self.login()
        self.bot.google_oauth = types.SimpleNamespace(
            configure=Mock(return_value={"ok": True, "client_secret": "never-echo"}),
            status=lambda: {"configured": True, "redirect_uri": "never-trust-external-redirect", "client_secret": "never-echo"},
            start=lambda: "https://accounts.google.com/o/oauth2/v2/auth?state=synthetic-state",
            complete=AsyncMock(return_value={"ok": True, "message": "never-echo"}),
        )
        no_csrf = {key: value for key, value in self.auth.items() if key != "X-CSRF-Token"}
        denied = await self.client.post("/api/google/configure", json={"client_json": {}}, headers=no_csrf)
        self.assertEqual(denied.status, 403)
        self.bot.google_oauth.configure.assert_not_called()
        configured = await self.client.post("/api/google/configure", json={"client_json": {"web": {}}}, headers=self.auth)
        self.assertEqual(configured.status, 200)
        self.assertNotIn("never-echo", await configured.text())
        start = await self.client.post("/api/google/start", json={}, headers=self.auth)
        self.assertEqual(start.status, 200)
        callback = await self.client.get("/oauth/google/callback?state=good&code=secret-code", allow_redirects=False)
        self.assertEqual(callback.status, 303)
        self.assertEqual(callback.headers["Location"], ORIGIN + "/#google=connected")
        self.bot.google_oauth.complete.assert_awaited_once_with("good", "secret-code", "")
        self.assertNotIn("secret-code", await callback.text())
        self.bot.google_oauth.complete.side_effect = ValueError("secret-code")
        failed = await self.client.get("/oauth/google/callback?state=wrong&code=secret-code", allow_redirects=False)
        self.assertEqual(failed.headers["Location"], ORIGIN + "/#google=error")


    def install_cloud(self):
        status = {"status": "ready", "configured": True, "enabled": True,
                  "voice_name": "Анна", "gender": "female", "backend": "elevenlabs"}
        cloud = types.SimpleNamespace(
            inspect_key=AsyncMock(return_value={"voices": [{"id": "female-voice", "name": "Анна", "gender": "female"}]}),
            configure=AsyncMock(return_value=status), take_preview=Mock(return_value=wav_bytes()),
        )
        self.bot.speech.cloud = cloud
        self.bot.speech.config_status = Mock(return_value={"provider": "elevenlabs", "status": "ready",
                                                          "voice_name": "Анна", "gender": "female", "cloud": status})
        self.bot.speech.use_local = AsyncMock(return_value={"status": "ready", "backend": "piper"})
        return cloud

    async def test_voice_activation_uses_owner_session_and_reuses_safe_sample(self):
        import base64
        cloud = self.install_cloud()
        await self.login()
        response = await self.client.post("/api/voice-settings/configure",
            json={"api_key": "synthetic-private-key", "voice_id": "female-voice"}, headers=self.auth)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertNotIn("synthetic-private-key", await response.text())
        self.assertEqual(base64.b64decode(payload["preview_wav_base64"]), wav_bytes())
        self.assertEqual(payload["voice_settings"]["voice_name"], "Анна")
        self.assertEqual(self.bot.integration["speech"]["status"], "ready")
        cloud.configure.assert_awaited_once_with("synthetic-private-key", "female-voice")
        cloud.take_preview.assert_called_once()
        self.bot.speech.synthesize_wav.assert_not_awaited()
        self.bot.api.assert_not_awaited()
        self.engine.run.assert_not_awaited()

    async def test_voice_setup_rejects_missing_csrf_and_foreign_origin(self):
        cloud = self.install_cloud()
        await self.login()
        for path, body in (("voices", {"api_key": "synthetic-private-key"}),
                           ("configure", {"api_key": "synthetic-private-key", "voice_id": "female-voice"}),
                           ("disable", {})):
            for headers in ({"Cookie": self.auth["Cookie"], "Origin": ORIGIN},
                            {**self.auth, "Origin": "https://unrelated.example"}):
                response = await self.client.post("/api/voice-settings/" + path, json=body, headers=headers)
                self.assertEqual(response.status, 403)
        cloud.configure.assert_not_awaited()
        cloud.inspect_key.assert_not_awaited()
        self.bot.speech.use_local.assert_not_awaited()

    async def test_speech_waits_for_voice_configuration_to_finish(self):
        cloud = self.install_cloud()
        await self.login()
        started, finish = asyncio.Event(), asyncio.Event()
        async def configuring(*args):
            started.set(); await finish.wait()
            return {"status": "ready", "backend": "elevenlabs"}
        cloud.configure.side_effect = configuring
        operation = asyncio.create_task(self.client.post("/api/voice-settings/configure",
            json={"api_key": "synthetic-private-key", "voice_id": "female-voice"}, headers=self.auth))
        await started.wait()
        blocked = await self.client.post("/api/speech", json={"text": "Ответ"}, headers=self.auth)
        self.assertEqual(blocked.status, 409)
        self.bot.speech.synthesize_wav.assert_not_awaited()
        finish.set(); self.assertEqual((await operation).status, 200)

    async def test_voice_selection_failure_keeps_previous_readiness_and_safe_error(self):
        from personal.cloud_speech import CloudSpeechError
        cloud = self.install_cloud()
        await self.login()
        original = dict(self.bot.integration["speech"])
        cloud.configure.side_effect = CloudSpeechError("voice_unavailable")
        response = await self.client.post("/api/voice-settings/configure",
            json={"api_key": "synthetic-private-key", "voice_id": "other-voice"}, headers=self.auth)
        self.assertEqual(response.status, 422)
        self.assertEqual(self.bot.integration["speech"], original)
        self.assertNotIn("synthetic-private-key", await response.text())
        cloud.take_preview.assert_not_called()

    def install_yandex(self):
        status = {'status': 'ready', 'configured': True, 'enabled': True, 'verified': True,
                  'voice_name': 'Софья', 'gender': 'female', 'backend': 'yandex_speechkit'}
        yandex = types.SimpleNamespace(
            voices=Mock(return_value={'verified': False, 'voices': [{'id': 'sofia', 'name': 'Софья', 'gender': 'female'}]}),
            configure=AsyncMock(return_value=status), take_preview=Mock(return_value=wav_bytes()),
        )
        self.bot.speech.yandex = yandex
        self.bot.speech.get_provider = Mock(side_effect=lambda provider: yandex if provider == 'yandex_speechkit' else self.bot.speech.cloud)
        self.bot.speech.select_provider = Mock(return_value={'provider': 'yandex_speechkit', **status})
        self.bot.speech.config_status = Mock(return_value={'provider': 'yandex_speechkit', **status, 'yandex': status})
        self.bot.speech.can_speak = Mock(return_value=True)
        return yandex

    async def test_yandex_voice_choices_are_static_and_keys_are_provider_scoped(self):
        cloud = self.install_cloud()
        yandex = self.install_yandex()
        await self.login()
        response = await self.client.post('/api/voice-settings/voices', headers=self.auth,
            json={'provider': 'yandex_speechkit', 'api_key': ''})
        self.assertEqual(response.status, 200)
        self.assertFalse((await response.json())['verified'])
        yandex.voices.assert_called_once()
        cloud.inspect_key.assert_not_awaited()
        response = await self.client.post('/api/voice-settings/configure', headers=self.auth,
            json={'provider': 'yandex_speechkit', 'api_key': 'synthetic-yandex-secret', 'voice_id': 'sofia'})
        self.assertEqual(response.status, 200)
        self.assertNotIn('synthetic-yandex-secret', await response.text())
        yandex.configure.assert_awaited_once_with('synthetic-yandex-secret', 'sofia')
        self.bot.speech.select_provider.assert_called_once_with('yandex_speechkit')
        cloud.configure.assert_not_awaited()
        self.bot.speech.synthesize_wav.assert_not_awaited()
        self.engine.run.assert_not_awaited()

    async def test_yandex_failure_does_not_change_selected_provider(self):
        from personal.yandex_speech import YandexSpeechError
        self.install_cloud()
        yandex = self.install_yandex()
        await self.login()
        before = dict(self.bot.integration['speech'])
        yandex.configure.side_effect = YandexSpeechError('invalid_key')
        response = await self.client.post('/api/voice-settings/configure', headers=self.auth,
            json={'provider': 'yandex_speechkit', 'api_key': 'synthetic-yandex-secret', 'voice_id': 'vera'})
        self.assertEqual(response.status, 422)
        self.assertEqual(self.bot.integration['speech'], before)
        self.bot.speech.select_provider.assert_not_called()
        self.assertNotIn('synthetic-yandex-secret', await response.text())

    async def test_yandex_restart_exposes_configured_but_can_attempt_speech(self):
        self.bot.speech.can_speak = Mock(return_value=True)
        self.bot.integration['speech'] = {'status': 'configured', 'backend': 'yandex_speechkit'}
        await self.login()
        response = await self.client.get('/api/status', headers=self.auth)
        payload = await response.json()
        self.assertTrue(payload['capabilities']['voice_output'])
        self.assertEqual(self.bot.integration['speech']['status'], 'configured')

    def install_account(self):
        status = {'status': 'configured', 'session_state': 'configured', 'app_configured': True,
                  'connected': False, 'directory_count': 0, 'directory_complete': False}
        account = types.SimpleNamespace(status=Mock(side_effect=lambda: dict(status)))
        for name in ('configure_app', 'start_login', 'submit_code', 'submit_password', 'cancel_login',
                     'connect', 'refresh_directory', 'logout'):
            setattr(account, name, AsyncMock(side_effect=lambda *args: dict(status)))
        self.bot.telegram_account = account
        return account, status

    async def test_account_setup_all_actions_require_owner_origin_and_csrf(self):
        account, _ = self.install_account()
        actions = {'configure': {'api_id': 123, 'api_hash': 'a' * 32}, 'start': {'phone': '+79990000000'},
                   'code': {'code': '12345'}, 'password': {'password': 'synthetic-password'},
                   'cancel': {}, 'connect': {}, 'refresh': {}, 'logout': {}}
        for action, body in actions.items():
            response = await self.client.post('/api/telegram-account/' + action, json=body, headers={'Origin': ORIGIN})
            self.assertEqual(response.status, 401)
        await self.login()
        for action, body in actions.items():
            for headers in ({'Cookie': self.auth['Cookie'], 'Origin': ORIGIN},
                            {**self.auth, 'Origin': 'https://other.example'}):
                response = await self.client.post('/api/telegram-account/' + action, json=body, headers=headers)
                self.assertEqual(response.status, 403)
        for name in ('configure_app', 'start_login', 'submit_code', 'submit_password', 'cancel_login', 'connect', 'refresh_directory', 'logout'):
            getattr(account, name).assert_not_awaited()
        self.engine.run.assert_not_awaited()

    async def test_account_login_steps_stay_out_of_model_and_select_transport_after_verified_login(self):
        account, status = self.install_account()
        await self.login()
        steps = [('configure', {'api_id': 123, 'api_hash': 'a' * 32}),
                 ('start', {'phone': '+79990000000'}), ('code', {'code': '12345'})]
        for action, body in steps:
            response = await self.client.post('/api/telegram-account/' + action, json=body, headers=self.auth)
            self.assertEqual(response.status, 200)
            for secret in ('a' * 32, '+79990000000', '12345'):
                self.assertNotIn(secret, await response.text())
            self.assertIsNone(self.store.get_state('telegram_transport'))
        status.update(status='connected', session_state='connected', connected=True, directory_count=9)
        response = await self.client.post('/api/telegram-account/password', json={'password': 'synthetic-password'}, headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertNotIn('synthetic-password', await response.text())
        self.assertEqual(self.store.get_state('telegram_transport'), 'account')
        account.submit_password.assert_awaited_once_with('synthetic-password')
        self.engine.run.assert_not_awaited()
        self.bot.api.assert_not_awaited()
        account.start_login.assert_awaited_once()

    async def test_account_logout_never_reverts_to_business_sender(self):
        account, status = self.install_account()
        self.store.set_state('telegram_transport', 'account')
        await self.login()
        response = await self.client.post('/api/telegram-account/logout', json={}, headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.store.get_state('telegram_transport'), 'account')
        payload = await (await self.client.get('/api/status', headers=self.auth)).json()
        self.assertEqual(payload['connections']['telegram']['transport'], 'account')
        self.assertFalse(payload['connections']['telegram']['can_reply'])
        self.assertFalse(payload['capabilities']['personal_telegram'])
        account.logout.assert_awaited_once()

    async def test_account_error_is_safe_and_does_not_invoke_engine(self):
        from personal.telegram_account import TelegramAccountError
        account, _ = self.install_account()
        account.submit_code.side_effect = TelegramAccountError('owner_mismatch')
        await self.login()
        response = await self.client.post('/api/telegram-account/code', json={'code': '12345'}, headers=self.auth)
        self.assertEqual(response.status, 422)
        self.assertNotIn('12345', await response.text())
        self.assertEqual((await response.json())['error'], 'owner_mismatch')
        self.assertIsNone(self.store.get_state('telegram_transport'))
        self.engine.run.assert_not_awaited()

    async def test_account_connect_selects_transport_even_if_directory_refresh_fails(self):
        from personal.telegram_account import TelegramAccountError
        account, status = self.install_account()
        status.update(status='connected', connected=True)
        account.refresh_directory.side_effect = TelegramAccountError('directory_unavailable')
        await self.login()
        response = await self.client.post('/api/telegram-account/connect', json={}, headers=self.auth)
        self.assertEqual(response.status, 422)
        self.assertEqual(self.store.get_state('telegram_transport'), 'account')

    async def test_account_parallel_setup_is_rejected_without_repeating_request(self):
        account, _ = self.install_account()
        started, finish = asyncio.Event(), asyncio.Event()
        async def starting(*args):
            started.set(); await finish.wait()
            return account.status()
        account.start_login.side_effect = starting
        await self.login()
        task = asyncio.create_task(self.client.post('/api/telegram-account/start',
            json={'phone': '+79990000000'}, headers=self.auth))
        await started.wait()
        second = await self.client.post('/api/telegram-account/start', json={'phone': '+79990000000'}, headers=self.auth)
        self.assertEqual(second.status, 409)
        finish.set()
        self.assertEqual((await task).status, 200)
        account.start_login.assert_awaited_once()


class NoteWebTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = WebTests.asyncSetUp
    asyncTearDown = WebTests.asyncTearDown
    login = WebTests.login

    async def test_note_routes_require_owner_origin_and_csrf(self):
        note = self.store.add_note("Список", "Иванов Семён", "private-note")
        payload = {"request_id": str(uuid.uuid4()), "expected_revision": note["revision"]}
        for action in ("birthdays", "update"):
            path = f"/api/notes/{note['id']}/{action}"
            response = await self.client.post(path, json=payload, headers={"Origin": ORIGIN})
            self.assertEqual(response.status, 401)
            self.assertNotIn("Семён", await response.text())
        await self.login()
        for missing in ("Origin", "X-CSRF-Token"):
            headers = dict(self.auth); del headers[missing]
            response = await self.client.post(f"/api/notes/{note['id']}/birthdays", json=payload, headers=headers)
            self.assertEqual(response.status, 403)

    async def test_note_edit_preserves_content_and_replays_identical_request(self):
        await self.login()
        note = self.store.add_note("Список", "1. Иванов Семён (оплата)", "note-edit")
        payload = {"request_id": str(uuid.uuid4()), "expected_revision": note["revision"],
                   "title": "Список в январе", "body": "1. Иванов Семён (оплата)\n2. Петров Денис"}
        path = f"/api/notes/{note['id']}/update"
        first = await self.client.post(path, json=payload, headers=self.auth)
        self.assertEqual(first.status, 200)
        saved = await first.json()
        self.assertEqual(saved["note"]["body"], payload["body"])
        self.assertNotEqual(saved["note"]["revision"], note["revision"])
        again = await self.client.post(path, json=payload, headers=self.auth)
        self.assertEqual(again.status, 200)
        self.assertEqual(await again.json(), saved)
        changed_payload = {**payload, "body": "Другая правка"}
        conflict = await self.client.post(path, json=changed_payload, headers=self.auth)
        self.assertEqual(conflict.status, 409)
        self.assertEqual(self.store.get_note(note["id"])["body"], payload["body"])

    async def test_note_edit_stale_revision_rejected_without_overwrite(self):
        await self.login()
        note = self.store.add_note("Список", "Исходный текст", "note-revision")
        self.store.update_note(note["id"], note["title"], "Более новая правка", note["revision"])
        payload = {"request_id": str(uuid.uuid4()), "expected_revision": note["revision"],
                   "title": note["title"], "body": "Правка со старого экрана"}
        response = await self.client.post(f"/api/notes/{note['id']}/update", json=payload, headers=self.auth)
        self.assertEqual(response.status, 409)
        self.assertEqual(self.store.get_note(note["id"])["body"], "Более новая правка")

    async def test_note_input_limits_missing_note_and_unknown_fields(self):
        await self.login()
        note = self.store.add_note("Список", "Текст", "note-validation")
        payload = {"request_id": str(uuid.uuid4()), "expected_revision": note["revision"], "title": note["title"], "body": "Текст"}
        for extra in ({"body": "a" * 16001}, {"title": " "}, {"expected_revision": "old"},
                      {"request_id": "invalid"}, {"secret": "not-accepted"}):
            response = await self.client.post(f"/api/notes/{note['id']}/update", json={**payload, **extra}, headers=self.auth)
            self.assertEqual(response.status, 400)
        response = await self.client.post("/api/notes/1111111111111111/update", json=payload, headers=self.auth)
        self.assertEqual(response.status, 404)

    async def test_birthday_update_uses_owner_revision_and_idempotency_key(self):
        await self.login()
        note = self.store.add_note("Список", "Иванов Семён", "note-birthday")
        result = {"note": {**note, "body": "Иванов Семён — 02.03.2015"},
                  "summary": {"matched": 1, "missing": 0, "ambiguous": 0, "invalid": 0, "total": 1}}
        self.engine.birthdays = types.SimpleNamespace(status=lambda: {"status": "ready"},
                                                     enrich_note=AsyncMock(return_value=result))
        request_id = str(uuid.uuid4())
        response = await self.client.post(f"/api/notes/{note['id']}/birthdays",
                                         json={"request_id": request_id, "expected_revision": note["revision"]}, headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), result)
        self.engine.birthdays.enrich_note.assert_awaited_once_with(note["id"], note["revision"], "web:note-birthdays:" + request_id)
        self.bot.api.assert_not_awaited()
        status = await self.client.get("/api/status", headers=self.auth)
        self.assertEqual((await status.json())["connections"]["juma_students"]["status"], "ready")

    async def test_birthdays_fail_closed_and_keep_original(self):
        await self.login()
        note = self.store.add_note("Список", "Иванов Семён", "note-unavailable")
        payload = {"request_id": str(uuid.uuid4()), "expected_revision": note["revision"]}
        path = f"/api/notes/{note['id']}/birthdays"
        response = await self.client.post(path, json=payload, headers=self.auth)
        self.assertEqual(response.status, 503)
        self.engine.birthdays = types.SimpleNamespace(status=lambda: {"status": "unavailable"},
                                                     enrich_note=AsyncMock(side_effect=ConnectorError("База недоступна.")))
        response = await self.client.post(path, json=payload, headers=self.auth)
        self.assertEqual(response.status, 422)
        self.assertEqual(self.store.get_note(note["id"]), note)


class WebConfigurationTests(unittest.TestCase):
    def test_external_http_paths_and_redirect_urls_rejected(self):
        bot = types.SimpleNamespace(owner=OWNER, store=None)
        for url in ("http://assistant.example", "https://assistant.example/elsewhere", "https://user:pass@assistant.example",
                    "https://assistant.example?token=secret", "https://assistant.example/#elsewhere", "javascript:alert(1)"):
            with self.assertRaises(ValueError):
                WebAssistant(bot, url)


if __name__ == "__main__":
    unittest.main()

