import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from personal.notes_bootstrap import import_working_note
from personal.store import Store
from personal.student_birthdays import StudentBirthdays


class WorkingNoteImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.birthdays = type("Directory", (), {})()
        self.birthdays.enrich_note = AsyncMock(return_value={
            "summary": {"total": 1, "matched": 1, "missing": 0, "ambiguous": 0, "invalid": 0}})
        self.payload = {"id": "synthetic-trip", "title": "Учебный список",
                        "body": "1. Тестов Иван (оплачено)", "birthdays": True}

    def tearDown(self):
        self.store.close()

    async def run_import(self):
        return await import_working_note(self.store, self.birthdays, json.dumps(self.payload))

    async def test_one_time_import_and_no_duplicate_on_restart(self):
        first = await self.run_import()
        again = await self.run_import()
        self.assertEqual(first["status"], "imported_enriched")
        self.assertEqual(again["status"], "already_imported")
        self.assertEqual(len(self.store.find_notes()), 1)
        self.birthdays.enrich_note.assert_awaited_once()

    async def test_missing_source_preserves_import_for_retry(self):
        self.birthdays.enrich_note.side_effect = RuntimeError("synthetic secret provider error")
        result = await self.run_import()
        self.assertEqual(result, {"status": "imported_source_pending"})
        self.assertEqual(self.store.find_notes()[0]["body"], self.payload["body"])
        self.birthdays.enrich_note.side_effect = None
        self.assertEqual((await self.run_import())["status"], "imported_enriched")
        self.assertEqual(len(self.store.find_notes()), 1)

    async def test_does_not_overwrite_owner_edits_after_pending_import(self):
        self.birthdays.enrich_note.side_effect = RuntimeError()
        await self.run_import()
        note = self.store.find_notes()[0]
        self.store.update_note(note["id"], note["title"], "Владелец изменил список", note["revision"])
        self.assertEqual((await self.run_import())["status"], "existing_note_kept")
        self.assertEqual(self.store.find_notes()[0]["body"], "Владелец изменил список")
        self.birthdays.enrich_note.assert_awaited_once()

    async def test_changed_payload_with_same_id_does_not_add_or_replace(self):
        await self.run_import()
        self.payload["body"] = "Другой список"
        self.assertEqual((await self.run_import())["status"], "configuration_changed")
        self.assertEqual(len(self.store.find_notes()), 1)
        self.assertNotEqual(self.store.find_notes()[0]["body"], self.payload["body"])

    async def test_invalid_configuration_does_not_log_or_save_private_text(self):
        for raw in ("invalid secret", "[]", '{"body":"private text"}', "x" * 65000):
            self.assertEqual(await import_working_note(self.store, self.birthdays, raw),
                             {"status": "invalid_configuration"})
        self.assertEqual(self.store.find_notes(), [])
        self.birthdays.enrich_note.assert_not_awaited()

    async def test_empty_configuration_is_noop(self):
        self.assertEqual(await import_working_note(self.store, self.birthdays, ""), {"status": "not_requested"})
        self.assertEqual(self.store.find_notes(), [])

    async def test_real_lookup_retries_after_restart_without_duplicate_note(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store.close()
        database = Path(temporary.name) / "assistant.sqlite3"
        self.store = Store(database)
        calls = []

        def respond(request):
            calls.append(json.loads(request.content))
            if len(calls) == 1:
                return httpx.Response(503, json={"error": "temporarily unavailable"})
            return httpx.Response(200, json={"students": [
                {"name": "Тестов Иван Сергеевич", "hall": "Учебный зал", "birthdate": "2014-03-02"}
            ], "truncated": False})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.birthdays = StudentBirthdays(client, self.store, "https://club.example", "synthetic-token")
            self.assertEqual((await self.run_import())["status"], "imported_source_pending")
            original = self.store.find_notes()[0]
            self.assertEqual(original["body"], self.payload["body"])

            self.store.close()
            self.store = Store(database)
            self.store.recover_interrupted()
            self.birthdays = StudentBirthdays(client, self.store, "https://club.example", "synthetic-token")
            result = await self.run_import()
            self.assertEqual(result["status"], "imported_enriched")
            self.assertEqual(result["matched"], 1)
            notes = self.store.find_notes()
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0]["id"], original["id"])
            self.assertEqual(notes[0]["body"], self.payload["body"] + " — дата рождения: 02.03.2014")
            self.assertEqual(calls, [{"names": ["Тестов Иван"]}] * 2)

            self.store.close()
            self.store = Store(database)
            self.birthdays = StudentBirthdays(client, self.store, "https://club.example", "synthetic-token")
            self.assertEqual((await self.run_import())["status"], "already_imported")
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(self.store.find_notes()), 1)

    async def test_real_lookup_cannot_overwrite_owner_edit_during_import(self):
        def respond(request):
            note = self.store.find_notes()[0]
            self.store.update_note(note["id"], note["title"], "1. Тестов Иван (владелец изменил оплату)", note["revision"])
            return httpx.Response(200, json={"students": [
                {"name": "Тестов Иван", "hall": "Учебный зал", "birthdate": "2014-03-02"}
            ], "truncated": False})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.birthdays = StudentBirthdays(client, self.store, "https://club.example", "synthetic-token")
            self.assertEqual((await self.run_import())["status"], "imported_source_pending")
            self.assertEqual((await self.run_import())["status"], "existing_note_kept")
        self.assertEqual(self.store.find_notes()[0]["body"], "1. Тестов Иван (владелец изменил оплату)")
