"""Choose only the owner's selected speech provider; never switch on failure."""

from __future__ import annotations


class SpeechRouter:
    def __init__(self, local, cloud):
        self.local = local
        self.cloud = cloud
        self._local_status = {"status": "not_checked", "backend": "piper"}

    def _uses_cloud(self):
        status = self.cloud.config_status()
        return status.get("status") != "disabled" and bool(
            status.get("enabled") and status.get("configured") or status.get("status") == "unavailable")

    def config_status(self):
        cloud = self.cloud.config_status()
        active = self._uses_cloud()
        return {"provider": "elevenlabs" if active else "piper",
                "status": cloud.get("status") if active else self._local_status.get("status"),
                "voice_name": (cloud.get("voice_name") or "Женский голос") if active else "Ирина",
                "gender": cloud.get("gender", "unverified") if active else "female",
                "cloud": cloud}

    async def warmup(self):
        if self._uses_cloud():
            return await self.cloud.warmup()
        self._local_status = await self.local.warmup()
        return self._local_status

    async def use_local(self):
        await self.cloud.disable()
        self._local_status = await self.local.warmup()
        return self._local_status

    async def synthesize_wav(self, text):
        return await (self.cloud if self._uses_cloud() else self.local).synthesize_wav(text)

    async def synthesize(self, text):
        return await (self.cloud if self._uses_cloud() else self.local).synthesize(text)
