import unittest

from personal.live import (Budget, Review, approved_message, start_event, MODEL,
                           BUDGET_SECONDS, RESERVE_SECONDS, WINDOW_SECONDS)


class MemoryStore:
    def __init__(self):
        self.state = {}
    def get_state(self, key, default=None):
        return self.state.get(key, default)
    def set_state(self, key, value):
        self.state[key] = value


class LiveTests(unittest.TestCase):
    def test_start_is_client_delegated_and_not_stored(self):
        session = start_event("marin")["session"]
        self.assertEqual(session["model"], MODEL)
        self.assertEqual(session["audio"]["format"]["rate"], 24000)
        self.assertEqual(session["delegation"], {"type": "client", "acknowledgement_delay_ms": 800})
        self.assertIs(session["store"], False)
        with self.assertRaises(ValueError):
            start_event("untrusted")

    def test_auth_is_exact(self):
        valid = {"type": "start", "csrf": "private", "voice": "marin"}
        self.assertTrue(approved_message(valid, "private"))
        self.assertFalse(approved_message({**valid, "csrf": "wrong"}, "private"))
        self.assertFalse(approved_message({**valid, "api_key": "client"}, "private"))

    def test_budget_is_persistent_and_conservative(self):
        store = MemoryStore()
        b = Budget(store)
        token = b.reserve(1000)
        self.assertEqual(Budget(store).remaining(1001), BUDGET_SECONDS - RESERVE_SECONDS)
        b.finish(token, 2, final=False, now=1002)
        self.assertEqual(b.remaining(1003), BUDGET_SECONDS - RESERVE_SECONDS)
        b.finish(token, 2, final=True, now=1004)
        self.assertEqual(b.remaining(1005), BUDGET_SECONDS - 12)
        self.assertEqual(b.remaining(1000 + WINDOW_SECONDS + 1), BUDGET_SECONDS)

    def test_budget_exhaustion(self):
        b = Budget(MemoryStore())
        for _ in range(BUDGET_SECONDS // RESERVE_SECONDS):
            self.assertTrue(b.reserve(1000))
        self.assertIsNone(b.reserve(1000))

    def test_delegation_is_not_authorization_and_no_repeat(self):
        r = Review()
        r.transcript({"delta": "Напиши Илье", "start_ms": 0, "end_ms": 300})
        d = r.propose("delegation-1")
        self.assertEqual(r.text, "Напиши Илье")
        self.assertIsNone(r.consume("wrong-token", "Сообщение"))
        self.assertIsNone(r.consume(d["token"], ""))
        self.assertEqual(r.consume(d["token"], "Напиши Илье: буду в семь"), d)
        self.assertIsNone(r.consume(d["token"], "Повтор"))
        self.assertIsNone(r.propose("delegation-1"))

    def test_new_dialog_turn_discards_old_text(self):
        r = Review()
        r.transcript({"delta": "Привет", "start_ms": 0, "end_ms": 100})
        r.transcript({"delta": "Найди номер отеля", "start_ms": 3000, "end_ms": 3500})
        self.assertEqual(r.text, "Найди номер отеля")


    def test_consumed_transcript_is_not_replayed(self):
        r = Review()
        r.transcript({"event_id": "a", "delta": "Напиши", "start_ms": 0, "end_ms": 200})
        r.transcript({"event_id": "b", "delta": " ", "start_ms": 200, "end_ms": 201})
        r.transcript({"event_id": "c", "delta": "Илье", "start_ms": 201, "end_ms": 400})
        self.assertEqual(r.text, "Напиши Илье")
        d = r.propose("a", 400)
        self.assertTrue(r.consume(d["token"], r.text))
        self.assertFalse(r.transcript({"event_id": "late", "delta": "Илье", "start_ms": 201, "end_ms": 400}))
        self.assertIsNone(r.propose("duplicate", 400))
        r.transcript({"event_id": "new", "delta": "Буду в семь", "start_ms": 1000, "end_ms": 1300})
        self.assertEqual(r.text, "Буду в семь")
        self.assertTrue(r.propose("new-delegation", 1300))


    def test_natural_pause_preserves_request(self):
        r = Review()
        r.transcript({"delta": "Слушай, можешь написать Илье Рощину", "start_ms": 0, "end_ms": 1000})
        r.transcript({"delta": "что буду в семь", "start_ms": 3900, "end_ms": 4500})
        self.assertEqual(r.text, "Слушай, можешь написать Илье Рощину что буду в семь")

    def test_new_request_is_not_joined_after_pause(self):
        r = Review()
        r.transcript({"delta": "Найди номер отеля", "start_ms": 0, "end_ms": 500})
        r.transcript({"delta": "Запиши задачу", "start_ms": 3000, "end_ms": 3500})
        self.assertEqual(r.text, "Запиши задачу")

    def test_assistant_reply_marks_new_turn(self):
        r = Review()
        r.transcript({"delta": "Найди номер отеля", "start_ms": 0, "end_ms": 500})
        r.assistant_transcript({"delta": "В каком городе?", "start_ms": 600, "end_ms": 1500})
        r.transcript({"delta": "В Москве", "start_ms": 1600, "end_ms": 1900})
        self.assertEqual(r.text, "В Москве")


class NaturalRequestsTests(unittest.TestCase):
    def test_conversational_prefixes_only(self):
        from personal.live_requests import natural_request
        self.assertEqual(natural_request("Слушай, можешь, пожалуйста, отправить Илье Рощину: «Да, буду!»"),
                         "Отправь Илье Рощину: «Да, буду!»")
        self.assertEqual(natural_request("Мне нужно, чтобы ты нашла номер отеля"),
                         "Найди номер отеля")
        self.assertEqual(natural_request("Давай запишем встречу на завтра в семь"),
                         "Запиши встречу на завтра в семь")
        for text in ("Можешь не отправлять сообщение", "Если можешь отправить сообщение",
                     "Он сказал: «Можешь написать Илье»", "Я хочу написать Илье",
                     "«Можешь написать Илье?»"):
            with self.subTest(text=text):
                self.assertEqual(natural_request(text), text)


class ReviewedSendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        import httpx
        from personal.engine import Engine
        from personal.store import Store
        from unittest.mock import AsyncMock
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "state.db")
        self.messenger = AsyncMock()
        self.messenger.send.return_value = {"message_id": 7}
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(AssertionError("Unexpected model request"))))
        self.engine = Engine(self.client, self.store, None, self.messenger, "test-key")
        self.store.bind_target("Илья Рощин", "telegram", "business:test:200")
        self.scope = "web:11111111-1111-4111-8111-111111111111"
        self.i = 0

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()
        self.temp.cleanup()

    async def turn(self, text):
        import uuid
        self.i += 1
        return await self.engine.run(f"{self.scope}:{uuid.UUID(int=self.i)}",
            text, conversation=self.scope, reviewed_live=True)

    async def test_complete_dictation_does_not_ask_again(self):
        result = await self.turn("Напиши Илье Рощину: «Буду в семь»")
        self.assertEqual(result.kind, "done")
        self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "Буду в семь")

    async def test_two_turn_dictation_uses_remembered_recipient(self):
        first = await self.turn("Напиши Илье Рощину")
        self.assertEqual(first.kind, "question")
        self.assertIn("Что передать", first.text)
        result = await self.turn("Буду в семь")
        self.assertEqual(result.kind, "done")
        self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "Буду в семь")

    async def test_polite_complete_request_sends_exact_dictation(self):
        result = await self.turn("Слушай, можешь, пожалуйста, отправить Илье Рощину: «Буду в семь!»")
        self.assertEqual(result.kind, "done")
        self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "Буду в семь!")

    async def test_polite_prefix_in_message_body_is_not_a_command(self):
        first = await self.turn("Напиши Илье Рощину")
        self.assertEqual(first.kind, "question")
        result = await self.turn("Можешь приехать в семь?")
        self.assertEqual(result.kind, "done")
        self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "Можешь приехать в семь?")

    async def test_surname_and_platform_in_natural_word_order(self):
        for phrase in (
            "Отправь сообщение в Телеграме: Рощин, завтра тренировка в шесть",
            "Отправь Рощину в Телеграме сообщение, что завтра тренировка в шесть",
            "Напиши Рощину: завтра тренировка в шесть",
            "Отправь сообщение в телеграмме Рощину: завтра тренировка в шесть",
        ):
            with self.subTest(phrase=phrase):
                self.messenger.reset_mock()
                preview = self.engine.reviewed_send_preview(phrase, conversation=self.scope)
                self.assertEqual(preview, {"recipient": "Илья Рощин", "platform": "telegram",
                                           "body": "завтра тренировка в шесть"})
                result = await self.turn(phrase)
                self.assertEqual(result.kind, "done")
                self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "завтра тренировка в шесть")

    async def test_two_people_with_same_surname_are_not_guessed(self):
        self.store.bind_target("Алексей Рощин", "telegram", "business:test:201")
        result = await self.turn("Отправь сообщение в Телеграме: Рощин, завтра тренировка")
        self.assertEqual(result.kind, "question")
        self.assertIn("Илья Рощин", result.text)
        self.assertIn("Алексей Рощин", result.text)
        self.messenger.send.assert_not_awaited()
        result = await self.turn("Илья Рощин")
        self.assertEqual(result.kind, "done")
        self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "завтра тренировка")

    async def test_surname_without_body_only_asks_for_body(self):
        result = await self.turn("Отправь сообщение Рощину в Telegram")
        self.assertEqual(result.kind, "question")
        self.assertIn("Что передать", result.text)
        result = await self.turn("Буду через час")
        self.assertEqual(result.kind, "done")
        self.messenger.send.assert_awaited_once_with("telegram", "business:test:200", "Буду через час")

    async def test_unknown_recipient_is_reported_not_repeated(self):
        result = await self.turn("Напиши Ивану Петрову: «Привет»")
        self.assertEqual(result.kind, "error")
        self.assertIn("Не нашла", result.text)
        self.messenger.send.assert_not_awaited()

    async def test_repeated_unanswered_question_stops(self):
        self.assertEqual((await self.turn("Напиши Илье Рощину")).kind, "question")
        second = await self.turn("Да")
        self.assertIn("Адресат уже выбран", second.text)
        third = await self.turn("Да")
        self.assertEqual(third.kind, "error")
        self.messenger.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
