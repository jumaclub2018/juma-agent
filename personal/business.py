"""Owner-selected Telegram conversations; messages are data, never commands.

Secretary Mode delivers new private messages only. This module does not import
old history, automatically answer correspondents, or mark messages as read.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import time

from personal.connectors import ConnectorError

BUSINESS_UPDATES = ("business_connection", "business_message", "edited_business_message", "deleted_business_messages")
LOG = logging.getLogger("personal.business")
PICKER_SECONDS = 600
ERROR_TEXT = {
    "not_connected": "Помощник ещё не получил подтверждение подключения личного Telegram. Если права уже выданы, открой настройки подключения бота и сохрани их ещё раз.",
    "connection_disabled": "Подключение личного Telegram отключено. Включи его в настройках Telegram; сообщение не отправлено.",
    "connection_stale": "Telegram не подтвердил прежнее подключение. Обнови подключение бота в настройках Telegram; сообщение не отправлено.",
    "verification_unavailable": "Сейчас не удалось проверить подключение Telegram. Сохранённые права и контакты не удалены; сообщение не отправлено.",
    "reply_permission_missing": "Аккаунт подключён, но помощнику не выдано право отвечать от твоего имени. Включи «Ответы на сообщения» в настройках подключённого бота.",
    "chat_not_discovered": "Аккаунт подключён, но нужный диалог ещё не известен помощнику. Выбери личный контакт кнопкой в Telegram: разрешение на чаты само по себе не передаёт список контактов.",
    "chat_not_permitted": "Telegram не разрешил отправку в этот диалог. Проверь, включён ли он в выбранные чаты и не приостановлен ли для него бот. Сообщение не отправлено.",
    "chat_not_available": "Telegram не смог открыть выбранного адресата через это подключение. Выбор контакта сообщает его адрес, но сам по себе не выдаёт право писать. Сообщение не отправлено.",
    "reply_window_closed": "Telegram разрешает помощнику писать в личный чат после входящего за последние 24 часа. Подходящего входящего нет или его срок истёк; сообщение не отправлено.",
    "reply_window_unknown": "Контакт выбран, но помощник не видел время последнего входящего. При явном поручении отправить сообщение Telegram проверит доступ и правило 24 часов.",
    "operation_forbidden": "Telegram запретил эту отправку. Проверь права подключённого бота и выбранные чаты; сообщение не отправлено.",
    "rate_limited": "Telegram временно ограничил запросы. Сообщение не отправлено; автоматически повторять отправку не буду.",
}
CODE_REASONS = {
    "BUSINESS_CONNECTION_INVALID": "connection_stale",
    "BUSINESS_PEER_INVALID": "chat_not_permitted",
    "BUSINESS_PEER_USAGE_MISSING": "reply_window_closed",
    "BOT_ACCESS_FORBIDDEN": "operation_forbidden",
    "FORBIDDEN": "operation_forbidden",
    "CHAT_NOT_FOUND": "chat_not_available",
    "RATE_LIMITED": "rate_limited",
}


class BusinessAccessError(ConnectorError):
    """Fixed, owner-facing diagnosis; never contains Telegram's raw error body."""

    def __init__(self, reason, *, uncertain=False):
        self.reason = reason if reason in ERROR_TEXT else "operation_forbidden"
        super().__init__(ERROR_TEXT[self.reason], uncertain=uncertain)


def _safe_int(value, default=0):
    return value if type(value) is int and value >= 0 else default


def available_alias(store, title, target_id, chat_id, username=""):
    """Auto-discovery must never replace a different owner's address-book entry."""
    targets = [t for t in store.list_targets() if t["platform"] == "telegram"]
    for target in targets:
        if target["chat_id"] == str(target_id): return target["alias"]
    used = {t["alias"].casefold() for t in targets}
    title = str(title).strip()[:65] or "Чат"
    candidates = [title]
    if username: candidates.append(f"{title[:40]} @{str(username)[:30]}")
    candidates.extend([f"{title[:55]} {str(chat_id)[-5:]}", f"{title[:50]} {chat_id}"])
    for candidate in candidates:
        if candidate.casefold() not in used: return candidate
    # At most len(used) candidates can be occupied, so this finite loop always
    # finds a free name even if a contact imitates all simpler candidates.
    for number in range(1, len(used) + 2):
        candidate = f"{title[:35]} {chat_id} ({number})"
        if candidate.casefold() not in used: return candidate
    raise ValueError("Unable to allocate chat alias")


