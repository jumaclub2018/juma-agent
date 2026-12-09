import unittest
from unittest.mock import AsyncMock, Mock

from personal.cloud_speech import CloudSpeechError
from personal.speech import SpeechError
from personal.speech_router import SpeechRouter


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


if __name__ == "__main__":
    unittest.main()
