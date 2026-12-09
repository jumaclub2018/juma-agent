import copy
import hashlib
import json
import unittest
from urllib.parse import parse_qs

import httpx

from personal.connectors import ACTION_MARKER, ConnectorError, GoogleCalendar, Messenger


CREDENTIALS = {
    "client_id": "test-client",
    "client_secret": "never-print-client-secret",
    "refresh_token": "never-print-refresh-token",
    "token": "test-access",
    "expiry": "2099-01-01T00:00:00Z",
}


def event(event_id="known-event", **changes):
    result = {
        "id": event_id,
        "summary": "Встреча",
        "start": {"dateTime": "2026-12-10T12:00:00+03:00", "timeZone": "Europe/Moscow"},
        "end": {"dateTime": "2026-12-10T13:00:00+03:00", "timeZone": "Europe/Moscow"},
        "etag": '"version-1"',
        "status": "confirmed",
        "description": "",
    }
    result.update(changes)
    return result


class ConnectorTests(unittest.IsolatedAsyncioTestCase):
    def make_calendar(self, handler, credentials=None):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return GoogleCalendar(client, json.dumps(credentials or CREDENTIALS))

    async def test_probe_refreshes_desktop_credentials_and_returns_no_event_data(self):
        calls = []

        def handler(request):
            calls.append(request)
            if request.url.host == "oauth2.googleapis.com":
                form = parse_qs(request.content.decode())
                self.assertEqual(form["grant_type"], ["refresh_token"])
                self.assertEqual(form["refresh_token"], [CREDENTIALS["refresh_token"]])
                return httpx.Response(200, json={"access_token": "refreshed", "expires_in": 3600})
            self.assertEqual(request.headers["Authorization"], "Bearer refreshed")
            self.assertNotIn("items", request.url.params["fields"])
            return httpx.Response(200, json={"kind": "calendar#events", "timeZone": "Europe/Moscow", "accessRole": "owner", "items": [{"summary": "Private"}]})

        config = {**CREDENTIALS, "expiry": "2000-01-01T00:00:00Z", "token_uri": "https://evil.invalid/steal"}
        calendar = self.make_calendar(handler, config)
        result = await calendar.probe()
        self.assertEqual(result["status"], "connected")
        self.assertTrue(result["can_write"])
        self.assertNotIn("items", result)
        self.assertNotIn("Private", str(result))
        self.assertEqual(calls[0].url.host, "oauth2.googleapis.com")
        await calendar.probe()
        self.assertEqual(sum(r.url.host == "oauth2.googleapis.com" for r in calls), 1)

    async def test_probe_handles_expired_access_without_leaking_provider_body(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(400, json={"error_description": CREDENTIALS["refresh_token"]})

        calendar = self.make_calendar(handler, {**CREDENTIALS, "expiry": "2000-01-01"})
        result = await calendar.probe()
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["can_write"])
        self.assertNotIn(CREDENTIALS["refresh_token"], str(result))
        self.assertEqual(len(calls), 1)

    async def test_missing_or_malformed_credentials_keep_the_application_running(self):
        def handler(request):
            self.fail("Invalid credentials must not trigger a network request")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        for raw in ("", "not-json", "null", "[]", "{}", '{"token":"private-token"}'):
            with self.subTest(raw=raw):
                calendar = GoogleCalendar(client, raw)
                self.assertIsInstance(calendar.config_error, ConnectorError)
                result = await calendar.probe()
                self.assertEqual(result["status"], "unavailable")
                self.assertFalse(result["can_write"])
                self.assertNotIn("private-token", str(result))
                with self.assertRaises(ConnectorError) as caught:
                    await calendar.list_events("2026-12-10", "2026-12-10")
                self.assertFalse(caught.exception.uncertain)

    async def test_list_has_inclusive_moscow_days_and_paginates_without_attendee_data(self):
        calls = []

        def handler(request):
            calls.append(request)
            self.assertEqual(request.url.params["timeMin"], "2026-12-10T00:00:00+03:00")
            self.assertEqual(request.url.params["timeMax"], "2026-12-12T00:00:00+03:00")
            self.assertEqual(request.url.params["singleEvents"], "true")
            if request.url.params.get("pageToken"):
                return httpx.Response(200, json={"items": [event("second")]})
            return httpx.Response(200, json={"items": [event("first", attendees=[{"email": "private@example.org"}]), event("gone", status="cancelled")], "nextPageToken": "next"})

        result = await self.make_calendar(handler).list_events("2026-12-10", "2026-12-11", "Встреча")
        self.assertEqual([x["id"] for x in result["events"]], ["first", "second"])
        self.assertTrue(result["events"][0]["has_attendees"])
        self.assertFalse(result["events"][1]["has_attendees"])
        self.assertNotIn("private@example.org", str(result))
        self.assertFalse(result["truncated"])
        self.assertEqual(len(calls), 2)

    async def test_create_uses_stable_id_and_independent_readback(self):
        calls, saved = [], {}

        def handler(request):
            calls.append(request)
            if request.method == "POST":
                saved.update(json.loads(request.content))
                self.assertEqual(request.url.params["sendUpdates"], "none")
                self.assertNotIn("attendees", saved)
                return httpx.Response(200, json=saved)
            self.assertEqual(request.url.path.split("/")[-1], saved["id"])
            actual = {**saved, "etag": '"new"'}
            # Google may normalize timestamps to UTC without changing the event.
            actual["start"] = {"dateTime": "2026-12-10T09:00:00Z"}
            return httpx.Response(200, json=actual)

        result = await self.make_calendar(handler).create_event("Встреча", "2026-12-10", "12:00", action_key="update-100:action-1")
        digest = hashlib.sha256(b"update-100:action-1").hexdigest()
        self.assertEqual(saved["id"], digest)
        self.assertEqual(saved["extendedProperties"]["private"][ACTION_MARKER], digest)
        self.assertEqual(result["status"], "created")
        self.assertEqual([r.method for r in calls], ["POST", "GET"])

    async def test_conflict_requires_matching_marker_and_requested_fields(self):
        for invalid in ("marker", "title", "time", "description"):
            with self.subTest(invalid=invalid):
                saved = {}

                def handler(request):
                    if request.method == "POST":
                        saved.update(json.loads(request.content))
                        return httpx.Response(409, json={"error": "duplicate"})
                    actual = copy.deepcopy(saved)
                    if invalid == "marker":
                        actual["extendedProperties"]["private"][ACTION_MARKER] = "different"
                    elif invalid == "title":
                        actual["summary"] = "Другая встреча"
                    elif invalid == "time":
                        actual["start"]["dateTime"] = "2026-12-10T14:00:00+03:00"
                    else:
                        actual["description"] = "changed"
                    return httpx.Response(200, json=actual)

                with self.assertRaises(ConnectorError) as caught:
                    await self.make_calendar(handler).create_event("Встреча", "2026-12-10", "12:00", action_key="stable")
                self.assertFalse(caught.exception.uncertain)

    async def test_matching_conflict_is_verified_as_already_created(self):
        saved = {}

        def handler(request):
            if request.method == "POST":
                saved.update(json.loads(request.content))
                return httpx.Response(409, json={})
            return httpx.Response(200, json=saved)

        result = await self.make_calendar(handler).create_event("Встреча", "2026-12-10", "12:00", action_key="stable")
        self.assertEqual(result["status"], "already_created")

    async def test_invalid_create_input_never_reaches_network(self):
        def handler(request):
            self.fail("Invalid input must not trigger a request")

        calendar = self.make_calendar(handler)
        bad = [
            {"action_key": ""}, {"duration_minutes": 0}, {"duration_minutes": 1441},
            {"duration_minutes": True}, {"date": "2026-02-31"}, {"time": "24:00"},
            {"date": "20261210"}, {"title": "  "},
        ]
        for changed in bad:
            with self.subTest(changed=changed):
                arguments = dict(title="Встреча", date="2026-12-10", time="12:00", action_key="key")
                arguments.update(changed)
                with self.assertRaises(ConnectorError):
                    await calendar.create_event(**arguments)

    async def test_create_timeout_is_uncertain_and_never_retried(self):
        calls = []

        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("sensitive provider detail", request=request)

        with self.assertRaises(ConnectorError) as caught:
            await self.make_calendar(handler).create_event("Встреча", "2026-12-10", "12:00", action_key="key")
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(len(calls), 1)

    async def test_successful_write_with_failed_readback_is_uncertain(self):
        calls = []

        def handler(request):
            calls.append(request)
            if request.method == "POST":
                return httpx.Response(200, json={})
            return httpx.Response(503, text=CREDENTIALS["client_secret"])

        with self.assertRaises(ConnectorError) as caught:
            await self.make_calendar(handler).create_event("Встреча", "2026-12-10", "12:00", action_key="key")
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn(CREDENTIALS["client_secret"], str(caught.exception))
        self.assertEqual([r.method for r in calls], ["POST", "GET"])

    async def test_patch_uses_etag_and_verifies_new_time(self):
        state = event()
        calls = []

        def handler(request):
            calls.append(request)
            if request.method == "PATCH":
                self.assertEqual(request.headers["If-Match"], '"version-1"')
                state.update(json.loads(request.content))
                state["etag"] = '"version-2"'
            return httpx.Response(200, json=state)

        result = await self.make_calendar(handler).patch_event("known-event", "2026-12-11", "14:30", 45)
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["event"]["end"], "2026-12-11T15:15:00+03:00")
        self.assertEqual([r.method for r in calls], ["GET", "PATCH", "GET"])

    async def test_patch_clears_all_day_date_fields(self):
        state = event(start={"date": "2026-12-10"}, end={"date": "2026-12-11"})

        def handler(request):
            if request.method == "PATCH":
                patch = json.loads(request.content)
                self.assertIsNone(patch["start"]["date"])
                self.assertIsNone(patch["end"]["date"])
                state.update(patch)
            return httpx.Response(200, json=state)

        result = await self.make_calendar(handler).patch_event("known-event", "2026-12-11", "14:30")
        self.assertEqual(result["status"], "updated")

    async def test_etag_conflict_is_not_retried(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(412, json={}) if request.method == "PATCH" else httpx.Response(200, json=event())

        with self.assertRaises(ConnectorError) as caught:
            await self.make_calendar(handler).patch_event("known-event", "2026-12-11", "14:30")
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual([r.method for r in calls], ["GET", "PATCH"])

    async def test_attendee_and_series_guards_prevent_patch_and_delete(self):
        for extra in ({"attendees": [{"email": "person@example.com"}]}, {"recurrence": ["RRULE:FREQ=WEEKLY"]}):
            for operation in ("patch", "delete"):
                with self.subTest(extra=extra, operation=operation):
                    calls = []

                    def handler(request):
                        calls.append(request)
                        return httpx.Response(200, json=event(**extra))

                    calendar = self.make_calendar(handler)
                    with self.assertRaises(ConnectorError):
                        if operation == "patch":
                            await calendar.patch_event("known-event", "2026-12-11", "14:30")
                        else:
                            await calendar.delete_event("known-event")
                    self.assertEqual([r.method for r in calls], ["GET"])

    async def test_delete_uses_etag_and_observes_absence(self):
        calls = []

        def handler(request):
            calls.append(request)
            if request.method == "DELETE":
                self.assertEqual(request.headers["If-Match"], '"version-1"')
                return httpx.Response(204)
            if len(calls) == 1:
                return httpx.Response(200, json=event())
            return httpx.Response(410)

        result = await self.make_calendar(handler).delete_event("known-event")
        self.assertEqual(result, {"status": "deleted", "event_id": "known-event"})
        self.assertEqual([r.method for r in calls], ["GET", "DELETE", "GET"])

    async def test_delete_existing_readback_does_not_claim_success(self):
        def handler(request):
            return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json=event())

        with self.assertRaises(ConnectorError) as caught:
            await self.make_calendar(handler).delete_event("known-event")
        self.assertTrue(caught.exception.uncertain)

    async def test_delete_rejects_changed_event_after_confirmation(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=event(etag='"new-version"'))

        with self.assertRaises(ConnectorError) as caught:
            await self.make_calendar(handler).delete_event("known-event", expected_etag='"confirmed-version"')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual([r.method for r in calls], ["GET"])

    async def test_event_id_path_injection_is_rejected_without_request(self):
        def handler(request):
            self.fail("Invalid IDs must not trigger a request")

        calendar = self.make_calendar(handler)
        for value in ("../else", "..", "https://evil.invalid", "id?query=yes"):
            with self.subTest(value=value), self.assertRaises(ConnectorError):
                await calendar.delete_event(value)

    async def test_read_only_probe_does_not_claim_write_access(self):
        calendar = self.make_calendar(lambda _: httpx.Response(200, json={"accessRole": "reader"}))
        self.assertFalse((await calendar.probe())["can_write"])


