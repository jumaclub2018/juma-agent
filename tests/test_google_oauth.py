import asyncio
import types
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch, AsyncMock

import httpx

from personal.connectors import ConnectorError
from personal.google_oauth import GoogleOAuth, SCOPE
from personal.store import Store


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.requested = []
        self.payload = {'refresh_token': 'test-refresh', 'scope': SCOPE}
        def request(req):
            self.requested.append(req)
            return httpx.Response(200, json=self.payload)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(request))
        self.bot = types.SimpleNamespace(store=self.store, client=self.client,
            calendar=types.SimpleNamespace(calendar_id='primary'), integration={},
            engine=types.SimpleNamespace(_run_lock=asyncio.Lock(), set_capabilities=lambda x: None))
        self.oauth = GoogleOAuth(self.bot, 'https://assistant.example')
        self.config = {'web': {'client_id': '12345678-example.apps.googleusercontent.com',
                              'client_secret': 'test-secret', 'redirect_uris': [self.oauth.redirect_uri]}}

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()

    def state(self):
        self.oauth.configure(self.config)
        return parse_qs(urlsplit(self.oauth.start()).query)['state'][0]

    def test_desktop_client_and_wrong_redirect_refused(self):
        with self.assertRaises(ConnectorError): self.oauth.configure({'installed': self.config['web']})
        bad = {'web': {**self.config['web'], 'redirect_uris': ['https://evil.example/callback']}}
        with self.assertRaises(ConnectorError): self.oauth.configure(bad)
        self.assertFalse(self.oauth.status()['configured'])

    def test_url_fixed_and_status_has_no_credentials(self):
        self.oauth.configure(self.config)
        self.assertEqual(set(self.oauth.status()), {'configured', 'redirect_uri'})
        url = urlsplit(self.oauth.start())
        self.assertEqual(url.netloc, 'accounts.google.com')
        self.assertNotIn('test-secret', url.query)
        self.assertEqual(parse_qs(url.query)['scope'], [SCOPE])

    async def test_invalid_or_reused_state_never_exchanges(self):
        result = await self.oauth.complete('x' * 43, 'code')
        self.assertFalse(result['ok'])
        state = self.state()
        self.assertFalse((await self.oauth.complete(state, error='access_denied'))['ok'])
        self.assertFalse((await self.oauth.complete(state, 'code'))['ok'])
        self.assertFalse(self.requested)

    async def test_success_updates_connector_and_saves_private_credentials(self):
        state = self.state()
        fake = types.SimpleNamespace(probe=AsyncMock(return_value={'status': 'connected'}))
        with patch('personal.google_oauth.GoogleCalendar', return_value=fake):
            result = await self.oauth.complete(state, 'a-code')
        self.assertTrue(result['ok'])
        self.assertIs(self.bot.calendar, fake)
        self.assertIs(self.bot.engine.calendar, fake)
        self.assertEqual(self.store.get_state('google_calendar_credentials')['refresh_token'], 'test-refresh')
        self.assertEqual(str(self.requested[0].url), 'https://oauth2.googleapis.com/token')
        self.assertNotIn('test-refresh', str(result))

    async def test_wrong_scope_and_missing_refresh_do_not_replace_calendar(self):
        old = self.bot.calendar
        self.payload = {'refresh_token': 'test-refresh', 'scope': 'openid'}
        self.assertFalse((await self.oauth.complete(self.state(), 'code'))['ok'])
        self.payload = {'scope': SCOPE}
        self.assertFalse((await self.oauth.complete(self.state(), 'code'))['ok'])
        self.assertIs(self.bot.calendar, old)
        self.assertIsNone(self.store.get_state('google_calendar_credentials'))

    async def test_failed_calendar_probe_does_not_replace_credentials(self):
        old = self.bot.calendar
        fake = types.SimpleNamespace(probe=AsyncMock(return_value={'status': 'unavailable'}))
        with patch('personal.google_oauth.GoogleCalendar', return_value=fake):
            result = await self.oauth.complete(self.state(), 'code')
        self.assertFalse(result['ok'])
        self.assertIs(self.bot.calendar, old)
        self.assertIsNone(self.store.get_state('google_calendar_credentials'))

    def test_unsafe_public_url_rejected(self):
        for value in ('http://assistant.example', 'https://assistant.example/evil', 'https://assistant.example?x=1'):
            with self.assertRaises(ValueError): GoogleOAuth(self.bot, value)

if __name__ == '__main__': unittest.main()
