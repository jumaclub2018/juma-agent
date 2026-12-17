import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx

from personal.connectors import ConnectorError
from personal.engine import Engine
from personal.store import NoteConflictError, NoteNotFoundError, Store
from personal.student_birthdays import StudentBirthdays, name_matches, parse_list, verified_date


class NameAndListTests(unittest.TestCase):
    def test_exact_words_order_and_patronymic(self):
        self.assertTrue(name_matches("Семёнов Фёдор", "Федор  СЕМЕНОВ Иванович"))
        self.assertFalse(name_matches("Семёнов Фёдор", "Семёнов Фёдосий"))
        self.assertFalse(name_matches("Семёнов Фёдор", "Семёнов Ф."))
        self.assertFalse(name_matches("Семёнов", "Семёнов Фёдор"))
        self.assertFalse(name_matches("Иванов Иван Иванов", "Иванов Иван Ильич"))

    def test_real_dates_only(self):
        self.assertEqual(verified_date("2012-02-29"), "2012-02-29")
        self.assertEqual(verified_date("29.02.2012"), "2012-02-29")
        for value in ("2011-02-29", "2039-01-01", "1890-01-01", "05/02/2014", "2014-1-2", 4, None):
            self.assertIsNone(verified_date(value))

    def test_parse_keeps_payment_whitespace_and_newlines(self):
        body = "Список:\r\n\r\n1. Семёнов Фёдор ( полная оплата )  \r\n2) Петрова Мария\r\n"
        parsed = parse_list(body)
        self.assertEqual([x["name"] for x in parsed], ["Семёнов Фёдор", "Петрова Мария"])
        self.assertEqual(parsed[0]["base"], "1. Семёнов Фёдор ( полная оплата )")
        self.assertEqual(parsed[0]["space"], "  ")
        self.assertEqual(parsed[0]["newline"], "\r\n")

    def test_payment_date_is_not_treated_as_existing_birthday(self):
        parsed = parse_list("1. Петрова Мария (оплата 11.12.2026)\n2. Иванов Иван — 01.02.2011")
        self.assertFalse(parsed[0]["manual_date"])
        self.assertTrue(parsed[1]["manual_date"])


class BirthdayServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "notes.sqlite3")
        self.requests = []
        self.rows = [{"name": "Федор Семенов Иванович", "birthdate": "2012-02-29", "hall": "Зал A"}]
        self.status = 200
        self.payload = None
        self.on_request = None

        def transport(request):
            self.requests.append(request)
            if self.on_request:
                self.on_request()
            return httpx.Response(self.status, json=self.payload if self.payload is not None else
                                  {"students": self.rows, "truncated": False})

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        self.service = StudentBirthdays(self.client, self.store, "https://club.example", "secret-connector-test")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()
        self.temp.cleanup()

    def note(self, body="1. Семёнов Фёдор (полная оплата)", key="seed"):
        return self.store.add_note("Участники", body, key)

    async def enrich(self, note, key="fill"):
        return await self.service.enrich_note(note["id"], note["revision"], key)

    async def test_fill_preserves_original_content_and_sends_only_names(self):
        note = self.note("Кто едет:\r\n1. Семёнов Фёдор ( полная оплата )  \r\n2. Петрова Мария (предоплата)\r\n")
        result = await self.enrich(note)
        self.assertEqual(result["note"]["body"],
                         "Кто едет:\r\n1. Семёнов Фёдор ( полная оплата ) — дата рождения: 29.02.2012  \r\n"
                         "2. Петрова Мария (предоплата) — дата рождения не найдена\r\n")
        self.assertEqual(result["summary"], {"matched": 1, "missing": 1, "ambiguous": 0, "invalid": 0, "existing": 0, "total": 2})
        self.assertEqual(json.loads(self.requests[0].content), {"names": ["Семёнов Фёдор", "Петрова Мария"]})
        self.assertEqual(self.requests[0].headers["Authorization"], "Bearer secret-connector-test")
        self.assertEqual(self.service.status()["status"], "ready")
        self.assertNotIn("secret", json.dumps(self.service.status()))

    async def test_same_action_replays_without_lookup_or_second_write(self):
        note = self.note()
        first = await self.enrich(note)
        self.assertEqual(await self.enrich(note), first)
        self.assertEqual(len(self.requests), 1)

    async def test_refresh_replaces_only_previous_generated_annotation(self):
        first = await self.enrich(self.note())
        self.rows[0]["birthdate"] = "2012-03-01"
        second = await self.enrich(first["note"], "fill-again")
        self.assertEqual(second["note"]["body"], "1. Семёнов Фёдор (полная оплата) — дата рождения: 01.03.2012")
        self.assertEqual(second["summary"]["matched"], 1)

    async def test_previous_missing_can_be_filled(self):
        self.rows = []
        first = await self.enrich(self.note())
        self.rows = [{"name": "Семенов Федор", "birthdate": "2012-03-01", "hall": "Зал A"}]
        second = await self.enrich(first["note"], "fill-again")
        self.assertNotIn("не найдена", second["note"]["body"])
        self.assertEqual(second["summary"]["matched"], 1)

    async def test_manual_date_is_preserved_and_not_sent_to_source(self):
        note = self.note("1. Семёнов Фёдор — 01.01.2011\n2. Петрова Мария (предоплата)")
        result = await self.enrich(note)
        self.assertTrue(result["note"]["body"].startswith("1. Семёнов Фёдор — 01.01.2011\n"))
        self.assertEqual(result["summary"]["existing"], 1)
        self.assertEqual(json.loads(self.requests[0].content), {"names": ["Петрова Мария"]})

    async def test_manual_change_of_generated_date_is_not_overwritten(self):
        first = await self.enrich(self.note())
        changed = self.store.update_note(first["note"]["id"], first["note"]["title"],
            first["note"]["body"].replace("29.02.2012", "01.01.2010"), first["note"]["revision"])
        second = await self.enrich(changed, "manual")
        self.assertIn("01.01.2010", second["note"]["body"])
        self.assertEqual(second["summary"]["existing"], 1)
        self.assertEqual(len(self.requests), 1)

    async def test_payment_edit_does_not_break_generated_annotation_refresh(self):
        first = await self.enrich(self.note())
        changed = self.store.update_note(first["note"]["id"], first["note"]["title"],
            first["note"]["body"].replace("полная оплата", "предоплата"), first["note"]["revision"])
        second = await self.enrich(changed, "refresh")
        self.assertEqual(second["summary"]["matched"], 1)
        self.assertEqual(second["note"]["body"].count("дата рождения:"), 1)
        self.assertIn("предоплата", second["note"]["body"])

    async def test_duplicate_names_never_pick_first_row(self):
        self.rows.append({"name": "Семёнов Фёдор Петрович", "birthdate": "2014-01-01", "hall": "Зал Б"})
        result = await self.enrich(self.note())
        self.assertEqual(result["summary"]["ambiguous"], 1)
        self.assertIn("несколько совпадений", result["note"]["body"])
        self.assertNotIn("2012", result["note"]["body"])
        self.assertNotIn("2014", result["note"]["body"])

    async def test_missing_and_invalid_source_dates_are_explicit(self):
        self.rows = [{"name": "Семёнов Фёдор", "hall": "Зал A", "birthdate": "2011-02-29"},
                     {"name": "Петрова Мария", "hall": "Зал A", "birthdate": None}]
        result = await self.enrich(self.note("1. Семёнов Фёдор\n2. Петрова Мария"))
        self.assertEqual(result["summary"]["invalid"], 1)
        self.assertEqual(result["summary"]["missing"], 1)

    async def test_unrelated_rows_do_not_enter_results(self):
        self.rows.append({"name": "Иванов Иван", "birthdate": "2001-01-01", "hall": "Зал C"})
        result = await self.enrich(self.note())
        self.assertNotIn("Иванов Иван", json.dumps(result, ensure_ascii=False))

    async def test_truncated_result_never_updates_note(self):
        note = self.note()
        self.payload = {"students": self.rows, "truncated": True}
        with self.assertRaises(ConnectorError):
            await self.enrich(note)
        self.assertEqual(self.store.get_note(note["id"]), note)

    async def test_provider_error_and_redirect_never_update_or_leak_details(self):
        for index, code in enumerate((302, 401, 503)):
            self.status = code
            self.payload = {"error": "sensitive-database-details"}
            note = self.note(key=f"error-{index}")
            with self.assertRaises(ConnectorError) as raised:
                await self.enrich(note, f"error-action-{index}")
            self.assertNotIn("sensitive", str(raised.exception))
            self.assertEqual(self.store.get_note(note["id"]), note)

    async def test_changed_note_after_network_read_is_not_overwritten(self):
        note = self.note()
        def edit():
            self.store.update_note(note["id"], note["title"], note["body"] + "\nПримечание владельца", note["revision"])
        self.on_request = edit
        with self.assertRaises(NoteConflictError):
            await self.enrich(note)
        self.assertTrue(self.store.get_note(note["id"])["body"].endswith("Примечание владельца"))
        self.assertNotIn("дата рождения:", self.store.get_note(note["id"])["body"])

    async def test_unknown_note_and_old_revision_do_not_contact_source(self):
        with self.assertRaises(NoteNotFoundError):
            await self.service.enrich_note("missing", "f" * 64, "missing")
        note = self.note()
        with self.assertRaises(NoteConflictError):
            await self.service.enrich_note(note["id"], "f" * 64, "stale")
        self.assertEqual(self.requests, [])

    async def test_unconfigured_and_non_https_fail_closed(self):
        for url in ("", "http://club.example", "https://user:pass@club.example", "https://club.example?token=bad"):
            service = StudentBirthdays(self.client, self.store, url, "token")
            self.assertEqual(service.status()["status"], "not_configured")
            with self.assertRaises(ConnectorError):
                await service.lookup(["Семенов Федор"])
        self.assertEqual(self.requests, [])

    async def test_probe_verifies_ready_payload_not_any_http_200(self):
        self.payload = {"status": "ready", "source": "juma_students"}
        self.assertEqual((await self.service.probe())["status"], "ready")
        self.payload = {"status": "ready", "source": "unrelated"}
        self.assertEqual((await self.service.probe())["status"], "unavailable")
        self.payload = "An HTML login page"
        self.assertEqual((await self.service.probe())["status"], "unavailable")

    async def test_roster_uses_verified_full_names_and_removes_all_comments(self):
        self.rows.append({"name": "Петрова Мария", "birthdate": "2013-04-05", "hall": "Зал A"})
        note = self.note("Участники поездки:\n1. Семёнов Фёдор (полная оплата)\n2. Петрова Мария (предоплата)\nПримечание об оплате")
        result = await self.service.format_note_roster(note["id"], note["revision"], "roster")
        self.assertEqual(result["note"]["body"],
            "1. Семенов Федор Иванович — 29.02.2012\n2. Петрова Мария — 05.04.2013")
        self.assertEqual(result["note"]["id"], note["id"])
        self.assertEqual(result["note"]["title"], note["title"])
        self.assertEqual(result["summary"], {"total": 2, "matched": 2, "missing_patronymic": 1,
                                             "missing": 0, "ambiguous": 0, "invalid": 0})
        self.assertEqual(len(self.store.find_notes()), 1)

    async def test_roster_refreshes_source_and_clears_previous_annotation_metadata(self):
        enriched = await self.enrich(self.note())
        note = enriched["note"]
        result = await self.service.format_note_roster(note["id"], note["revision"], "roster")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(result["summary"]["missing_patronymic"], 0)
        self.assertEqual(self.store.get_state(f"birthdays:note:{note['id']}"), [])
        self.assertNotIn("оплата", result["note"]["body"])
        self.assertEqual(result["note"]["body"].count("29.02.2012"), 1)
        refreshed = await self.enrich(result["note"], "after-roster")
        self.assertEqual(refreshed["note"]["body"], result["note"]["body"])
        self.assertEqual(refreshed["summary"]["existing"], 1)

    async def test_roster_same_action_replays_without_second_read(self):
        note = self.note()
        first = await self.service.format_note_roster(note["id"], note["revision"], "roster")
        second = await self.service.format_note_roster(note["id"], note["revision"], "roster")
        self.assertEqual(first, second)
        self.assertEqual(len(self.requests), 1)

    async def test_roster_all_or_nothing_for_missing_ambiguous_invalid(self):
        for index, row in enumerate((None,
                {"name": "Петрова Мария", "birthdate": "2011-02-29", "hall": "Зал B"},
                {"name": "Семенов Федор Петрович", "birthdate": "2013-01-01", "hall": "Зал B"})):
            self.rows = [{"name": "Федор Семенов Иванович", "birthdate": "2012-02-29", "hall": "Зал A"}]
            if row:
                self.rows.append(row)
            note = self.note("1. Семёнов Фёдор (полная оплата)\n2. Петрова Мария", key=f"source-{index}")
            with self.assertRaises(ConnectorError):
                await self.service.format_note_roster(note["id"], note["revision"], f"roster-{index}")
            self.assertEqual(self.store.get_note(note["id"]), note)

    async def test_roster_does_not_drop_unparseable_numbered_row(self):
        note = self.note("1. Семёнов Фёдор\n2. ???")
        with self.assertRaises(ConnectorError):
            await self.service.format_note_roster(note["id"], note["revision"], "roster")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.store.get_note(note["id"]), note)

    async def test_roster_concurrent_edit_keeps_new_owner_content(self):
        note = self.note()
        self.on_request = lambda: self.store.update_note(note["id"], note["title"],
            note["body"] + "\nПримечание владельца", note["revision"])
        with self.assertRaises(NoteConflictError):
            await self.service.format_note_roster(note["id"], note["revision"], "roster")
        self.assertTrue(self.store.get_note(note["id"])["body"].endswith("Примечание владельца"))