class MessengerTests(unittest.IsolatedAsyncioTestCase):
    def make_messenger(self, handler, max_token="max-secret"):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return Messenger(client, "123456:telegram-secret", max_token)

    async def test_telegram_sends_plain_text_to_explicit_chat(self):
        calls = []

        def handler(request):
            calls.append(request)
            self.assertEqual(request.url.host, "api.telegram.org")
            body = json.loads(request.content)
            self.assertEqual(body["chat_id"], "-100123")
            self.assertEqual(body["text"], "<b>Без разметки</b>")
            self.assertNotIn("parse_mode", body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 55}})

        result = await self.make_messenger(handler).send("telegram", -100123, "<b>Без разметки</b>")
        self.assertEqual(result["message_id"], "55")
        self.assertEqual(len(calls), 1)

    async def test_max_uses_current_host_plain_authorization_and_message_id(self):
        def handler(request):
            self.assertEqual(request.url.host, "platform-api2.max.ru")
            self.assertEqual(request.headers["Authorization"], "max-secret")
            self.assertEqual(request.url.params["chat_id"], "123")
            self.assertEqual(json.loads(request.content), {"text": "Приеду завтра"})
            return httpx.Response(200, json={"message": {"body": {"mid": "max-message"}}})

        result = await self.make_messenger(handler).send("max", "123", "Приеду завтра")
        self.assertEqual(result["message_id"], "max-message")

    async def test_message_timeout_is_uncertain_and_not_retried(self):
        calls = []

        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("123456:telegram-secret", request=request)

        with self.assertRaises(ConnectorError) as caught:
            await self.make_messenger(handler).send("telegram", 123, "Привет")
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn("telegram-secret", str(caught.exception))
        self.assertEqual(len(calls), 1)

    async def test_provider_rejection_does_not_expose_raw_details(self):
        def handler(request):
            return httpx.Response(200, json={"ok": False, "error_code": 403, "description": "telegram-secret"})

        with self.assertRaises(ConnectorError) as caught:
            await self.make_messenger(handler).send("telegram", 123, "Привет")
        self.assertFalse(caught.exception.uncertain)
        self.assertNotIn("telegram-secret", str(caught.exception))

    async def test_bad_success_payload_is_uncertain(self):
        with self.assertRaises(ConnectorError) as caught:
            await self.make_messenger(lambda _: httpx.Response(200, json={"ok": True})).send("telegram", 123, "Привет")
        self.assertTrue(caught.exception.uncertain)

    async def test_bad_chat_missing_max_and_oversize_never_send(self):
        def handler(request):
            self.fail("Invalid input must not trigger a request")

        messenger = self.make_messenger(handler, max_token="")
        for platform, chat, text in (("telegram", "https://evil.invalid", "Hi"), ("max", 123, "Hi"), ("telegram", True, "Hi"), ("telegram", 123, "x" * 4097), ("telegram", 123, " ")):
            with self.subTest(platform=platform, chat=chat), self.assertRaises(ConnectorError):
                await messenger.send(platform, chat, text)


if __name__ == "__main__":
    unittest.main()
