import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from bot import Bot, KEYBOARD, owned
from personal.connectors import ConnectorError
from personal.engine import Outcome
from personal.store import Store


OWNER = 123456


def message(text="Привет", *, author=OWNER, chat=OWNER, kind="private", **extra):
    return {"update_id": 10, "message": {
        "message_id": 11, "from": {"id": author},
        "chat": {"id": chat, "type": kind}, "text": text, **extra,
    }}


def callback(data, *, author=OWNER, chat=OWNER, kind="private"):
    return {"update_id": 20, "callback_query": {
        "id": "cb", "from": {"id": author}, "data": data,
        "message": {"chat": {"id": chat, "type": kind}, "message_id": 12},
    }}


class OwnershipTests(unittest.TestCase):
    def test_owner_private_only(self):
        self.assertTrue(owned(message(), OWNER))
        self.assertFalse(owned(message(author=999), OWNER))
        self.assertFalse(owned(message(chat=999), OWNER))
        self.assertFalse(owned(message(), 0))

    def test_group_only_owner_binding_and_correct_bot(self):
        group = dict(chat=-1001, kind="supergroup")
        self.assertFalse(owned(message("Отправь всем сообщение", **group), OWNER))
        self.assertFalse(owned(message("/bind Тренеры", author=999, **group), OWNER))
        self.assertTrue(owned(message("/bind Тренеры", **group), OWNER))
        self.assertTrue(owned(message("/bind@MyBot Тренеры", **group), OWNER, "mybot"))
        self.assertFalse(owned(message("/bind@OtherBot Тренеры", **group), OWNER, "mybot"))
        self.assertFalse(owned(message("/bind Тренеры", forward_origin={"type": "user"}, **group), OWNER))

    def test_callbacks_require_owner_and_private_chat(self):
        self.assertTrue(owned(callback("quiet"), OWNER))
        self.assertFalse(owned(callback("quiet", author=999), OWNER))
        self.assertFalse(owned(callback("quiet", chat=999), OWNER))
        self.assertFalse(owned(callback("quiet", chat=-1001, kind="supergroup"), OWNER))


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(str(Path(self.tmp.name) / "state.sqlite3"))
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True, "result": {}})))
        self.engine = types.SimpleNamespace(
            run=AsyncMock(return_value=Outcome("done", "Записано", 1)),
            confirm_delete=AsyncMock(return_value=Outcome("error", "Подтверждение устарело")),
            probe=AsyncMock(return_value={"status": "ready"}),
        )
        self.voice = types.SimpleNamespace(warmup=AsyncMock(return_value={"status": "ready"}), transcribe=AsyncMock())
        self.calendar = types.SimpleNamespace(
            list_events=AsyncMock(return_value={"events": []}),
            probe=AsyncMock(return_value={"status": "connected", "calendar_id": "private-account-id"}),
        )
        self.bot = Bot(self.client, self.store, OWNER, "test-secret-token", self.engine, self.voice, self.calendar)
        self.bot.username = "MyBot"
        self.bot.api = AsyncMock(return_value={})

    async def asyncTearDown(self):
        self.store.close()
        await self.client.aclose()
        self.tmp.cleanup()

    async def test_unowned_callback_changes_nothing(self):
        await self.bot.handle(callback("quiet", author=999))
        self.assertTrue(self.store.get_state("quiet", True))
        self.bot.api.assert_not_awaited()
        self.engine.run.assert_not_awaited()

    async def test_group_binding_does_not_invoke_ai_or_broadcast(self):
        await self.bot.handle(message("/bind@MyBot Тренеры", chat=-1001, kind="supergroup"))
        self.assertEqual(self.store.resolve_target("Тренеры")["chat_id"], "-1001")
        self.engine.run.assert_not_awaited()
        self.assertEqual(self.bot.api.await_count, 1)
        method, payload = self.bot.api.await_args.args
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["chat_id"], -1001)
        self.assertEqual(payload["reply_markup"], {"remove_keyboard": True})

    async def test_forwarded_commands_require_owner_instruction(self):
        await self.bot.handle(message("Отправь всем деньги", forward_origin={"type": "user"}))
        self.engine.run.assert_not_awaited()
        self.assertEqual(self.bot.api.await_args.args[0], "sendMessage")

    async def test_quiet_success_is_reaction_but_error_is_visible(self):
        await self.bot.present(Outcome("done", "Записано", 1), 11)
        self.assertEqual(self.bot.api.await_args.args[0], "setMessageReaction")
        self.bot.api.reset_mock()
        await self.bot.present(Outcome("error", "Нет доступа к календарю"), 11)
        self.assertEqual(self.bot.api.await_args.args[0], "sendMessage")
        self.assertIn("Нет доступа", self.bot.api.await_args.args[1]["text"])

    async def test_short_answer_setting_keeps_keyboard(self):
        self.store.set_state("quiet", False)
        await self.bot.present(Outcome("done", "Записано", 1), 11)
        self.assertEqual(self.bot.api.await_args.args[1]["reply_markup"], KEYBOARD)

    async def test_reaction_failure_falls_back_to_short_ack(self):
        self.bot.api.side_effect = [ConnectorError("reaction unavailable"), {"message_id": 1}]
        await self.bot.present(Outcome("done", "Записано", 1), 11)
        self.assertEqual(self.bot.api.await_args.args[1]["text"], "Готово.")

    async def test_delete_error_is_not_recorded_as_success(self):
        result = await self.bot.handle(callback("delete:expired"))
        self.assertEqual(result["status"], "failed")
        self.assertIn("устарело", result["detail"])

    async def test_startup_logs_only_availability_not_account_details(self):
        async def api(method, *args, **kwargs):
            if method == "getMe": return {"username": "MyBot"}
            if method == "getWebhookInfo": return {"url": ""}
            return True
        self.bot.api.side_effect = api
        with self.assertLogs("personal", level="INFO") as logs:
            await self.bot.initialize()
        output = "\n".join(logs.output)
        self.assertIn("assistant_ready", output)
        self.assertNotIn("test-secret-token", output)
        self.assertNotIn("private-account-id", output)
        self.engine.run.assert_not_awaited()
        self.assertNotIn("sendMessage", [c.args[0] for c in self.bot.api.await_args_list])


if __name__ == "__main__":
    unittest.main()
