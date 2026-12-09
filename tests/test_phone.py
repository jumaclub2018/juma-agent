"""Phone lookup tests use synthetic citations and never dial or search live."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from personal.connectors import ConnectorError
from personal.phone import call_page_url, normalize_phone, valid_call_contact
from personal.web_tools import WebTools


SOURCE = "https://hotel.example/contacts"
OTHER = "https://directory.example/other-hotel"
PHONE = "+74951234567"
CONTACT = {"name": "Тестовая гостиница", "address": "Москва, Тестовая улица, 1",
           "phone": PHONE, "source_url": SOURCE, "source_title": "Контакты гостиницы"}


def search_blocks(urls=(SOURCE,)):
    return [
        {"type": "server_tool_use", "id": "search-1", "name": "web_search", "input": {"query": "synthetic fixture"}},
        {"type": "web_search_tool_result", "tool_use_id": "search-1", "content": [
            {"type": "web_search_result", "url": url, "title": "Контакты гостиницы", "encrypted_content": "provider-fixture"}
            for url in urls]},
    ]


def citation(text="Телефон: +7 (495) 123-45-67", url=SOURCE):
    item = {"type": "web_search_result_location", "url": url, "title": "Контакты гостиницы", "encrypted_index": "fixture-index"}
    if text is not None:
        item["cited_text"] = text
    return item


class PhoneValueTests(unittest.TestCase):
    def test_normalizes_international_and_russian_numbers(self):
        for raw in [PHONE, "+7 (495) 123-45-67", "8 (495) 123-45-67", "84951234567", "+7 495 123–45–67"]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_phone(raw), PHONE)
        self.assertEqual(normalize_phone("+44 20 7946 0958"), "+442079460958")

    def test_rejects_dial_codes_extensions_schemes_and_non_ascii_digits(self):
        for raw in ["*100#", "+74951234567#", "+74951234567*123", "+74951234567,123",
                    "+74951234567;ext=123", "tel:+74951234567", "%2B74951234567",
                    "+7４９５１２３４５６７", "+04951234567", "+1234567", "+1234567890123456", None, 74951234567]:
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_phone(raw))

    def test_output_contact_rejects_untrusted_source_urls(self):
        for source in ["javascript:alert(1)", "tel:+74951234567", "http://127.0.0.1/", "https://u:p@hotel.example/", "https://hotel.example/?token=secret"]:
            with self.subTest(source=source):
                self.assertIsNone(valid_call_contact({**CONTACT, "source_url": source}))
        self.assertEqual(valid_call_contact(CONTACT), CONTACT)

    def test_call_landing_contains_canonical_phone_only_in_fragment(self):
        url = call_page_url("https://assistant.example", {**CONTACT, "name": "Гостиница & кафе"})
        parsed = urlsplit(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.path, "/call")
        self.assertEqual(parsed.query, "")
        values = parse_qs(parsed.fragment)
        self.assertEqual(values["phone"], [PHONE])
        self.assertEqual(values["name"], ["Гостиница & кафе"])
        self.assertEqual(values["source_url"], [SOURCE])

    def test_call_landing_rejects_http_or_non_origin_base(self):
        for origin in ["http://assistant.example", "https://assistant.example/path", "https://assistant.example/?x=1", "https://assistant.example/#x"]:
            with self.subTest(origin=origin):
                self.assertIsNone(call_page_url(origin, CONTACT))


class PhoneFinderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.reply = None

        def transport(request):
            self.requests.append(request)
            self.assertEqual(str(request.url), "https://api.anthropic.com/v1/messages")
            if self.reply is None:
                raise AssertionError("Unexpected provider request")
            return httpx.Response(200, json=self.reply)

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        self.web = WebTools(self.client, "synthetic-key")

    async def asyncTearDown(self):
        await self.client.aclose()

    def response(self, parsed=None, citations=None, blocks=None, raw=None):
        parsed = {"status": "ok", "contact": CONTACT} if parsed is None else parsed
        content = search_blocks() if blocks is None else blocks
        self.reply = {"stop_reason": "end_turn", "content": content + [{
            "type": "text", "text": json.dumps(parsed, ensure_ascii=False) if raw is None else raw,
            "citations": [citation()] if citations is None else citations,
        }]}

    async def find(self):
        return await self.web.find_business_phone("Тестовая гостиница", "Москва")

    async def test_accepts_matching_number_from_actual_search_citation(self):
        self.response()
        result = await self.find()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["call_contacts"], [CONTACT])
        self.assertTrue(result["read_only"])
        self.assertIn(PHONE, result["text"])
        payload = json.loads(self.requests[0].content)
        self.assertEqual({tool["name"] for tool in payload["tools"]}, {"web_search", "web_fetch"})
        self.assertEqual(len(self.requests), 1)

    async def test_missing_location_asks_without_using_search(self):
        result = await self.web.find_business_phone("Тестовая гостиница", " ")
        self.assertEqual(result["status"], "needs_location")
        self.assertEqual(result["call_contacts"], [])
        self.assertEqual(self.requests, [])

    async def test_invalid_queries_are_rejected_before_provider(self):
        for query, location in [(None, "Москва"), ("", "Москва"), ("x" * 401, "Москва"), ("Тест", None), ("Тест", "x" * 201)]:
            with self.subTest(query_type=type(query).__name__), self.assertRaises(ConnectorError):
                await self.web.find_business_phone(query, location)
        self.assertEqual(self.requests, [])

    async def test_number_only_in_model_answer_is_not_evidence(self):
        for excerpt in [None, "Тестовая гостиница находится в Москве.", "Телефон: +7 (495) 999-88-77"]:
            with self.subTest(excerpt=excerpt):
                self.response(citations=[citation(excerpt)])
                result = await self.find()
                self.assertEqual(result["status"], "not_found")
                self.assertEqual(result["call_contacts"], [])

    async def test_same_number_on_another_source_cannot_ground_contact(self):
        self.response(blocks=search_blocks((SOURCE, OTHER)), citations=[citation("Адрес: Москва", SOURCE), citation("Телефон: " + PHONE, OTHER)])
        result = await self.find()
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["call_contacts"], [])

    async def test_fabricated_citation_url_is_rejected(self):
        self.response(citations=[citation(url=OTHER)])
        with self.assertRaises(ConnectorError):
            await self.find()

    async def test_fetched_document_citation_is_grounded_to_document_url(self):
        blocks = [
            {"type": "server_tool_use", "id": "fetch-1", "name": "web_fetch", "input": {"url": SOURCE}},
            {"type": "web_fetch_tool_result", "tool_use_id": "fetch-1", "content": {
                "type": "web_fetch_result", "url": SOURCE,
                "content": {"type": "document", "title": "Контакты гостиницы", "source": {"type": "text", "data": "Телефон: " + PHONE}}}},
        ]
        self.response(blocks=blocks, citations=[{"type": "char_location", "document_index": 0,
            "start_char_index": 0, "end_char_index": 22, "cited_text": "Телефон: " + PHONE}])
        result = await self.find()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["call_contacts"][0]["source_url"], SOURCE)

    async def test_domestic_compact_phone_in_citation_is_recognized(self):
        self.response(citations=[citation("Телефон: 84951234567")])
        result = await self.find()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["call_contacts"][0]["phone"], PHONE)

    async def test_phone_is_not_joined_to_digits_on_next_line(self):
        self.response(citations=[citation("Телефон: +7 (495) 123-45-67\n123456, Москва")])
        result = await self.find()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["call_contacts"][0]["phone"], PHONE)

    async def test_adjacent_russian_numbers_are_not_joined(self):
        self.response(citations=[citation("Телефоны: +7 (495) 123-45-67 8 (800) 123-45-67")])
        result = await self.find()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["call_contacts"][0]["phone"], PHONE)

    async def test_prefix_of_a_longer_continuous_number_is_not_evidence(self):
        for longer in [PHONE + "8", PHONE + "123", "849512345671234"]:
            with self.subTest(longer=longer):
                self.response(citations=[citation("Телефон: " + longer)])
                result = await self.find()
                self.assertEqual(result["status"], "not_found")
                self.assertEqual(result["call_contacts"], [])

    async def test_ambiguity_never_returns_call_action_even_with_contact(self):
        self.response(parsed={"status": "ambiguous", "contact": CONTACT, "options": [
            {"name": "Тестовая гостиница Центр", "address": "Москва, улица А"},
            {"name": "Тестовая гостиница Парк", "address": "Москва, улица Б"}]})
        result = await self.find()
        self.assertEqual(result["status"], "ambiguous")
        self.assertIn("улица А", result["text"])
        self.assertEqual(result["call_contacts"], [])

    async def test_malformed_ambiguity_options_fail_safely(self):
        for options in [{"name": "Тест"}, 7, True, "Тест"]:
            with self.subTest(options=options):
                self.response(parsed={"status": "ambiguous", "options": options})
                result = await self.find()
                self.assertEqual(result["status"], "ambiguous")
                self.assertEqual(result["call_contacts"], [])

    async def test_dial_code_in_candidate_is_never_actionable(self):
        for phone in ["*100#", "+74951234567;ext=1", "+74951234567,123"]:
            with self.subTest(phone=phone):
                self.response(parsed={"status": "ok", "contact": {**CONTACT, "phone": phone}}, citations=[citation("Телефон: " + phone)])
                result = await self.find()
                self.assertEqual(result["call_contacts"], [])

    async def test_unstructured_model_response_does_not_create_call_contact(self):
        self.response(raw="Телефон организации: " + PHONE)
        result = await self.find()
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["call_contacts"], [])


@unittest.skipUnless(shutil.which("node"), "Node is required to exercise the actual landing-page script")
class CallLandingTests(unittest.TestCase):
    def test_actual_javascript_shows_number_and_never_navigates_on_load(self):
        root = Path(__file__).resolve().parents[1]
        script = r"""
