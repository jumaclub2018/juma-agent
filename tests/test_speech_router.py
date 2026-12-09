import unittest
from unittest.mock import AsyncMock, Mock

from personal.cloud_speech import CloudSpeechError
from personal.speech import SpeechError
from personal.speech_router import PROVIDER_STATE_KEY, SpeechRouter
from personal.store import Store
from personal.yandex_speech import YandexSpeechError


class SpeechRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = {"status": "not_configured", "configured": False, "enabled": False,
                      "verified": False, "gender": "unverified", "voice_name": ""}
        self.local = Mock()
        self.local.warmup = AsyncMock(return_value={"status": "ready", "backend": "piper"})
        self.local.synthesize_wav = AsyncMock(return_value=b"local-wav")
        self.local.synthesize = AsyncMock(return_value=b"local-ogg")
        self.cloud = Mock()
        self.cloud.config_status = Mock(side_effect=lambda: dict(self.state))
        self.cloud.warmup = AsyncMock(side_effect=lambda: dict(self.state))
        self.cloud.synthesize_wav = AsyncMock(return_value=b"cloud-wav")
        self.cloud.synthesize = AsyncMock(return_value=b"cloud-ogg")
        async def disable():
            self.state.update(status="disabled", enabled=False, verified=False)
            return dict(self.state)
        self.cloud.disable = AsyncMock(side_effect=disable)
        self.router = SpeechRouter(self.local, self.cloud)

    def select_cloud(self):
        self.state.update(status="ready", configured=True, enabled=True,
                          verified=True, gender="female", voice_name="Selected female voice")

    def with_yandex(self, *, status="ready", store=None):
        self.yandex_state = {"status": status, "configured": True, "enabled": True,
                             "verified": status == "ready", "gender": "female", "voice_name": "Софья"}
        self.yandex = Mock()
        self.yandex.config_status = Mock(side_effect=lambda: dict(self.yandex_state))
        self.yandex.warmup = AsyncMock(side_effect=lambda: dict(self.yandex_state))
        self.yandex.synthesize_wav = AsyncMock(return_value=b"yandex-wav")
        self.yandex.synthesize = AsyncMock(return_value=b"yandex-ogg")
        async def disable():
            self.yandex_state.update(status="disabled", enabled=False, verified=False)
            return dict(self.yandex_state)
        self.yandex.disable = AsyncMock(side_effect=disable)
        self.router = SpeechRouter(self.local, self.cloud, self.yandex, store)
        return self.router

    def store(self):
        result = Store(":memory:")
        self.addCleanup(result.close)
        return result

    async def test_unconfigured_cloud_uses_local_without_external_requests(self):
        self.assertEqual((await self.router.warmup())["status"], "ready")
        self.assertEqual(await self.router.synthesize_wav("Ответ"), b"local-wav")
        self.assertEqual(self.router.config_status()["provider"], "piper")
        self.cloud.warmup.assert_not_awaited()
        self.cloud.synthesize_wav.assert_not_awaited()

    async def test_selected_cloud_routes_both_output_formats_to_same_provider(self):
        self.select_cloud()
        await self.router.warmup()
        self.assertEqual(await self.router.synthesize_wav("Ответ"), b"cloud-wav")
        self.assertEqual(await self.router.synthesize("Ответ"), b"cloud-ogg")
        status = self.router.config_status()
        self.assertEqual((status["provider"], status["voice_name"], status["gender"]),
                         ("elevenlabs", "Selected female voice", "female"))
        self.local.warmup.assert_not_awaited()
        self.local.synthesize_wav.assert_not_awaited()
        self.local.synthesize.assert_not_awaited()

    async def test_configured_but_unverified_voice_is_checked_by_cloud_never_local(self):
        self.state.update(status="configured", configured=True, enabled=True)
        self.cloud.synthesize_wav.side_effect = CloudSpeechError("voice_unavailable")
        with self.assertRaises(CloudSpeechError):
            await self.router.synthesize_wav("Ответ")
        self.assertEqual(self.router.config_status()["gender"], "unverified")
        self.local.synthesize_wav.assert_not_awaited()

    async def test_auth_quota_timeout_errors_never_fall_back_to_irina(self):
        self.select_cloud()
        for code in ("authentication_failed", "quota_limited", "request_timeout"):
            self.state.update(status="unavailable", last_error=code)
            self.cloud.synthesize_wav.side_effect = CloudSpeechError(code)
            self.cloud.synthesize.side_effect = CloudSpeechError(code)
            for operation in (self.router.synthesize_wav, self.router.synthesize):
                with self.assertRaises(CloudSpeechError): await operation("Ответ")
            self.assertEqual(self.router.config_status()["provider"], "elevenlabs")
        self.local.synthesize_wav.assert_not_awaited()
        self.local.synthesize.assert_not_awaited()

    async def test_invalid_stored_or_environment_config_is_failure_not_local_opt_in(self):
        for code in ("unsafe_storage", "invalid_key", "invalid_voice"):
            self.state.update(status="unavailable", configured=False, enabled=False, last_error=code)
            self.cloud.synthesize_wav.side_effect = CloudSpeechError(code)
            self.assertEqual(self.router.config_status()["provider"], "elevenlabs", code)
            self.assertEqual((await self.router.warmup())["status"], "unavailable")
            with self.assertRaises(CloudSpeechError): await self.router.synthesize_wav("Ответ")
        self.local.warmup.assert_not_awaited()
        self.local.synthesize_wav.assert_not_awaited()

    async def test_explicit_disable_switches_to_local_even_with_saved_credentials(self):
        self.select_cloud()
        result = await self.router.use_local()
        self.assertEqual(result["status"], "ready")
        self.cloud.disable.assert_awaited_once()
        self.local.warmup.assert_awaited_once()
        self.assertEqual(await self.router.synthesize_wav("Ответ"), b"local-wav")
        self.cloud.synthesize_wav.assert_not_awaited()
        self.assertEqual(self.router.config_status()["provider"], "piper")

    async def test_failed_disable_does_not_change_provider_or_start_local(self):
        self.select_cloud()
        self.cloud.disable.side_effect = CloudSpeechError("storage_unavailable")
        with self.assertRaises(CloudSpeechError): await self.router.use_local()
        self.local.warmup.assert_not_awaited()
        self.assertEqual(self.router.config_status()["provider"], "elevenlabs")

    async def test_local_error_does_not_enable_cloud_after_explicit_disable(self):
        self.state.update(status="disabled", configured=True, enabled=False)
        self.local.synthesize_wav.side_effect = SpeechError("Local unavailable")
        with self.assertRaises(SpeechError): await self.router.synthesize_wav("Ответ")
        self.cloud.synthesize_wav.assert_not_awaited()

    async def test_yandex_selects_both_formats_and_retains_legacy_status_fields(self):
        self.select_cloud()
        self.with_yandex()
        self.assertEqual(self.router.config_status()["provider"], "elevenlabs")
        self.router.select_provider("yandex_speechkit")
        self.assertEqual(await self.router.synthesize_wav("Ответ"), b"yandex-wav")
        self.assertEqual(await self.router.synthesize("Ответ"), b"yandex-ogg")
        result = self.router.config_status()
        self.assertEqual((result["provider"], result["voice_name"], result["gender"]),
                         ("yandex_speechkit", "Софья", "female"))
        self.assertEqual(result["default_setup_provider"], "yandex_speechkit")
        self.assertEqual(result["cloud"], self.state)
        self.assertEqual(result["yandex"], self.yandex_state)
        self.cloud.synthesize.assert_not_awaited()
        self.local.synthesize.assert_not_awaited()

    async def test_provider_selection_persists_only_name_and_survives_restart(self):
        store = self.store()
        self.select_cloud()
        self.with_yandex(store=store)
        self.router.select_provider("yandex_speechkit")
        self.assertEqual(store.get_state(PROVIDER_STATE_KEY), "yandex_speechkit")
        stored = [dict(row) for row in store._db.execute("SELECT key,value_json FROM state")]
        self.assertEqual(stored, [{"key": PROVIDER_STATE_KEY, "value_json": '"yandex_speechkit"'}])
        restored = SpeechRouter(self.local, self.cloud, self.yandex, store)
        self.assertEqual(restored.config_status()["provider"], "yandex_speechkit")
        self.assertEqual(await restored.synthesize_wav("Ответ"), b"yandex-wav")
        self.yandex.synthesize_wav.assert_awaited_once()
        self.cloud.synthesize_wav.assert_not_awaited()

    async def test_restart_configured_yandex_can_attempt_without_claiming_ready_or_spending_probe(self):
        store = self.store()
        store.set_state(PROVIDER_STATE_KEY, "yandex_speechkit")
        self.with_yandex(status="configured", store=store)
        result = await self.router.warmup()
        self.assertEqual(result["status"], "configured")
        self.assertTrue(self.router.can_speak())
        self.assertEqual(self.router.config_status()["status"], "configured")
        self.assertFalse(self.router.config_status()["yandex"]["verified"])
        self.yandex.synthesize_wav.assert_not_awaited()
        self.yandex.synthesize.assert_not_awaited()
        self.local.warmup.assert_not_awaited()
        self.cloud.warmup.assert_not_awaited()
        self.assertEqual(await self.router.synthesize_wav("Первый ответ"), b"yandex-wav")

    async def test_all_yandex_errors_keep_selected_provider_without_any_fallback(self):
        self.select_cloud()
        self.with_yandex()
        self.router.select_provider("yandex_speechkit")
        for code in ("authentication_failed", "quota_limited", "request_timeout"):
            self.yandex_state.update(status="unavailable", last_error=code)
            self.yandex.synthesize_wav.side_effect = YandexSpeechError(code)
            self.yandex.synthesize.side_effect = YandexSpeechError(code)
            for operation in (self.router.synthesize_wav, self.router.synthesize):
                with self.assertRaises(YandexSpeechError):
                    await operation("Ответ")
            self.assertEqual(self.router.config_status()["provider"], "yandex_speechkit")
            self.assertFalse(self.router.can_speak())
        self.local.synthesize_wav.assert_not_awaited()
        self.local.synthesize.assert_not_awaited()
        self.cloud.synthesize_wav.assert_not_awaited()
        self.cloud.synthesize.assert_not_awaited()

    async def test_explicit_local_choice_is_persistent_even_if_elevenlabs_remains_enabled(self):
        store = self.store()
        self.select_cloud()
        self.with_yandex(store=store)
        self.router.select_provider("yandex_speechkit")
        await self.router.use_local()
        self.yandex.disable.assert_awaited_once()
        self.cloud.disable.assert_not_awaited()
        self.assertEqual(store.get_state(PROVIDER_STATE_KEY), "piper")
        restored = SpeechRouter(self.local, self.cloud, self.yandex, store)
        await restored.warmup()
        self.assertEqual(restored.config_status()["provider"], "piper")
        self.assertTrue(restored.can_speak())
        self.assertEqual(await restored.synthesize("Ответ"), b"local-ogg")
        self.cloud.synthesize.assert_not_awaited()

    async def test_select_provider_requires_successful_audition_and_known_backend(self):
        store = self.store()
        store.set_state(PROVIDER_STATE_KEY, "piper")
        self.with_yandex(status="configured", store=store)
        self.assertIs(self.router.get_provider("yandex_speechkit"), self.yandex)
        self.assertIs(self.router.get_provider("elevenlabs"), self.cloud)
        self.assertIs(self.router.get_provider("piper"), self.local)
        self.assertIs(self.router.get_provider("local"), self.local)
        for provider in ("https://example.org/tts", "unknown", None, {}, []):
            with self.assertRaises(SpeechError):
                self.router.get_provider(provider)
            with self.assertRaises(SpeechError):
                self.router.select_provider(provider)
        with self.assertRaises(SpeechError):
            self.router.select_provider("yandex_speechkit")
        self.assertEqual(store.get_state(PROVIDER_STATE_KEY), "piper")
        self.yandex.synthesize_wav.assert_not_awaited()
        self.yandex.warmup.assert_not_awaited()

    async def test_persisted_missing_provider_is_unavailable_without_switching_voice(self):
        store = self.store()
        store.set_state(PROVIDER_STATE_KEY, "yandex_speechkit")
        router = SpeechRouter(self.local, self.cloud, store=store)
        self.assertEqual(router.config_status()["provider"], "yandex_speechkit")
        self.assertFalse(router.can_speak())
        self.assertEqual((await router.warmup())["status"], "unavailable")
        with self.assertRaises(SpeechError):
            await router.synthesize_wav("Ответ")
        self.local.synthesize_wav.assert_not_awaited()
        self.cloud.synthesize_wav.assert_not_awaited()
        # An explicit local choice can repair a release without that optional backend.
        await router.use_local()
        self.assertEqual(store.get_state(PROVIDER_STATE_KEY), "piper")
        self.assertEqual(await router.synthesize_wav("Ответ"), b"local-wav")

    async def test_bad_persisted_selection_fails_closed_and_can_be_repaired_explicitly(self):
        store = self.store()
        store.set_state(PROVIDER_STATE_KEY, {"unexpected": "secret not echoed"})
        self.with_yandex(store=store)
        self.assertEqual(self.router.config_status()["status"], "unavailable")
        self.assertFalse(self.router.can_speak())
        with self.assertRaises(SpeechError) as caught:
            await self.router.synthesize("Ответ")
        self.assertNotIn("secret", str(caught.exception))
        self.router.select_provider("yandex_speechkit")
        self.assertEqual(store.get_state(PROVIDER_STATE_KEY), "yandex_speechkit")
        self.assertTrue(self.router.can_speak())

    async def test_selection_storage_failure_keeps_previous_voice_and_safe_error(self):
        store = self.store()
        store.set_state(PROVIDER_STATE_KEY, "elevenlabs")
        self.select_cloud()
        self.with_yandex(store=store)
        store.set_state = Mock(side_effect=OSError("secret disk detail"))
        with self.assertRaises(SpeechError) as caught:
            self.router.select_provider("yandex_speechkit")
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(self.router.config_status()["provider"], "elevenlabs")
        self.assertEqual(await self.router.synthesize_wav("Ответ"), b"cloud-wav")
        self.yandex.synthesize_wav.assert_not_awaited()

    async def test_failed_first_selection_does_not_change_the_migration_choice(self):
        store = self.store()
        self.with_yandex(store=store)
        self.yandex_state.update(configured=False, enabled=False, status="not_configured", verified=False)
        router = SpeechRouter(self.local, self.cloud, self.yandex, store)
        self.assertEqual(router.config_status()["provider"], "piper")
        # A backend.configure() audition succeeds before the Store write fails.
        self.yandex_state.update(configured=True, enabled=True, status="ready", verified=True)
        store.set_state = Mock(side_effect=OSError("secret disk detail"))
        with self.assertRaises(SpeechError):
            router.select_provider("yandex_speechkit")
        self.assertEqual(router.config_status()["provider"], "piper")
        self.assertEqual(await router.synthesize_wav("Ответ"), b"local-wav")
        self.yandex.synthesize_wav.assert_not_awaited()

    async def test_local_selection_storage_failure_does_not_start_local_or_other_provider(self):
        store = self.store()
        self.select_cloud()
        self.with_yandex(store=store)
        self.router.select_provider("yandex_speechkit")
        store.set_state = Mock(side_effect=OSError("secret detail"))
        with self.assertRaises(SpeechError):
            await self.router.use_local()
        self.assertEqual(self.router.config_status()["provider"], "yandex_speechkit")
        self.assertEqual(self.router.config_status()["status"], "disabled")
        self.assertFalse(self.router.can_speak())
        self.local.warmup.assert_not_awaited()
        self.cloud.warmup.assert_not_awaited()

    async def test_explicitly_selected_disabled_remote_never_selects_another_backend(self):
        self.select_cloud()
        self.with_yandex()
        self.router.select_provider("yandex_speechkit")
        self.yandex_state.update(status="disabled", enabled=False)
        self.yandex.synthesize.side_effect = YandexSpeechError("disabled")
        self.assertFalse(self.router.can_speak())
        with self.assertRaises(YandexSpeechError):
            await self.router.synthesize("Ответ")
        self.assertEqual(self.router.config_status()["provider"], "yandex_speechkit")
        self.cloud.synthesize.assert_not_awaited()
        self.local.synthesize.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
