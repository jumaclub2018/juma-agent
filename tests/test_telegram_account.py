"""Owner-bound onboarding and effects, using no live Telegram account/network."""
import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from personal.telegram_account import TelegramAccount, TelegramAccountError, _send_request


OWNER = 12345678
API_HASH = "ab" * 16
PHONE = "+79990001122"


def obj(name, **values):
    result = type(name, (), {})()
    result.__dict__.update(values)
    return result


def user(peer_id, first="Илья", last="Рощин", username=""):
    return obj("User", id=peer_id, first_name=first, last_name=last,
               access_hash=peer_id * 123, username=username, bot=False)


def provider_error(name, **values):
    result = type(name, (Exception,), {})("SECRET provider detail: password code phone hash")
    result.__dict__.update(values)
    return result


class FakeClient:
    def __init__(self):
        self.connected = False
        self.owner = user(OWNER, "Егор", "Владелец")
        self.me = None
        self.session = SimpleNamespace(save=lambda: "PRIVATE_SESSION")
        self.calls = []
        self.sent = []
        self.dialogs = [user(21, username="ilya_test")]
        self.twofa = False
        self.code_error = None
        self.send_error = None
        self.logout_error = None
        self.directory_error = None
        self.receipt = None
        self.send_entered = asyncio.Event()
        self.send_gate = None
        self.iterations = 0

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.calls.append("connect")
        self.connected = True

    async def disconnect(self):
        self.calls.append("disconnect")
        self.connected = False

    async def get_me(self):
        self.calls.append("get_me")
        return self.me

    async def send_code_request(self, phone, **kwargs):
        self.calls.append("send_code")
        if self.code_error:
            raise self.code_error
        return SimpleNamespace(phone_code_hash="PRIVATE_CODE_HASH")

    async def sign_in(self, *, code=None, password=None, **kwargs):
        self.calls.append("password" if password is not None else "code")
        if code == "00000":
            raise provider_error("PhoneCodeInvalidError")
        if password == "WRONG_PASSWORD":
            raise provider_error("PasswordHashInvalidError")
        if self.twofa and password is None:
            raise provider_error("SessionPasswordNeededError")
        self.me = self.owner
        return self.me

    def iter_dialogs(self, **kwargs):
        self.iterations += 1
        self.dialog_options = kwargs

        async def generate():
            for entity in self.dialogs:
                yield SimpleNamespace(entity=entity, message="PRIVATE MESSAGE MUST NOT BE READ OR STORED")
            if self.directory_error:
                raise self.directory_error
        return generate()

    async def __call__(self, request):
        self.calls.append("send")
        self.sent.append(request)
        self.send_entered.set()
        if self.send_gate is not None:
            await self.send_gate.wait()
        if self.send_error:
            raise self.send_error
        return self.receipt or obj("UpdateShortSentMessage", id=77, out=True)

    async def log_out(self):
        self.calls.append("log_out")
        self.me = None
        if self.logout_error:
            raise self.logout_error
        return True


class AccountTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "account.json"
        self.client = FakeClient()
        self.factories = []

        def factory(session, api_id, api_hash, **options):
            self.factories.append((session, api_id, api_hash, options))
            return self.client
        self.factory = factory
        self.account = TelegramAccount(
            self.path, OWNER, client_factory=factory,
            request_factory=lambda entry, text, random_id: SimpleNamespace(
                entry=dict(entry), text=text, random_id=random_id),
            request_timeout=0.1,
        )

    async def asyncTearDown(self):
        await self.account.close()
        self.tmp.cleanup()

    async def configure(self):
        return await self.account.configure_app(12345, API_HASH)

    async def login(self):
        await self.configure()
        await self.account.start_login(PHONE)
        return await self.account.submit_code("12345")

    async def test_unconfigured_has_no_network_or_catalog(self):
        self.assertEqual(self.account.status()["status"], "not_configured")
        self.assertEqual(await self.account.connect(), self.account.status())
        self.assertEqual(self.account.directory_targets(), [])
        self.assertEqual(self.account.find_recipients("Илья Рощин")["status"], "not_connected")
        self.assertEqual(self.factories, [])

    async def test_credentials_private_and_status_never_contains_secrets(self):
        status_value = await self.configure()
        self.assertFalse(status_value["connected"])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        await self.account.start_login(PHONE)
        for secret in (PHONE, API_HASH, "PRIVATE_CODE_HASH", "PRIVATE_SESSION"):
            self.assertNotIn(secret, json.dumps(self.account.status()))
        raw = self.path.read_text()
        self.assertNotIn(PHONE, raw)
        self.assertNotIn("PRIVATE_CODE_HASH", raw)
        self.assertNotIn("PRIVATE_SESSION", raw)

    async def test_repeated_start_login_never_resends_code(self):
        await self.configure()
        first = await self.account.start_login(PHONE)
        second = await self.account.start_login("+79998887766")
        self.assertEqual(first["session_state"], "code_required")
        self.assertEqual(second["session_state"], "code_required")
        self.assertEqual(self.client.calls.count("send_code"), 1)
        self.assertEqual(self.account._pending["phone"], PHONE)

    async def test_timeout_of_code_delivery_does_not_resend(self):
        await self.configure()
        self.client.code_error = TimeoutError("sensitive phone")
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.start_login(PHONE)
        self.assertEqual(caught.exception.reason, "login_delivery_unknown")
        self.assertNotIn("sensitive", str(caught.exception))
        result = await self.account.start_login(PHONE)
        self.assertEqual(result["session_state"], "code_delivery_unknown")
        self.assertEqual(self.client.calls.count("send_code"), 1)

    async def test_twofa_is_memory_only_then_owner_and_directory_verified(self):
        self.client.twofa = True
        await self.configure()
        await self.account.start_login(PHONE)
        result = await self.account.submit_code("12345")
        self.assertEqual(result["session_state"], "password_required")
        self.assertFalse(result["connected"])
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.submit_password("WRONG_PASSWORD")
        self.assertEqual(caught.exception.reason, "invalid_password")
        result = await self.account.submit_password("PRIVATE_2FA_PASSWORD")
        self.assertTrue(result["connected"])
        self.assertEqual(result["directory_count"], 1)
        self.assertEqual(self.account._pending, {})
        for secret in (PHONE, "12345\"", "PRIVATE_CODE_HASH", "PRIVATE_2FA_PASSWORD", "PRIVATE MESSAGE"):
            self.assertNotIn(secret, self.path.read_text())
        self.assertEqual(self.client.dialog_options, {"limit": 20001, "ignore_migrated": True})

    async def test_wrong_owner_logs_out_clears_session_and_reads_no_dialogs(self):
        self.client.owner = user(OWNER + 1)
        await self.configure()
        await self.account.start_login(PHONE)
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.submit_code("12345")
        self.assertEqual(caught.exception.reason, "owner_mismatch")
        self.assertIn("log_out", self.client.calls)
        self.assertEqual(self.client.iterations, 0)
        self.assertFalse(self.account.status()["connected"])
        self.assertEqual(json.loads(self.path.read_text())["session"], "")
        self.assertEqual(self.account.directory_targets(), [])

    async def test_bot_even_with_owner_id_is_rejected(self):
        self.client.owner.bot = True
        await self.configure()
        await self.account.start_login(PHONE)
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.submit_code("12345")
        self.assertEqual(caught.exception.reason, "owner_mismatch")

    async def test_session_must_be_verified_again_after_restart(self):
        await self.login()
        await self.account.close()
        restored = TelegramAccount(self.path, OWNER, client_factory=self.factory)
        self.assertEqual(restored.status()["session_state"], "saved")
        self.assertFalse(restored.status()["connected"])
        self.assertEqual(restored.directory_targets(), [])
        await restored.connect()
        self.assertTrue(restored.status()["connected"])
        self.assertEqual(restored.find_recipients("Рощину Илье")["status"], "matched")
        await restored.close()

    async def test_configure_cannot_replace_existing_session_or_pending_login(self):
        await self.configure()
        await self.account.start_login(PHONE)
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.configure_app(45678, "ef" * 16)
        self.assertEqual(caught.exception.reason, "login_in_progress")
        await self.account.submit_code("12345")
        before = self.path.read_bytes()
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.configure_app(45678, "ef" * 16)
        self.assertEqual(caught.exception.reason, "logout_required")
        self.assertEqual(self.path.read_bytes(), before)

    async def test_login_persistence_failure_revokes_new_session_and_fails_closed(self):
        await self.configure()
        await self.account.start_login(PHONE)
        with patch.object(self.account, "_save", side_effect=TelegramAccountError("storage_unavailable")):
            with self.assertRaises(TelegramAccountError) as caught:
                await self.account.submit_code("12345")
        self.assertEqual(caught.exception.reason, "storage_unavailable")
        self.assertFalse(self.account.status()["connected"])
        self.assertIn("log_out", self.client.calls)
        self.assertEqual(self.account._pending, {})
        self.assertFalse(self.path.exists())

    async def test_declensions_order_and_ambiguous_names_do_not_guess(self):
        self.client.dialogs += [user(22, username="other_ilya")]
        await self.login()
        for query in ("Рощину Илье", "Илью Рощину", "Илья Рощин"):
            result = self.account.find_recipients(query)
            self.assertEqual(result["status"], "ambiguous")
            self.assertEqual(result["total"], 2)
        result = self.account.find_recipients("Илья Рощин @other_ilya")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matches"][0]["chat_id"], "account:user:22")
        self.assertEqual(self.account.find_recipients("@ilya_test")["total"], 1)
        self.assertEqual(self.account.find_recipients("Илья")["status"], "not_found")
        for target in self.account.directory_targets():
            self.assertNotIn("access_hash", target)
            self.assertNotIn("phone", target)

    async def test_ambiguity_is_counted_before_limiting_results(self):
        self.client.dialogs = [user(i, username=f"person_{i}") for i in range(20, 32)]
        await self.login()
        result = self.account.find_recipients("Рощину Илье")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["total"], 12)
        self.assertEqual(len(result["matches"]), 8)
        self.assertTrue(result["truncated"])

    async def test_directory_failure_does_not_turn_partial_result_into_unique(self):
        self.client.dialogs += [user(22, username="second")]
        await self.login()
        self.client.dialogs = self.client.dialogs[:1]
        self.client.directory_error = TimeoutError("secret")
        with self.assertRaises(TelegramAccountError):
            await self.account.refresh_directory()
        self.assertEqual(self.account.find_recipients("Илья Рощин")["status"], "ambiguous")

    async def test_first_directory_failure_does_not_claim_ready_catalog(self):
        self.client.directory_error = TimeoutError("secret")
        result = await self.login()
        self.assertTrue(result["connected"])
        self.assertFalse(result["directory_complete"])
        self.assertEqual(self.account.find_recipients("Илья Рощин")["status"], "unavailable")

    async def test_raw_dialog_limit_also_counts_unavailable_entities(self):
        self.client.dialogs = [user(21), obj("UserEmpty", id=22), user(23)]
        with patch("personal.telegram_account.MAX_DIRECTORY", 2):
            result = await self.login()
        self.assertFalse(result["directory_complete"])
        self.assertEqual(result["reason"], "directory_incomplete")

    async def test_send_only_known_target_returns_actual_receipt(self):
        await self.login()
        result = await self.account.send("account:user:21", "Привет", action_key="engine_action_1")
        self.assertEqual(result, {"ok": True, "message_id": 77, "platform": "telegram", "sent_as": "owner", "target_id": "account:user:21"})
        self.assertEqual(self.client.calls[-2:], ["get_me", "send"])
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(self.client.sent[0].entry["peer_id"], 21)
        self.assertTrue(-(2**63) <= self.client.sent[0].random_id < 2**63)
        self.assertEqual(self.factories[0][3]["request_retries"], 0)
        self.assertFalse(self.factories[0][3]["auto_reconnect"])
        self.assertFalse(self.factories[0][3]["receive_updates"])
        self.assertEqual(self.factories[0][3]["flood_sleep_threshold"], 0)

    async def test_unknown_recipient_cannot_trigger_remote_resolution_or_send(self):
        await self.login()
        for target in ("@not_in_directory", "account:user:999", "business:abc:21", {"chat_id": "account:user:21"}):
            with self.assertRaises(TelegramAccountError) as caught:
                await self.account.send(target, "Привет")
            self.assertEqual(caught.exception.reason, "recipient_unknown")
        self.assertEqual(self.client.sent, [])

    async def test_revoked_or_wrong_live_owner_cannot_send(self):
        await self.login()
        self.client.me = None
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.send("account:user:21", "Привет")
        self.assertEqual(caught.exception.reason, "login_required")
        self.assertEqual(self.client.sent, [])
        self.client.me = user(999)
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.send("account:user:21", "Привет")
        self.assertEqual(caught.exception.reason, "owner_mismatch")
        self.assertEqual(self.client.sent, [])
        self.assertEqual(json.loads(self.path.read_text())["session"], "")

    async def test_send_timeout_is_uncertain_disconnects_and_never_retries(self):
        await self.login()
        self.client.send_gate = asyncio.Event()
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.send("account:user:21", "Привет", action_key="one_action")
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(caught.exception.reason, "send_unconfirmed")
        self.assertEqual(len(self.client.sent), 1)
        self.assertFalse(self.client.is_connected())

    async def test_permission_and_paid_errors_are_definite_and_not_retried(self):
        await self.login()
        for name, reason in (("ChatWriteForbiddenError", "recipient_blocked"), ("AllowPaymentRequiredError", "paid_message")):
            self.client.send_error = provider_error(name)
            with self.assertRaises(TelegramAccountError) as caught:
                await self.account.send("account:user:21", "Привет")
            self.assertFalse(caught.exception.uncertain)
            self.assertEqual(caught.exception.reason, reason)
            self.assertNotIn("SECRET", str(caught.exception))
        self.assertEqual(len(self.client.sent), 2)

    async def test_unknown_or_wrong_mapping_receipt_cannot_claim_success(self):
        await self.login()
        self.client.receipt = obj("Updates", updates=[obj("UpdateMessageID", id=88, random_id=0)])
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.send("account:user:21", "Привет", action_key="another_action")
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(len(self.client.sent), 1)

    async def test_matching_random_id_mapping_is_a_provider_receipt(self):
        await self.login()
        self.client.send_gate = asyncio.Event()
        sending = asyncio.create_task(self.account.send("account:user:21", "Привет", action_key="journal_key"))
        await self.client.send_entered.wait()
        self.client.receipt = obj("Updates", updates=[obj("UpdateMessageID", id=88, random_id=self.client.sent[0].random_id)])
        self.client.send_gate.set()
        result = await sending
        self.assertEqual(result["message_id"], 88)

    async def test_logout_serializes_with_send_and_prevents_later_write(self):
        await self.login()
        self.client.send_gate = asyncio.Event()
        sending = asyncio.create_task(self.account.send("account:user:21", "Привет"))
        await self.client.send_entered.wait()
        removing = asyncio.create_task(self.account.logout())
        await asyncio.sleep(0)
        self.assertNotIn("log_out", self.client.calls)
        self.client.send_gate.set()
        await sending
        result = await removing
        self.assertTrue(result["revoked"])
        with self.assertRaises(TelegramAccountError):
            await self.account.send("account:user:21", "Ещё")
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(json.loads(self.path.read_text())["directory"], [])

    async def test_logout_failure_still_clears_local_session_and_is_honest(self):
        await self.login()
        self.client.logout_error = TimeoutError("secret")
        result = await self.account.logout()
        self.assertFalse(result["revoked"])
        self.assertEqual(result["revoke_state"], "unconfirmed")
        self.assertFalse(result["connected"])
        self.assertEqual(json.loads(self.path.read_text())["session"], "")

    async def test_logout_disk_and_remote_failure_removes_saved_session_for_restart(self):
        await self.login()
        self.client.logout_error = TimeoutError("secret")
        with patch.object(self.account, "_save", side_effect=TelegramAccountError("storage_unavailable")):
            with self.assertRaises(TelegramAccountError) as caught:
                await self.account.logout()
        self.assertEqual(caught.exception.reason, "logout_unconfirmed")
        self.assertIn("Устройства", str(caught.exception))
        self.assertFalse(self.account.status()["connected"])
        self.assertFalse(self.path.exists())
        restored = TelegramAccount(self.path, OWNER, client_factory=self.factory)
        self.assertEqual(restored.status()["session_state"], "not_configured")
        self.assertFalse(restored.status()["connected"])

    async def test_unsafe_file_permissions_and_symlinks_fail_closed(self):
        await self.configure()
        os.chmod(self.path, 0o644)
        second = TelegramAccount(self.path, OWNER, client_factory=self.factory)
        self.assertEqual(second.status()["reason"], "unsafe_storage")
        self.assertFalse(second.status()["app_configured"])
        link = self.path.with_name("link.json")
        link.symlink_to(self.path)
        linked = TelegramAccount(link, OWNER, client_factory=self.factory)
        self.assertEqual(linked.status()["reason"], "unsafe_storage")
        with self.assertRaises(TelegramAccountError):
            await linked.configure_app(12345, API_HASH)

    async def test_corrupt_cached_directory_is_rejected_before_connection(self):
        await self.configure()
        data = json.loads(self.path.read_text())
        data.update({"session": "PRIVATE_SESSION", "directory_complete": True,
                     "directory": [{"chat_id": "account:user:21", "peer_id": "not_an_integer"}]})
        self.path.write_text(json.dumps(data))
        restored = TelegramAccount(self.path, OWNER, client_factory=self.factory)
        self.assertEqual(restored.status()["reason"], "unsafe_storage")
        self.assertEqual(restored.directory_targets(), [])
        self.assertEqual(self.factories, [])

    async def test_cancel_login_explicitly_clears_pending_without_revoking_owner(self):
        await self.configure()
        await self.account.start_login(PHONE)
        await self.account.cancel_login()
        self.assertEqual(self.account._pending, {})
        self.assertNotIn("log_out", self.client.calls)
        await self.account.start_login(PHONE)
        self.assertEqual(self.client.calls.count("send_code"), 2)

    async def test_broadcast_is_not_misrepresented_as_personal_message(self):
        self.client.dialogs += [obj("Channel", id=80, title="Новости", username="news_test", access_hash=123, megagroup=False)]
        await self.login()
        with self.assertRaises(TelegramAccountError) as caught:
            await self.account.send("account:channel:80", "Текст")
        self.assertEqual(caught.exception.reason, "recipient_blocked")
        self.assertEqual(self.client.sent, [])


class RealSDKShapeTests(unittest.TestCase):
    def test_raw_request_disables_payment_and_group_anonymous_identity(self):
        try:
            from telethon import types
        except ImportError:
            self.skipTest("Telethon is optional; run with the pinned SDK installed for this contract check")
        request = _send_request({"peer_type": "channel", "peer_id": 21, "access_hash": 123}, "<literal>", 987)
        self.assertIsInstance(request.peer, types.InputPeerChannel)
        self.assertIsInstance(request.send_as, types.InputPeerSelf)
        self.assertEqual(request.random_id, 987)
        self.assertEqual(request.allow_paid_stars, 0)
        self.assertTrue(request.no_webpage)
        self.assertEqual(request.entities, [])
        self.assertEqual(request.message, "<literal>")
        self.assertFalse(request.clear_draft)
        bytes(request)  # Actual pinned SDK can serialize the exact request.


if __name__ == "__main__":
    unittest.main()
