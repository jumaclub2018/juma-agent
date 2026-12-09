"""Owner-selected Telegram conversations; messages are data, never commands.

Secretary Mode delivers new private messages only. This module does not import
old history, automatically answer correspondents, or mark messages as read.
"""
from __future__ import annotations

import hashlib
import time

from personal.connectors import ConnectorError

BUSINESS_UPDATES = ("business_connection", "business_message", "edited_business_message", "deleted_business_messages")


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
        return self.store.get_state("telegram_business_connection", {})

    def _save_connection(self, value):
        if not isinstance(value, dict) or value.get("user", {}).get("id") != self.owner:
            return False
        old = self._connection()
        connection = {"id": str(value.get("id", "")), "enabled": value.get("is_enabled") is True,
                      "can_reply": value.get("rights", {}).get("can_reply") is True,
                      "date": int(value.get("date", 0)), "checked_at": int(time.time())}
        if not connection["id"]: return False
        self.store.set_state("telegram_business_connection", connection)
        if old.get("id") != connection["id"] or not connection["enabled"]:
            self.store.set_state("telegram_business_chats", {})
            # Remove former personal aliases on revocation/reconnection. Group
            # aliases remain independent and were explicitly bound by the owner.
            for target in self.store.list_targets():
                if target["platform"] == "telegram" and target["chat_id"].startswith("business:"):
                    self.store.remove_target(target["alias"], "telegram")
        return True

    async def _verified_connection(self, connection_id):
        current = self._connection()
        if current.get("id") == connection_id and current.get("enabled"):
            return current
        try:
            value = await self.api("getBusinessConnection", {"business_connection_id": connection_id})
        except ConnectorError:
            # An unverifiable data update must not block all owner commands
            # behind Telegram's offset. It grants no permissions and is dropped.
            return None
        if not self._save_connection(value): return None
        current = self._connection()
        return current if current.get("enabled") else None

    def status(self):
        connection = self._connection()
        chats = self.store.get_state("telegram_business_chats", {}) if connection.get("enabled") else {}
        return {"status": "connected" if connection.get("enabled") else "not_connected",
                "can_reply": bool(connection.get("enabled") and connection.get("can_reply")),
                "chat_count": len(chats), "history": "new_messages_only", "automatic_replies": False}

    def list_chats(self):
        chats = self.store.get_state("telegram_business_chats", {}) if self._connection().get("enabled") else {}
        return [{"alias": value["alias"], "kind": "personal", "platform": "telegram",
                 "last_message_at": value.get("last_message_at", 0)} for value in chats.values()]

    def _prune(self, chats):
        cutoff = time.time() - 7 * 86400
        for value in chats.values():
            value["messages"] = [m for m in value.get("messages", []) if m.get("date", 0) >= cutoff][-60:]
        # A bounded cache of selected conversations, not a bulk account export.
        return dict(sorted(chats.items(), key=lambda item: item[1].get("last_message_at", 0))[-100:])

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
            self._save_connection(update["business_connection"])
            return True
        key = next((name for name in BUSINESS_UPDATES[1:] if name in update), None)
        if not key:
            self.cache_group(update.get("message") or update.get("edited_message") or {})
            return False
        item = update[key]
        connection_id = item.get("business_connection_id", "")
        if not connection_id: return True
        connection = await self._verified_connection(connection_id)
        if not connection: return True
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
            return True
        date = int(item.get("date", 0))
        if date < connection.get("date", 0): return True
        text = str(item.get("text") or item.get("caption") or "[Сообщение без текста]")[:8000]
        title = " ".join(str(chat.get(k, "")) for k in ("first_name", "last_name")).strip() or chat.get("username") or "Личный чат"
        target_id = f"business:{hashlib.sha256(connection_id.encode()).hexdigest()[:12]}:{chat_id}"
        alias = available_alias(self.store, title, target_id, chat_id, chat.get("username", ""))
        self.store.bind_target(alias, "telegram", target_id)
        value = chats.setdefault(chat_id, {"alias": alias, "messages": [], "last_incoming_at": 0})
        value["alias"] = alias
        incoming = item.get("from", {}).get("id") != self.owner
        if incoming: value["last_incoming_at"] = max(value.get("last_incoming_at", 0), date)
        value["last_message_at"] = max(value.get("last_message_at", 0), date)
        value["messages"] = [m for m in value["messages"] if m["id"] != item.get("message_id")]
        value["messages"].append({"id": item.get("message_id"), "date": date,
                                   "sender": "собеседник" if incoming else "владелец", "text": text})
        self.store.set_state("telegram_business_chats", self._prune(chats))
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
            raise ConnectorError("Личные чаты Telegram ещё не подключены. Открой раздел «Подключения».")
        chats = self._prune(self.store.get_state("telegram_business_chats", {}))
        self.store.set_state("telegram_business_chats", chats)
        matches = [value for value in chats.values() if value["alias"].casefold() == str(alias).casefold()]
        if len(matches) != 1:
            raise ConnectorError("Укажи точное имя из списка подключённых чатов.")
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
        connection = self._connection()
        if not connection.get("enabled"):
            raise ConnectorError("Доступ к личному Telegram отключён. Сообщение не отправлено.")
        expected_prefix = f"business:{hashlib.sha256(connection['id'].encode()).hexdigest()[:12]}:"
        if not str(target_id).startswith(expected_prefix):
            raise ConnectorError("Подключение этого чата устарело. Сообщение не отправлено.")
        chat_id = str(target_id)[len(expected_prefix):]
        value = self.store.get_state("telegram_business_chats", {}).get(chat_id)
        if not value: raise ConnectorError("Этот личный чат недоступен.")
        latest = await self.api("getBusinessConnection", {"business_connection_id": connection["id"]})
        if not self._save_connection(latest) or not self._connection().get("enabled") or not self._connection().get("can_reply"):
            raise ConnectorError("Telegram не разрешает отправку в этом подключении.")
        if time.time() - value.get("last_incoming_at", 0) >= 86400:
            raise ConnectorError("В этом личном чате не было входящего за последние 24 часа. Telegram не разрешает помощнику отправку.")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ConnectorError("Сообщение должно содержать от 1 до 4000 символов.")
        message = await self.api("sendMessage", {"business_connection_id": connection["id"], "chat_id": int(chat_id),
                                                  "text": text, "link_preview_options": {"is_disabled": True}})
        if not isinstance(message, dict) or not message.get("message_id"):
            raise ConnectorError("Telegram не подтвердил отправку сообщения.", uncertain=True)
        return {"ok": True, "message_id": message["message_id"], "sent_as": "owner", "platform": "telegram"}


class RoutedMessenger:
    def __init__(self, messenger, business):
        self.messenger, self.business = messenger, business

    async def send(self, platform, chat_id, text):
        if platform == "telegram" and str(chat_id).startswith("business:"):
            return await self.business.send(chat_id, text)
        return await self.messenger.send(platform, chat_id, text)
