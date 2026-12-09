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
        self.assertEqual(session["delegation"], {"type": "client"})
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


if __name__ == "__main__":
    unittest.main()
