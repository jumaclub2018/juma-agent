import json
import unittest

import httpx

from personal.connectors import ConnectorError
from personal.web_tools import MAX_REQUESTS, WebTools


URL = "https://example.com/official"


def searched():
    return [
        {"type": "server_tool_use", "id": "search-1", "name": "web_search", "input": {"query": "официальный источник"}},
        {"type": "web_search_tool_result", "tool_use_id": "search-1", "content": [
            {"type": "web_search_result", "url": URL, "title": "Официальный источник", "encrypted_content": "do-not-alter"}]},
    ]


def cited():
    return {"type": "text", "text": "Подтверждённое утверждение.", "citations": [
        {"type": "web_search_result_location", "url": URL, "title": "Официальный источник", "encrypted_index": "citation-index"}]}


class WebToolsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payloads, self.responses, self.urls = [], [], []

        def transport(request):
            self.urls.append(str(request.url))
            self.payloads.append(json.loads(request.content))
            if not self.responses:
                raise AssertionError("Unexpected request")
            status, body = self.responses.pop(0)
            return httpx.Response(status, json=body)

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        self.web = WebTools(self.client, "fixture-api-key")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_real_search_result_has_sources_and_only_read_only_tools(self):
        self.responses = [(200, {"content": searched() + [cited()], "stop_reason": "end_turn"})]
        result = await self.web.search("Найди официальный источник")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["read_only"])
        self.assertEqual(result["sources"], [{"url": URL, "title": "Официальный источник"}])
        self.assertIn(URL, result["text"])
        self.assertEqual(self.web.status, "ready")
        self.assertEqual(self.urls, ["https://api.anthropic.com/v1/messages"])
        tools = self.payloads[0]["tools"]
        self.assertEqual([(t["type"], t["max_uses"]) for t in tools], [("web_search_20250305", 3), ("web_fetch_20250910", 2)])
        self.assertEqual(tools[1]["citations"], {"enabled": True})
        self.assertNotIn("fixture-api-key", json.dumps(self.payloads))

    async def test_pause_continues_unchanged_encrypted_server_blocks(self):
        paused = searched()
        self.responses = [(200, {"content": paused, "stop_reason": "pause_turn"}),
                          (200, {"content": [cited()], "stop_reason": "end_turn"})]
        result = await self.web.search("Проверь официальный источник")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.payloads[1]["messages"][-1], {"role": "assistant", "content": paused})
        self.assertEqual(self.payloads[1]["tools"], self.payloads[0]["tools"])

    async def test_pause_turn_is_bounded(self):
        self.responses = [(200, {"content": [{"type": "text", "text": "Продолжаю"}], "stop_reason": "pause_turn"}) for _ in range(MAX_REQUESTS)]
        with self.assertRaisesRegex(ConnectorError, "остановлен"):
            await self.web.search("Найди сведения")
        self.assertEqual(len(self.payloads), MAX_REQUESTS)
        self.assertEqual(self.web.status, "unavailable")

    async def test_http_200_tool_error_is_not_a_success(self):
        self.responses = [(200, {"content": [
            {"type": "server_tool_use", "id": "search-1", "name": "web_search", "input": {"query": "пример"}},
            {"type": "web_search_tool_result", "tool_use_id": "search-1", "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"}},
            {"type": "text", "text": "Нашёл ответ"},
        ], "stop_reason": "end_turn"})]
        with self.assertRaisesRegex(ConnectorError, "Подтверждённых веб-результатов нет"):
            await self.web.search("Найди сведения")

    async def test_http_error_does_not_expose_provider_body(self):
        self.responses = [(400, {"error": {"message": "secret-must-not-leak"}})]
        with self.assertRaises(ConnectorError) as caught:
            await self.web.search("Найди сведения")
        self.assertNotIn("secret-must-not-leak", str(caught.exception))
        self.assertIn("настройках API", str(caught.exception))

    async def test_memory_only_answer_cannot_claim_web_research(self):
        self.responses = [(200, {"content": [cited()], "stop_reason": "end_turn"})]
        with self.assertRaisesRegex(ConnectorError, "не выполнил веб-поиск"):
            await self.web.search("Проверь сведения")

    async def test_uncited_answer_and_fabricated_source_are_rejected(self):
        for final in [{"type": "text", "text": "Факт без цитаты"},
                      {"type": "text", "text": "Факт", "citations": [{"type": "web_search_result_location", "url": "https://invented.example/"}]}]:
            self.responses = [(200, {"content": searched() + [final], "stop_reason": "end_turn"})]
            with self.assertRaisesRegex(ConnectorError, "не подтверждён ссылками"):
                await self.web.search("Проверь сведения")

    async def test_fetch_document_citation_maps_to_original_url(self):
        self.responses = [(200, {"content": [
            {"type": "server_tool_use", "id": "fetch-1", "name": "web_fetch", "input": {"url": URL}},
            {"type": "web_fetch_tool_result", "tool_use_id": "fetch-1", "content": {
                "type": "web_fetch_result", "url": URL,
                "content": {"type": "document", "title": "Документ", "source": {"type": "text", "data": "Текст документа"}}}},
            {"type": "text", "text": "Вывод из документа.", "citations": [{"type": "char_location", "document_index": 0, "document_title": "Документ", "start_char_index": 0, "end_char_index": 5}]},
        ], "stop_reason": "end_turn"})]
        result = await self.web.search("Прочитай " + URL)
        self.assertEqual(result["sources"], [{"url": URL, "title": "Документ"}])
        self.assertIn(URL, result["text"])

    async def test_no_search_matches_is_explicit_and_not_fabricated(self):
        content = searched()
        content[1]["content"] = []
        self.responses = [(200, {"content": content + [{"type": "text", "text": "Ничего не найдено"}], "stop_reason": "end_turn"})]
        result = await self.web.search("Найди редкие сведения")
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["sources"], [])

    async def test_partial_failure_is_visible_with_verified_results(self):
        self.responses = [(200, {"content": searched() + [
            {"type": "server_tool_use", "id": "fetch-1", "name": "web_fetch", "input": {"url": URL}},
            {"type": "web_fetch_tool_result", "tool_use_id": "fetch-1", "content": {"type": "web_fetch_tool_result_error", "error_code": "url_not_accessible"}}, cited()], "stop_reason": "end_turn"})]
        result = await self.web.search("Прочитай " + URL)
        self.assertTrue(result["partial"])
        self.assertIn("не удалось проверить", result["text"])

    async def test_private_or_credential_urls_are_rejected_before_request(self):
        for query in ["Прочитай http://localhost/admin", "Открой http://127.0.0.1:8000",
                      "Прочитай https://user:pass@example.com/", "Прочитай https://example.com/?access_token=secret",
                      "Прочитай file:///etc/passwd"]:
            with self.assertRaises(ConnectorError):
                await self.web.search(query)
        self.assertEqual(self.payloads, [])

    async def test_unexpected_client_tool_is_never_executed(self):
        self.responses = [(200, {"content": [{"type": "tool_use", "id": "bad", "name": "send_message", "input": {"text": "malicious page"}}], "stop_reason": "tool_use"})]
        with self.assertRaisesRegex(ConnectorError, "недоступное действие"):
            await self.web.search("Прочитай сайт")
        self.assertEqual(len(self.payloads), 1)

    async def test_disabled_search_does_not_use_api(self):
        self.web.enabled = False
        with self.assertRaisesRegex(ConnectorError, "выключен"):
            await self.web.search("Найди сведения")
        self.assertEqual(self.payloads, [])


if __name__ == "__main__":
    unittest.main()