class NoteStoreTests(unittest.TestCase):
    def test_compare_and_set_across_connections_and_metadata_survive_restart(self):
        with tempfile.TemporaryDirectory() as path:
            filename = Path(path) / "notes.sqlite3"
            one, two = Store(filename), Store(filename)
            try:
                note = one.add_note("Список", "1. Петрова Мария", "seed")
                result = two.update_note(note["id"], "Новый заголовок", note["body"], note["revision"],
                                         birthday_metadata=[{"name": ["петрова", "мария"], "tail": "test"}])
                with self.assertRaises(NoteConflictError):
                    one.update_note(note["id"], note["title"], "Старое изменение", note["revision"])
                self.assertEqual(one.get_note(note["id"]), result)
            finally:
                one.close()
                two.close()
            restarted = Store(filename)
            try:
                self.assertEqual(restarted.get_note(note["id"]), result)
                self.assertEqual(restarted.get_state(f"birthdays:note:{note['id']}")[0]["tail"], "test")
            finally:
                restarted.close()


class NoteEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.note = self.store.add_note("Поездка", "1. Петрова Мария", "seed")
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
        self.engine = Engine(self.client, self.store, Mock(), Mock(), "test")
        self.engine.birthdays.enrich_note = AsyncMock(return_value={"note": self.note, "summary": {"matched": 1}})
        self.engine.birthdays.format_note_roster = AsyncMock(return_value={"note": self.note, "summary": {"matched": 1}})
        self.args = {"note_id": self.note["id"], "expected_revision": self.note["revision"]}

    async def asyncTearDown(self):
        self.store.close()
        await self.client.aclose()

    async def execute(self, text, tool="enrich_note_birthdays", notes=None, args=None):
        return await self.engine._execute(1, text, tool, args or self.args, {}, {}, notes=notes)

    async def test_must_find_note_in_current_command(self):
        with self.assertRaises(ConnectorError):
            await self.execute("Добавь даты рождения в поездку")
        self.engine.birthdays.enrich_note.assert_not_called()

    async def test_owner_request_and_found_note_allow_enrichment(self):
        notes = {}
        await self.engine._execute(1, "Добавь даты рождения в поездку", "find_notes", {"query": "Поездка"}, {}, {}, notes=notes)
        result = await self.execute("Добавь даты рождения в поездку", notes=notes)
        self.assertEqual(result["summary"]["matched"], 1)
        self.engine.birthdays.enrich_note.assert_awaited_once()

    async def test_quoted_note_commands_do_not_authorize_mutation(self):
        with self.assertRaises(ConnectorError):
            await self.execute('Прочитай: "Добавь даты рождения в поездку"', notes={self.note["id"]: self.note})
        self.engine.birthdays.enrich_note.assert_not_called()

    async def test_negative_command_and_unrelated_mutation_are_rejected(self):
        for text in ("Не добавь даты рождения в поездку", "Не надо добавлять даты рождения, обнови мне экран", "Обнови расписание в поездке"):
            with self.assertRaises(ConnectorError):
                await self.execute(text, notes={self.note["id"]: self.note})
        self.engine.birthdays.enrich_note.assert_not_called()

    async def test_ambiguous_notes_require_owner_selection(self):
        other = self.store.add_note("Вторая поездка", "1. Сидоров Петр", "other")
        with self.assertRaises(ConnectorError):
            await self.execute("Добавь даты рождения в список", notes={x["id"]: x for x in (self.note, other)})
        self.engine.birthdays.enrich_note.assert_not_called()

    async def test_model_cannot_invent_dates_via_generic_note_edit(self):
        with self.assertRaises(ConnectorError):
            await self.execute("Добавь даты рождения в поездку", tool="update_note", notes={self.note["id"]: self.note},
                               args={**self.args, "title": self.note["title"], "body": "1. Петрова Мария — 01.01.2000"})
        self.assertEqual(self.store.get_note(self.note["id"]), self.note)

    async def test_generic_edit_preserves_note_identity(self):
        result = await self.execute("Добавь в поездку строку Сидоров Петр", tool="update_note", notes={self.note["id"]: self.note},
                                    args={**self.args, "title": self.note["title"], "body": self.note["body"] + "\n2. Сидоров Петр"})
        self.assertEqual(result["id"], self.note["id"])
        self.assertEqual(len(self.store.find_notes()), 1)

    async def test_roster_tool_requires_explicit_clean_fio_and_dates_request(self):
        for text in ("Добавь даты рождения в поездку", "Оформи список поездки", "Оставь ФИО в поездке",
                     "Убери оплату из поездки", "Оставь в поездке ФИО и даты рождения", 
                     "Не удаляй комментарии. Оставь только ФИО и даты рождения"):
            with self.assertRaises(ConnectorError):
                await self.execute(text, tool="format_student_roster", notes={self.note["id"]: self.note})
        self.engine.birthdays.format_note_roster.assert_not_called()

    async def test_roster_tool_accepts_only_grounded_selected_note(self):
        with self.assertRaises(ConnectorError):
            await self.execute("Оставь в поездке только ФИО и даты рождения", tool="format_student_roster")
        self.engine.birthdays.format_note_roster.assert_not_called()
        await self.execute("Оставь в поездке только ФИО и даты рождения", tool="format_student_roster",
                           notes={self.note["id"]: self.note})
        self.engine.birthdays.format_note_roster.assert_awaited_once()

    async def test_roster_tool_handles_spelled_out_fio_and_cleanup(self):
        await self.execute("Убери комментарии из поездки, оставь фамилию имя отчество и дату рождения",
                           tool="format_student_roster", notes={self.note["id"]: self.note})
        self.engine.birthdays.format_note_roster.assert_awaited_once()

    async def test_roster_quoted_commands_do_not_grant_cleanup_permission(self):
        with self.assertRaises(ConnectorError):
            await self.execute('Прочитай: "Оставь только ФИО и даты рождения"', tool="format_student_roster",
                               notes={self.note["id"]: self.note})
        self.engine.birthdays.format_note_roster.assert_not_called()


if __name__ == "__main__":
    unittest.main()
