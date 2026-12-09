"""Use the owner's selected speech service, without changing voices on errors.

Only a provider name is kept in Store. Each remote backend owns its protected
credential file and performs its own explicit activation audition.
"""

from __future__ import annotations

from personal.speech import SpeechError


PROVIDER_STATE_KEY = "speech_provider"
PROVIDERS = frozenset({"piper", "elevenlabs", "yandex_speechkit"})


class SpeechRouter:
    def __init__(self, local, cloud, yandex=None, store=None):
        self.local = local
        self.cloud = cloud
        self.yandex = yandex
        self._store = store
        self._local_status = {"status": "not_checked", "backend": "piper"}
        self._selected = None
        self._selection_error = False
        if store is not None:
            try:
                saved = store.get_state(PROVIDER_STATE_KEY)
                if saved is not None:
                    if not isinstance(saved, str) or saved not in PROVIDERS:
                        raise ValueError()
                    self._selected = saved
                else:
                    # Remember the migration choice in this process, so a
                    # later configure followed by failed selection persistence
                    # cannot switch the current voice as a side effect.
                    self._selected = self._provider()
            except Exception:
                # Broken selection state must not silently activate a voice.
                self._selection_error = True

    @staticmethod
    def _canonical(provider):
        if provider == "local":
            return "piper"
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise SpeechError("Этот сервис озвучивания не поддерживается.")
        return provider

    def get_provider(self, provider):
        """Return a fixed, known backend; never resolve arbitrary providers."""
        name = self._canonical(provider)
        backend = {"piper": self.local, "elevenlabs": self.cloud,
                   "yandex_speechkit": self.yandex}[name]
        if backend is None:
            raise SpeechError("Этот сервис озвучивания пока недоступен.")
        return backend

    @staticmethod
    def _remote_status(backend, name):
        if backend is None:
            return {"backend": name, "status": "not_configured", "configured": False,
                    "enabled": False, "verified": False}
        return backend.config_status()

    @staticmethod
    def _was_enabled(status):
        return status.get("status") != "disabled" and bool(
            status.get("enabled") and status.get("configured")
            or status.get("status") == "unavailable")

    def _provider(self):
        if self._selection_error:
            raise SpeechError("Не удалось прочитать сохранённый выбор голоса. Выбери голос в настройках.")
        if self._selected is not None:
            return self._selected
        # Migration from the two-provider router preserves an existing explicit
        # ElevenLabs setup. A configured Yandex key is usable on a fresh setup.
        if self._was_enabled(self._remote_status(self.cloud, "elevenlabs")):
            return "elevenlabs"
        if self._was_enabled(self._remote_status(self.yandex, "yandex_speechkit")):
            return "yandex_speechkit"
        return "piper"

    def _remember(self, name):
        if self._store is not None:
            try:
                self._store.set_state(PROVIDER_STATE_KEY, name)
            except Exception:
                raise SpeechError("Не удалось сохранить выбор голоса. Попробуй ещё раз в настройках.") from None
        self._selected = name
        self._selection_error = False

    def select_provider(self, provider):
        """Select after a successful configure(), without making a TTS call."""
        name = self._canonical(provider)
        backend = self.get_provider(name)
        if name != "piper":
            status = backend.config_status()
            if not (status.get("configured") and status.get("enabled")
                    and status.get("verified") and status.get("status") == "ready"):
                raise SpeechError("Сначала подключи и проверь выбранный голос в настройках.")
        self._remember(name)
        return self.config_status()

    def config_status(self):
        cloud = self._remote_status(self.cloud, "elevenlabs")
        yandex = self._remote_status(self.yandex, "yandex_speechkit")
        base = {"cloud": cloud, "yandex": yandex,
                "default_setup_provider": "yandex_speechkit"}
        if self._selection_error:
            return {**base, "provider": "unavailable", "status": "unavailable",
                    "voice_name": "", "gender": "unverified", "can_speak": False}
        name = self._provider()
        status = {"piper": self._local_status, "elevenlabs": cloud,
                  "yandex_speechkit": yandex}[name]
        return {**base, "provider": name, "status": status.get("status", "unavailable"),
                "voice_name": "Ирина" if name == "piper" else status.get("voice_name") or "Женский голос",
                "gender": "female" if name == "piper" else status.get("gender", "unverified"),
                "can_speak": self.can_speak()}

    def can_speak(self):
        """Yandex can make its first request without a paid startup audition."""
        if self._selection_error:
            return False
        name = self._provider()
        if name == "piper":
            return self._local_status.get("status") == "ready"
        status = self._remote_status(self.yandex if name == "yandex_speechkit" else self.cloud, name)
        allowed = {"configured", "ready"} if name == "yandex_speechkit" else {"ready"}
        return bool(status.get("enabled") and status.get("configured") and status.get("status") in allowed)

    async def warmup(self):
        try:
            name = self._provider()
            backend = self.get_provider(name)
        except SpeechError:
            return {"status": "unavailable", "backend": "speech_router"}
        result = await backend.warmup()
        if name == "piper":
            self._local_status = result
        return result

    async def use_local(self):
        """Explicit local opt-in persists even if a remote key remains saved."""
        try:
            previous = self._provider()
        except SpeechError:
            previous = None
        if previous in {"elevenlabs", "yandex_speechkit"}:
            # Freeze the previous selection across a storage failure. Disabled
            # remote credentials must not become an implicit local fallback.
            self._selected = previous
            backend = self.cloud if previous == "elevenlabs" else self.yandex
            if backend is not None:
                await backend.disable()
        elif previous == "piper" and self.cloud is not None:
            # Preserve the old two-provider explicit-disable contract.
            await self.cloud.disable()
        self._remember("piper")
        self._local_status = await self.local.warmup()
        return self._local_status

    async def synthesize_wav(self, text):
        return await self.get_provider(self._provider()).synthesize_wav(text)

    async def synthesize(self, text):
        return await self.get_provider(self._provider()).synthesize(text)
