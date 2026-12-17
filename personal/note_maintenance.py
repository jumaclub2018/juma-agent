"""Run one explicitly configured owner note operation using normal connectors.

This is private deployment configuration, never an unauthenticated HTTP API.
Only the selected existing note is changed; club records remain read-only.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re


async def maintain_working_note(store, birthdays, raw: str) -> dict:
    if not raw:
        return {"status": "not_requested"}
    try:
        if len(raw) > 4000:
            raise ValueError()
        config = json.loads(raw)
        if (not isinstance(config, dict) or set(config) != {"id", "note_id", "operation"}
                or not isinstance(config["id"], str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", config["id"])
                or not isinstance(config["note_id"], str)
                or not re.fullmatch(r"[0-9a-f]{16}", config["note_id"])
                or config["operation"] != "student_roster"):
            raise ValueError()
    except (ValueError, TypeError):
        return {"status": "invalid_configuration"}
    key = "owner-note-maintenance:" + config["id"]
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    state = store.get_state(key)
    if isinstance(state, dict):
        if state.get("fingerprint") != fingerprint:
            return {"status": "configuration_changed"}
        if state.get("status") == "complete":
            return {"status": "already_completed", **state.get("summary", {})}
        if state.get("status") == "failed":
            return {"status": "not_updated"}
    else:
        note = store.get_note(config["note_id"])
        if note is None:
            return {"status": "note_missing"}
        state = {"fingerprint": fingerprint, "status": "pending", "revision": note["revision"]}
        store.set_state(key, state)
    try:
        result = await asyncio.wait_for(birthdays.format_note_roster(
            config["note_id"], state["revision"], key + ":format"), timeout=15)
    except Exception:
        store.set_state(key, {**state, "status": "failed"})
        return {"status": "not_updated"}
    summary = {k: v for k, v in result.get("summary", {}).items()
               if k in {"total", "matched", "missing_patronymic", "full_names"}
               and type(v) is int and 0 <= v <= 100}
    store.set_state(key, {**state, "status": "complete", "summary": summary})
    return {"status": "formatted", **summary}