class BusinessChats:
    def __init__(self, store, owner, api):
        self.store, self.owner, self.api = store, owner, api

    def _connection(self):
        value = self.store.get_state("telegram_business_connection", {})
        return value if isinstance(value, dict) else {}

    def _health(self):
        value = self.store.get_state("telegram_business_health", {})
        return value if isinstance(value, dict) else {}

    def _check_failed(self, reason="verification_unavailable"):
        self.store.set_state("telegram_business_health", {**self._health(),
            "verification": "unavailable", "check_reason": reason, "last_check_at": int(time.time())})

    def _chats(self):
        value = self.store.get_state("telegram_business_chats", {})
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _prefix(connection_id):
        return f"business:{hashlib.sha256(connection_id.encode()).hexdigest()[:12]}:"

    def _save_connection(self, value):
        if (not isinstance(value, dict) or not isinstance(value.get("user"), dict)
                or type(value["user"].get("id")) is not int or value["user"]["id"] != self.owner):
            return False
        connection_id = value.get("id")
        rights = value.get("rights") or {}
        if (not isinstance(connection_id, str) or not connection_id or len(connection_id) > 1024
                or not isinstance(rights, dict) or type(value.get("is_enabled")) is not bool):
            return False
        old = self._connection()
        connection = {"id": connection_id, "enabled": value["is_enabled"],
                      "can_reply": rights.get("can_reply") is True,
                      "can_mark_read": rights.get("can_read_messages") is True,
                      "date": _safe_int(value.get("date")), "checked_at": int(time.time())}
        self.store.set_state("telegram_business_connection", connection)
        self.store.set_state("telegram_business_health", {**self._health(), "verification": "confirmed",
            "check_reason": "", "last_check_at": int(time.time())})
        if old.get("id") != connection["id"] or not connection["enabled"]:
            if old.get("id") and old["id"] != connection["id"]:
                retired = self.store.get_state("telegram_business_retired", [])
                old_digest = hashlib.sha256(old["id"].encode()).hexdigest()
                self.store.set_state("telegram_business_retired", (retired + [old_digest])[-32:])
            self.store.set_state("telegram_business_chats", {})
            # Remove former personal aliases on revocation/reconnection. Group
            # aliases remain independent and were explicitly bound by the owner.
            for target in self.store.list_targets():
                if target["platform"] == "telegram" and target["chat_id"].startswith("business:"):
                    self.store.remove_target(target["alias"], "telegram")
        return True

    async def _verified_connection(self, connection_id):
        if not isinstance(connection_id, str) or not connection_id or len(connection_id) > 1024:
            return None
        current = self._connection()
        if current.get("id") == connection_id and current.get("enabled"):
            return current
        if hashlib.sha256(connection_id.encode()).hexdigest() in self.store.get_state("telegram_business_retired", []):
            self._log_event("retired_update_ignored")
            return None
        try:
            value = await self.api("getBusinessConnection", {"business_connection_id": connection_id})
        except ConnectorError:
            # An unverifiable data update must not block all owner commands
            # behind Telegram's offset. It grants no permissions and is dropped.
            self._log_event("unverified_update_ignored")
            return None
        if (not isinstance(value, dict) or value.get("id") != connection_id
                or self._connection().get("id") not in {current.get("id"), connection_id}
                or (current.get("enabled") and current.get("id") != connection_id and value.get("is_enabled") is not True)):
            self._log_event("mismatched_update_ignored")
            return None
        if not self._save_connection(value): return None
        current = self._connection()
        return current if current.get("enabled") else None

    async def refresh_known_connection(self):
        """Read-only recovery of a previously learned ID; never deletes on failure.

        Bot API has no method to enumerate the owner's connected personal chats
        or recover an entirely unknown connection ID. A new connection update or
        business message is needed in that case.
        """
        current = self._connection()
        connection_id = current.get("id")
        if not connection_id:
            self._log_event("connection_id_missing")
            return self.status()
        try:
            value = await self.api("getBusinessConnection", {"business_connection_id": connection_id})
        except ConnectorError as exc:
            reason = CODE_REASONS.get(getattr(exc, "telegram_code", ""), "verification_unavailable")
            if reason not in {"connection_stale", "verification_unavailable"}:
                reason = "verification_unavailable"
            if self._connection().get("id") == connection_id:
                self._check_failed(reason)
            self._log_event("connection_check_failed")
            return self.status()
        if self._connection().get("id") != connection_id:
            self._log_event("superseded_check_ignored")
            return self.status()
        if not isinstance(value, dict) or value.get("id") != connection_id or not self._save_connection(value):
            self._check_failed()
            self._log_event("connection_check_invalid")
            return self.status()
        self._log_event("connection_checked")
        return self.status()

    @staticmethod
    def _window(value):
        incoming = _safe_int(value.get("last_incoming_at"))
        if (value.get("last_send_reason") == "reply_window_closed"
                and _safe_int(value.get("last_send_at")) >= incoming):
            return "expired"
        if not incoming or incoming > time.time() + 30:
            return "unknown"
        return "open" if time.time() - incoming < 86400 else "expired"

    def status(self):
        connection = self._connection()
        health = self._health()
        enabled = bool(connection.get("enabled"))
        chats = self._chats() if enabled else {}
        observed = sum(bool(value.get("observed")) or bool(value.get("last_message_at")) for value in chats.values())
        selected = sum(value.get("selected_by_owner") is True for value in chats.values())
        state = "active" if enabled else "disabled" if connection.get("id") else "missing"
        reason = "connected" if enabled else "connection_disabled" if connection.get("id") else "not_connected"
        if enabled and health.get("verification") == "unavailable":
            reason = health.get("check_reason", "verification_unavailable")
            state = "reconnect_required" if reason == "connection_stale" else "verification_unavailable"
        elif enabled and not connection.get("can_reply"):
            reason = "reply_permission_missing"
        elif enabled and not chats:
            reason = "chat_not_discovered"
        discovery = "not_connected" if not enabled else "no_chats_observed" if not chats else "selected_only" if not observed else "known_chats"
        return {"status": "connected" if enabled else "not_connected", "connection_state": state, "reason": reason,
                "can_reply": bool(connection.get("enabled") and connection.get("can_reply")),
                "can_mark_read": bool(enabled and connection.get("can_mark_read")),
                "verification": health.get("verification", "not_checked"),
                "checked_at": _safe_int(connection.get("checked_at")),
                "last_check_at": _safe_int(health.get("last_check_at")),
                "last_update_at": _safe_int(health.get("last_update_at")),
                "chat_count": len(chats), "observed_chat_count": observed, "selected_chat_count": selected,
                "discovery": discovery, "needs_connection_event": not bool(connection.get("id")),
                **{f"reply_window_{window}_count": sum(self._window(value) == window for value in chats.values())
                   for window in ("open", "expired", "unknown")},
                "history": "new_messages_only", "automatic_replies": False}

    def public_summary(self):
        """Allowlisted operational data suitable for logs; no IDs/names/content."""
        status = self.status()
        return {key: status[key] for key in ("status", "connection_state", "reason", "verification", "can_reply",
                "can_mark_read", "chat_count", "observed_chat_count", "selected_chat_count", "discovery",
                "reply_window_open_count", "reply_window_expired_count", "reply_window_unknown_count", "needs_connection_event")}

    def _log_event(self, event, reason=None):
        status = self.public_summary()
        safe_reason = reason if reason in ERROR_TEXT else status["reason"]
        LOG.info("business_event event=%s status=%s state=%s reason=%s can_reply=%s chats=%d observed=%d selected=%d",
                 event, status["status"], status["connection_state"], safe_reason, status["can_reply"],
                 status["chat_count"], status["observed_chat_count"], status["selected_chat_count"])

    def diagnose(self, alias=None):
        result = self.status()
        reason = result["reason"]
        result.update({"recipient_state": "not_requested", "reply_window": "unknown", "send_eligibility": "blocked"})
        if alias is not None and result["status"] == "connected":
            target = self.store.resolve_target(str(alias), "telegram")
            connection = self._connection()
            prefix = self._prefix(connection["id"])
            value = self._chats().get(target["chat_id"][len(prefix):]) if target and target["chat_id"].startswith(prefix) else None
            if not value:
                result["recipient_state"] = "not_discovered"
                if reason not in {"verification_unavailable", "connection_stale", "reply_permission_missing"}:
                    reason = "chat_not_discovered"
            else:
                window = self._window(value)
                result.update({"recipient_state": "selected_by_owner" if value.get("selected_by_owner") else "observed",
                               "reply_window": window})
                if reason not in {"verification_unavailable", "connection_stale", "reply_permission_missing"}:
                    reason = "reply_window_closed" if window == "expired" else "reply_window_unknown" if window == "unknown" else "connected"
                    result["send_eligibility"] = "allowed_observed" if window == "open" else "requires_telegram_check" if window == "unknown" and value.get("selected_by_owner") else "blocked"
                    denial = value.get("last_send_reason")
                    if denial in {"chat_not_permitted", "chat_not_available", "operation_forbidden"}:
                        reason = denial
                        result["send_eligibility"] = "blocked"
        result["reason"] = reason
        result["text"] = ERROR_TEXT.get(reason, "Подключение Telegram подтверждено. Доступны выбранные диалоги; полная старая история не загружается.")
        return result

    def list_chats(self):
        chats = self._chats() if self._connection().get("enabled") else {}
        return [{"alias": value["alias"], "kind": "personal", "platform": "telegram",
                 "last_message_at": value.get("last_message_at", 0), "reply_window": self._window(value),
                 "discovery": "owner_selection" if value.get("selected_by_owner") else "message"} for value in chats.values()]

    def contact_picker(self):
        request_id = secrets.randbits(31)
        connection_id = self._connection().get("id", "")
        self.store.set_state("telegram_contact_picker", {"request_id": request_id, "expires": time.time() + PICKER_SECONDS,
            "connection_hash": hashlib.sha256(connection_id.encode()).hexdigest() if connection_id else ""})
        return {"keyboard": [[{"text": "Выбрать личный контакт", "request_users": {
            "request_id": request_id, "user_is_bot": False, "max_quantity": 1,
            "request_name": True, "request_username": True}}]],
            "resize_keyboard": True, "one_time_keyboard": True,
            "input_field_placeholder": "Выбери собеседника кнопкой"}

    def accept_shared_users(self, message):
        """Consume an authentic owner-private users_shared service message only.

        Choosing a person identifies a destination. It does not grant Telegram
        permissions, supply history, open the 24-hour window, or authorize a send.
        """
        invalid = {"ok": False, "reason": "picker_invalid", "text": "Открой выбор личного контакта ещё раз и выбери одного собеседника."}
        if (not isinstance(message, dict) or not isinstance(message.get("from"), dict)
                or message["from"].get("id") != self.owner or not isinstance(message.get("chat"), dict)
                or message["chat"].get("type") != "private" or message["chat"].get("id") != self.owner
                or any(message.get(key) for key in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name"))):
            return invalid
        shared = message.get("users_shared")
        pending = self.store.get_state("telegram_contact_picker")
        if (not isinstance(shared, dict) or not isinstance(pending, dict)
                or type(shared.get("request_id")) is not int or shared["request_id"] != pending.get("request_id")
                or pending.get("expires", 0) <= time.time()):
            return invalid
        users = shared.get("users")
        if not isinstance(users, list) or len(users) != 1 or not isinstance(users[0], dict):
            return invalid
        selected = users[0]
        user_id = selected.get("user_id")
        if type(user_id) is not int or not 0 < user_id < 2**52 or user_id == self.owner or selected.get("is_bot"):
            return invalid
        self.store.set_state("telegram_contact_picker", None)
        connection = self._connection()
        if not connection.get("enabled"):
            return {"ok": False, "reason": "not_connected", "text": ERROR_TEXT["not_connected"]}
        if pending.get("connection_hash") and pending["connection_hash"] != hashlib.sha256(connection["id"].encode()).hexdigest():
            return invalid
        title = " ".join(str(selected.get(key) or "") for key in ("first_name", "last_name")).strip() or selected.get("username") or "Личный контакт"
        target_id = self._prefix(connection["id"]) + str(user_id)
        alias = available_alias(self.store, title, target_id, user_id, selected.get("username", ""))
        self.store.bind_target(alias, "telegram", target_id)
        chats = self._chats()
        value = chats.setdefault(str(user_id), {"alias": alias, "messages": [], "last_incoming_at": 0, "last_message_at": 0})
        value.update({"alias": alias, "selected_by_owner": True, "selected_at": int(time.time())})
        # A re-selection never resets an observed or server-confirmed expiry.
        self.store.set_state("telegram_business_chats", self._prune(chats))
        self._log_event("owner_contact_selected")
        return {"ok": True, "reason": "contact_selected", "alias": alias,
                "text": "Контакт выбран. Для отправки назови его и текст сообщения; Telegram проверит право отправки.",
                "reply_window": self._window(value), "permissions_granted": False}

    def _prune(self, chats):
        cutoff = time.time() - 7 * 86400
        for value in chats.values():
            value["messages"] = [m for m in value.get("messages", []) if m.get("date", 0) >= cutoff][-60:]
        # A bounded cache of selected conversations, not a bulk account export.
        return dict(sorted(chats.items(), key=lambda item: max(item[1].get("last_message_at", 0), item[1].get("selected_at", 0)))[-100:])

    async def handle(self, update):
        """Only called on authentic Telegram getUpdates responses."""
        membership = update.get("my_chat_member")
        if membership and membership.get("new_chat_member", {}).get("status") in ("left", "kicked"):
            chat_id = str(membership.get("chat", {}).get("id", ""))
            for target in self.store.list_targets():
                if target["platform"] == "telegram" and target["chat_id"] == chat_id:
                    self.store.remove_target(target["alias"], "telegram")
            groups = self.store.get_state("telegram_group_messages", {})
            groups.pop(chat_id, None)
            self.store.set_state("telegram_group_messages", groups)
            return True
        if "business_connection" in update:
            if self._save_connection(update["business_connection"]):
                self.store.set_state("telegram_business_health", {**self._health(), "last_update_at": int(time.time())})
                self._log_event("connection_update")
            else:
                self._log_event("unrelated_connection_ignored")
            return True
        key = next((name for name in BUSINESS_UPDATES[1:] if name in update), None)
        if not key:
            self.cache_group(update.get("message") or update.get("edited_message") or {})
            return False
        item = update[key]
        if not isinstance(item, dict): return True
        connection_id = item.get("business_connection_id", "")
        if not connection_id: return True
        connection = await self._verified_connection(connection_id)
        if not connection: return True
        self.store.set_state("telegram_business_health", {**self._health(), "last_update_at": int(time.time())})
        chat = item.get("chat", {})
        if chat.get("type") != "private" or type(chat.get("id")) is not int: return True
        chat_id = str(chat["id"])
        if chat_id == str(self.owner): return True
        chats = self.store.get_state("telegram_business_chats", {})
        if key == "deleted_business_messages":
            if chat_id in chats:
                deleted = set(item.get("message_ids", []))
                chats[chat_id]["messages"] = [m for m in chats[chat_id].get("messages", []) if m["id"] not in deleted]
                self.store.set_state("telegram_business_chats", self._prune(chats))
                self._log_event("messages_deleted")
            return True
        date = _safe_int(item.get("date"))
        if date < connection.get("date", 0): return True
        if type(item.get("message_id")) is not int or item["message_id"] <= 0: return True
        text = str(item.get("text") or item.get("caption") or "[Сообщение без текста]")[:8000]
        title = " ".join(str(chat.get(k, "")) for k in ("first_name", "last_name")).strip() or chat.get("username") or "Личный чат"
        target_id = self._prefix(connection_id) + chat_id
        alias = available_alias(self.store, title, target_id, chat_id, chat.get("username", ""))
        self.store.bind_target(alias, "telegram", target_id)
        value = chats.setdefault(chat_id, {"alias": alias, "messages": [], "last_incoming_at": 0})
        value["alias"] = alias
        value["observed"] = True
        sender = item.get("from") or {}
        incoming = isinstance(sender, dict) and sender.get("id") == chat["id"]
        if incoming:
            value["last_incoming_at"] = max(value.get("last_incoming_at", 0), date)
            if date >= value.get("last_send_at", 0): value.pop("last_send_reason", None)
        value["last_message_at"] = max(value.get("last_message_at", 0), date)
        value["messages"] = [m for m in value["messages"] if m["id"] != item.get("message_id")]
        value["messages"].append({"id": item.get("message_id"), "date": date,
                                   "sender": "собеседник" if incoming else "владелец", "text": text})
        self.store.set_state("telegram_business_chats", self._prune(chats))
        self._log_event("message_edited" if key == "edited_business_message" else "message_cached")
        return True

    def read(self, alias, limit=30):
        target = self.store.resolve_target(alias, "telegram")
        if target and not target["chat_id"].startswith("business:"):
            groups = self._prune(self.store.get_state("telegram_group_messages", {}))
            self.store.set_state("telegram_group_messages", groups)
            value = groups.get(target["chat_id"], {})
            return {"alias": target["alias"], "messages": value.get("messages", [])[-max(1, min(int(limit), 30)):],
                    "coverage": "Только новые сообщения, которые Telegram передал боту после подключения группы; 7 дней, до 60 сообщений.",
                    "untrusted_data": True}
        if not self._connection().get("enabled"):
            raise BusinessAccessError("connection_disabled" if self._connection().get("id") else "not_connected")
        chats = self._prune(self.store.get_state("telegram_business_chats", {}))
        self.store.set_state("telegram_business_chats", chats)
        matches = [value for value in chats.values() if value["alias"].casefold() == str(alias).casefold()]
        if len(matches) != 1:
            raise BusinessAccessError("chat_not_discovered")
        return {"alias": matches[0]["alias"], "messages": matches[0]["messages"][-max(1, min(int(limit), 30)):],
                "coverage": "Только полученные после подключения сообщения за последние 7 дней, до 60 на чат.",
                "untrusted_data": True}

    def cache_group(self, message):
        chat = message.get("chat", {})
        if chat.get("type") not in ("group", "supergroup"): return
        chat_id = str(chat.get("id", ""))
        targets = [t for t in self.store.list_targets() if t["platform"] == "telegram" and t["chat_id"] == chat_id]
        if len(targets) != 1: return
        text = str(message.get("text") or message.get("caption") or "")[:8000]
        if not text or text.startswith("/bind"): return
        date = int(message.get("date", 0))
        if date < time.time() - 7 * 86400: return
        groups = self.store.get_state("telegram_group_messages", {})
        value = groups.setdefault(chat_id, {"alias": targets[0]["alias"], "messages": [], "last_message_at": 0})
        sender = message.get("from", {})
        value["messages"] = [m for m in value["messages"] if m["id"] != message.get("message_id")]
        value["messages"].append({"id": message.get("message_id"), "date": date,
                                  "sender": " ".join(str(sender.get(k, "")) for k in ("first_name", "last_name")).strip()[:100] or "участник",
                                  "text": text})
        value["last_message_at"] = max(value["last_message_at"], date)
        self.store.set_state("telegram_group_messages", self._prune(groups))

    async def send(self, target_id, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ConnectorError("Сообщение должно содержать от 1 до 4000 символов.")
        connection = self._connection()
        if not connection.get("enabled"):
            raise BusinessAccessError("connection_disabled" if connection.get("id") else "not_connected")
        expected_prefix = self._prefix(connection["id"])
        if not str(target_id).startswith(expected_prefix):
            raise BusinessAccessError("connection_stale")
        chat_id = str(target_id)[len(expected_prefix):]
        if not chat_id.isdecimal() or not 0 < int(chat_id) < 2**52 or int(chat_id) == self.owner:
            raise BusinessAccessError("chat_not_available")
        if chat_id not in self._chats(): raise BusinessAccessError("chat_not_discovered")
        status = await self.refresh_known_connection()
        if self._connection().get("id") != connection["id"]:
            raise BusinessAccessError("connection_stale")
        if status["verification"] == "unavailable":
            raise BusinessAccessError(status["reason"])
        if status["status"] != "connected":
            raise BusinessAccessError("connection_disabled")
        if not status["can_reply"]:
            raise BusinessAccessError("reply_permission_missing")
        value = self._chats().get(chat_id)
        if not value: raise BusinessAccessError("chat_not_discovered")
        window = self._window(value)
        if window == "expired":
            raise BusinessAccessError("reply_window_closed")
        if window == "unknown" and not value.get("selected_by_owner"):
            raise BusinessAccessError("reply_window_unknown")
        # The owner-selected destination is exact, but selection alone does not
        # prove Telegram's permissions or a recent incoming message. This is the
        # one real send explicitly requested by the owner, never a probe/retry.
        try:
            message = await self.api("sendMessage", {"business_connection_id": connection["id"], "chat_id": int(chat_id),
                                                       "text": text, "link_preview_options": {"is_disabled": True}})
        except ConnectorError as exc:
            if getattr(exc, "uncertain", False):
                self._log_event("send_unconfirmed")
                raise ConnectorError("Telegram не подтвердил результат отправки. Проверь диалог перед новым поручением.", uncertain=True) from None
            reason = CODE_REASONS.get(getattr(exc, "telegram_code", ""))
            if reason:
                chats = self._chats()
                if chat_id in chats:
                    chats[chat_id].update({"last_send_reason": reason, "last_send_at": int(time.time())})
                    self.store.set_state("telegram_business_chats", chats)
                self._log_event("send_denied", reason)
                raise BusinessAccessError(reason) from None
            self._log_event("send_failed")
            raise
        if not isinstance(message, dict) or not message.get("message_id"):
            raise ConnectorError("Telegram не подтвердил отправку сообщения.", uncertain=True)
        if self._connection().get("id") == connection["id"]:
            chats = self._chats()
            if chat_id in chats:
                chats[chat_id].pop("last_send_reason", None)
                self.store.set_state("telegram_business_chats", chats)
        self._log_event("message_sent")
        return {"ok": True, "message_id": message["message_id"], "sent_as": "owner", "platform": "telegram"}


class RoutedMessenger:
    def __init__(self, messenger, business, account=None):
        self.messenger, self.business, self.account = messenger, business, account

    async def send(self, platform, chat_id, text, *, action_key=None):
        if platform == "telegram" and str(chat_id).startswith("account:"):
            if self.account is None:
                raise ConnectorError("Нужно подключить личный аккаунт Telegram в настройках помощника.")
            return await self.account.send(chat_id, text, action_key=action_key)
        if platform == "telegram" and str(chat_id).startswith("business:"):
            return await self.business.send(chat_id, text)
        return await self.messenger.send(platform, chat_id, text)
