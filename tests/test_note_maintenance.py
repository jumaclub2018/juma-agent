import asyncio
import json
import tempfile
import types
import unittest
from pathlib import Path

import httpx

from personal.note_maintenance import maintain_working_note
from personal.store import Store
from personal.student_birthdays import StudentBirthdays


class NoteMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary.name) / "notes.sqlite3"
        self.store = Store(self.database)
        self.note = self.store.add_note("Участники", "1. Тестов Иван (полная оплата)", "maintenance-target")
        self.other = self.store.add_note("Другой список", "Личный текст без изменений", "untouched-note")
        self.requests = []

        def respond(request):
            self.requests.append(request)
            return httpx.Response(200, json={"students": [
                {"name": "Тестов Иван Сергеевич", "birthdate": "2014-03-02", "hall": "Учебный зал"}
            ], "truncated": False})

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.birthdays = StudentBirthdays(self.client, self.store, "https://club.example", "synthetic-token")
        self.raw = json.dumps({"id": "synthetic-format-once", "note_id": self.note["id"], "operation": "student_roster"})

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()
        self.temporary.cleanup()

    def reopen(self):
        self.store.close()
        self.store = Store(self.database)
        self.store.recover_interrupted()
        self.birthdays = StudentBirthdays(self.client, self.store, "https://club.example", "synthetic-token")

    async def test_updates_same_note_once_and_restart_preserves_later_owner_edit(self):
        result = await maintain_working_note(self.store, self.birthdays, self.raw)
        self.assertEqual(result["status"], "formatted")
        self.assertEqual(result["matched"], 1)
        changed = self.store.get_note(self.note["id"])
        self.assertEqual(changed["body"], "1. Тестов Иван Сергеевич — 02.03.2014")
        self.assertEqual(changed["title"], self.note["title"])
        self.assertEqual(self.store.get_note(self.other["id"]), self.other)
        self.assertEqual(len(self.store.find_notes()), 2)
        self.assertNotIn("Тестов", json.dumps(result, ensure_ascii=False))
        self.assertNotIn(self.note["id"], json.dumps(result))

        self.store.update_note(changed["id"], changed["title"], "Следующая правка владельца", changed["revision"])
        self.reopen()
        again = await maintain_working_note(self.store, self.birthdays, self.raw)
        self.assertEqual(again["status"], "already_completed")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.store.get_note(self.note["id"])["body"], "Следующая правка владельца")

    async def test_completed_service_is_replayed_after_interruption_with_original_revision(self):
        service = self.birthdays

        async def format_then_interrupt(*args):
            await service.format_note_roster(*args)
            # Simulate termination after the durable operation receipt but before
            # the deployment hook records completion.
            raise asyncio.CancelledError()

        interrupted = types.SimpleNamespace(format_note_roster=format_then_interrupt)
        with self.assertRaises(asyncio.CancelledError):
            await maintain_working_note(self.store, interrupted, self.raw)
        changed = self.store.get_note(self.note["id"])
        self.assertNotEqual(changed["revision"], self.note["revision"])
        self.reopen()
        result = await maintain_working_note(self.store, self.birthdays, self.raw)
        self.assertEqual(result["status"], "formatted")
        self.assertEqual(self.store.get_note(self.note["id"]), changed)
        self.assertEqual(self.store.get_note(self.other["id"]), self.other)
        self.assertEqual(len(self.requests), 1)

    async def test_missing_target_and_invalid_config_never_write_or_query_private_data(self):
        before = self.store.find_notes()
        missing = json.dumps({"id": "missing", "note_id": "ffffffffffffffff", "operation": "student_roster"})
        self.assertEqual(await maintain_working_note(self.store, self.birthdays, missing), {"status": "note_missing"})
        for raw in ("invalid-private-text", "[]", '{"body":"private text"}', self.raw[:-1],
                    json.dumps({"id": "unexpected", "note_id": self.note["id"], "operation": "delete_note"})):
            self.assertEqual(await maintain_working_note(self.store, self.birthdays, raw), {"status": "invalid_configuration"})
        self.assertEqual(self.store.find_notes(), before)
        self.assertEqual(self.requests, [])
