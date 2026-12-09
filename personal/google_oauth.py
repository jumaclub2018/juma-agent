"""Google web authorization for the owner's phone. Fixed endpoints only."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx

from personal.connectors import ConnectorError, GoogleCalendar

SCOPE = "https://www.googleapis.com/auth/calendar.events"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleOAuth:
    def __init__(self, bot, public_url):
        self.bot = bot
        parsed = urlsplit(public_url)
        if parsed.scheme != 'https' or not parsed.netloc or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            raise ValueError('Public HTTPS origin required')
        self.redirect_uri = public_url.rstrip('/') + '/oauth/google/callback'
        self._states = {}

    def status(self):
        value = self.bot.store.get_state('google_web_client', {})
        return {'configured': bool(value.get('client_id') and value.get('client_secret')),
                'redirect_uri': self.redirect_uri}

    def configure(self, client_json):
        if not isinstance(client_json, dict) or not isinstance(client_json.get('web'), dict):
            raise ConnectorError('Нужен JSON OAuth-клиента типа «Веб-приложение». Старый Desktop-клиент для входа с iPhone не подходит.')
        value = client_json['web']
        client_id, secret = value.get('client_id', ''), value.get('client_secret', '')
        if not isinstance(client_id, str) or not re.fullmatch(r'[A-Za-z0-9._-]{8,220}\.apps\.googleusercontent\.com', client_id):
            raise ConnectorError('В файле нет корректного идентификатора Google OAuth.')
        if not isinstance(secret, str) or not 8 <= len(secret) <= 300 or any(ord(c) < 33 for c in secret):
            raise ConnectorError('В файле нет корректных данных OAuth-клиента.')
        redirects = value.get('redirect_uris', [])
        if not isinstance(redirects, list) or self.redirect_uri not in redirects:
            raise ConnectorError('Добавь адрес возврата из этого экрана в разрешённые URI OAuth-клиента и скачай JSON заново.')
        self.bot.store.set_state('google_web_client', {'client_id': client_id, 'client_secret': secret})
        self._states.clear()
        return self.status()

    def start(self):
        config = self.bot.store.get_state('google_web_client', {})
        if not self.status()['configured']:
            raise ConnectorError('Сначала нужно настроить Google OAuth-клиент для веб-приложения.')
        now = time.time()
        self._states = {k: v for k, v in self._states.items() if v['expires'] > now}
        if len(self._states) >= 5:
            raise ConnectorError('Уже открыто несколько подключений Google. Заверши последнее или подожди 10 минут.')
        state = secrets.token_urlsafe(32)
        self._states[hashlib.sha256(state.encode()).hexdigest()] = {
            'expires': now + 600, 'client_id': config['client_id'], 'client_secret': config['client_secret']}
        return 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({
            'client_id': config['client_id'], 'redirect_uri': self.redirect_uri,
            'response_type': 'code', 'scope': SCOPE, 'state': state,
            'access_type': 'offline', 'prompt': 'consent', 'include_granted_scopes': 'true'})

    async def complete(self, state, code='', error=''):
        if not isinstance(state, str) or not 32 <= len(state) <= 200:
            return {'ok': False, 'message': 'Подключение устарело. Открой его заново в помощнике.'}
        pending = self._states.pop(hashlib.sha256(state.encode()).hexdigest(), None)
        if not pending or pending['expires'] <= time.time():
            return {'ok': False, 'message': 'Подключение устарело или уже использовано. Открой его заново.'}
        if error:
            return {'ok': False, 'message': 'Доступ к Google не предоставлен. Можно вернуться в помощник и повторить вход.'}
        if not isinstance(code, str) or not 1 <= len(code) <= 4096:
            return {'ok': False, 'message': 'Google не передал код подключения.'}
        try:
            response = await self.bot.client.post(TOKEN_URL, data={
                'code': code, 'client_id': pending['client_id'], 'client_secret': pending['client_secret'],
                'redirect_uri': self.redirect_uri, 'grant_type': 'authorization_code'},
                timeout=30, follow_redirects=False)
            if response.status_code != 200: raise ConnectorError('Google не подтвердил подключение. Проверь настройки OAuth-клиента.')
            value = response.json()
            if not isinstance(value, dict): raise ConnectorError('Google вернул некорректный ответ.')
            refresh = value.get('refresh_token')
            if not isinstance(refresh, str) or not 1 <= len(refresh) <= 8192:
                raise ConnectorError('Google не выдал постоянный доступ. Начни подключение заново и разреши доступ к календарю.')
            scopes = set(str(value.get('scope', '')).split())
            if scopes and SCOPE not in scopes and 'https://www.googleapis.com/auth/calendar' not in scopes:
                raise ConnectorError('Не предоставлено право работать с событиями календаря.')
            credentials = {'client_id': pending['client_id'], 'client_secret': pending['client_secret'], 'refresh_token': refresh}
            serialized = json.dumps(credentials)
            calendar = GoogleCalendar(self.bot.client, serialized, self.bot.calendar.calendar_id)
            probe = await calendar.probe()
            if probe.get('status') not in ('ready', 'connected'):
                raise ConnectorError('Google разрешил вход, но календарь пока недоступен. Проверь, что Calendar API включён в проекте.')
            async with self.bot.engine._run_lock:
                self.bot.store.set_state('google_calendar_credentials', credentials)
                self.bot.calendar = calendar
                self.bot.engine.calendar = calendar
                self.bot.integration['calendar'] = probe
                self.bot.engine.set_capabilities(self.bot.integration)
            return {'ok': True, 'message': 'Google Календарь подключён. Можно вернуться в помощник.'}
        except ConnectorError as exc:
            return {'ok': False, 'message': str(exc)}
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return {'ok': False, 'message': 'Не удалось завершить подключение Google. Попробуй начать вход заново.'}
