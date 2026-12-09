import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from personal.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "nested" / "state.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_queue_deduplicates_before_and_after_completion(self):
        update = {"update_id": 42, "message": {"text": "Сохрани идею"}}
        self.assertTrue(self.store.enqueue_update(update))
        self.assertFalse(self.store.enqueue_update(update))
        claimed = self.store.next_command()
        self.assertEqual(claimed, {"update_id": 42, "update": update, "status": "processing"})
        self.assertIsNone(self.store.next_command())
        self.store.set_command_status(42, "succeeded", "Сохранено")
        self.assertFalse(self.store.enqueue_update(update))
        self.assertEqual(self.store.recent_commands()[0]["detail"], "Сохранено")

    def test_claim_is_atomic_with_competing_connections(self):
        for i in range(24):
            self.store.enqueue_update({"update_id": i})
        def claim(_):
            connection = Store(self.path)
            try:
                return connection.next_command()["update_id"]
            finally:
                connection.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(claim, range(24)))
        self.assertEqual(set(ids), set(range(24)))
        self.assertIsNone(self.store.next_command())

    def test_recovery_marks_unknown_and_keeps_unstarted_work(self):
        self.store.enqueue_update({"update_id": 1})
        self.store.enqueue_update({"update_id": 2})
        self.store.next_command()
        self.assertEqual(self.store.start_action("send-1", "send", {"text": "Hello"})["status"], "new")
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.recover_interrupted(), [1])
        self.assertEqual(self.store.start_action("send-1", "send", {"text": "Hello"})["status"], "unknown")
        self.assertEqual(self.store.next_command()["update_id"], 2)

    def test_actions_reuse_exact_result_and_reject_key_collision(self):
        self.store.start_action("action-1", "calendar", {"title": "Встреча"})
        self.assertEqual(self.store.start_action("action-1", "calendar", {"title": "Встреча"})["status"], "running")
        self.store.finish_action("action-1", "succeeded", {"event_id": "event-5"})
        self.assertEqual(self.store.start_action("action-1", "calendar", {"title": "Встреча"}),
                         {"status": "succeeded", "result": {"event_id": "event-5"}})
        with self.assertRaises(ValueError):
            self.store.start_action("action-1", "calendar", {"title": "Другая"})

    def test_notes_and_tasks_are_durable_and_idempotent(self):
        note = self.store.add_note("ШКОЛА", "Рост на 10%", "note-1")
        self.assertEqual(self.store.add_note("Изменение не должно перезаписать", "другое", "note-1"), note)
        self.assertEqual(self.store.find_notes("школа")[0]["id"], note["id"])
        self.assertEqual(len(self.store.find_notes("10%")), 1)
        self.assertEqual(len(self.store.find_notes("_")), 0)
        task = self.store.add_task("Позвонить", "2026-12-10", "task-1")
        self.assertEqual(task, self.store.add_task("Другое", None, "task-1"))
        self.assertEqual(self.store.complete_task(task["id"])["status"], "completed")
        self.assertEqual(self.store.list_tasks(), [])
        self.assertEqual(len(self.store.list_tasks("completed")), 1)
        self.assertFalse(self.store.complete_task("missing")["ok"])
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.find_notes()[0], note)
        self.assertEqual(self.store.list_tasks("all")[0]["status"], "completed")

    def test_state_and_history_preserve_json_and_chronological_order(self):
        self.assertEqual(self.store.get_state("missing", {"x": 1}), {"x": 1})
        self.store.set_state("preference", {"silent": True, "name": "Егор"})
        self.store.save_message("user", "Текст")
        self.store.save_message("assistant", [{"type": "text", "text": "Ответ"}])
        self.assertEqual(self.store.history(1), [{"role": "assistant", "content": [{"type": "text", "text": "Ответ"}]}])
        self.assertEqual(self.store.history(2)[0]["content"], "Текст")
        self.assertEqual(self.store.history(0), [])
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get_state("preference")["name"], "Егор")

    def test_targets_match_unicode_case_and_are_platform_scoped(self):
        self.store.bind_target(" Тренер ", "telegram", -100123)
        self.store.bind_target("Тренер", "max", "456")
        self.assertEqual(self.store.resolve_target("ТРЕНЕР")["chat_id"], "-100123")
        self.assertEqual(self.store.resolve_target("тренер", "MAX")["chat_id"], "456")
        self.store.bind_target("тренер", "telegram", "789")
        self.assertEqual(self.store.resolve_target("Тренер")["chat_id"], "789")
        self.assertEqual(len(self.store.list_targets()), 2)
        self.assertIsNone(self.store.resolve_target("unknown"))

    def test_invalid_update_ids_are_not_accepted(self):
        for value in (None, True, "42", 1.5):
            with self.assertRaises(ValueError):
                self.store.enqueue_update({"update_id": value})


if __name__ == "__main__":
    unittest.main()