const vm = require('vm'), fs = require('fs');
const script = fs.readFileSync(process.argv[1], 'utf8');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const result = cases.map(hash => {
  const nodes = {};
  const document = {getElementById(id) {
    if (!nodes[id]) nodes[id] = {hidden: ['call-button','call-source'].includes(id), textContent: '', href: '', click() { throw new Error('automatic click'); }};
    return nodes[id];
  }};
  const location = new Proxy({hash}, {set() {throw new Error('automatic navigation');}});
  vm.runInNewContext(script, {document,location,URL,URLSearchParams,window:{open() {throw new Error('automatic window');}}});
  return nodes;
});
process.stdout.write(JSON.stringify(result));
"""
        cases = ["#" + urlencode(CONTACT)] + ["#" + urlencode({**CONTACT, "phone": value}) for value in ["*100#", "+74951234567;ext=1", "tel:+74951234567", ""]]
        result = subprocess.run([shutil.which("node"), "-e", script, str(root / "web" / "call.js")],
            input=json.dumps(cases), text=True, capture_output=True, check=True, timeout=10)
        rendered = json.loads(result.stdout)
        self.assertEqual(rendered[0]["call-number"]["textContent"], PHONE)
        self.assertEqual(rendered[0]["call-button"]["href"], "tel:" + PHONE)
        self.assertFalse(rendered[0]["call-button"]["hidden"])
        self.assertEqual(rendered[0]["call-source"]["href"], SOURCE)
        for invalid in rendered[1:]:
            self.assertTrue(invalid["call-button"]["hidden"])
            self.assertEqual(invalid["call-button"]["href"], "")
        html = (root / "web" / "call.html").read_text()
        self.assertIn('content="telephone=no"', html)


if __name__ == "__main__":
    unittest.main()
