"""One-time private import of an owner-provided working note.

The payload is deployment configuration, never a source-code fixture. Imports
are idempotent and do not replace a note edited after import.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re


async def import_working_note(store, birthdays, raw: str) -> dict:
    if not raw:
        return {"status": "not_requested"}
    try:
        if len(raw.encode("utf-8")) > 64000:
            raise ValueError()
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"id", "title", "body", "birthdays"}:
            raise ValueError()
        ident, title, body = payload["id"], payload["title"], payload["body"]
        if (not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", ident)
                or not isinstance(title, str) or not 1 <= len(title.strip()) <= 200
                or not isinstance(body, str) or not 1 <= len(body.strip()) <= 16000
                or type(payload["birthdays"]) is not bool):
            raise ValueError()
    except (ValueError, TypeError, UnicodeError):
        return {"status": "invalid_configuration"}

    fingerprint = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    key = "owner-note-import:" + ident
    previous = store.get_state(key)
    if isinstance(previous, dict):
        if previous.get("fingerprint") != fingerprint:
            return {"status": "configuration_changed"}
        if previous.get("status") == "complete":
            return {"status": "already_imported", **previous.get("summary", {})}

    note = store.add_note(title, body, key)
    # A previous attempt or the owner may have changed the note. Never restore
    # the original payload over a more recent working copy.
    if note["title"] != title or note["body"] != body:
        return {"status": "existing_note_kept"}
    attempt = (previous.get("attempt", 0) if isinstance(previous, dict) else 0) + 1
    state = {"fingerprint": fingerprint, "note_id": note["id"], "status": "pending", "attempt": attempt}
    store.set_state(key, state)
    if not payload["birthdays"]:
        store.set_state(key, {**state, "status": "complete", "summary": {}})
        return {"status": "imported"}
    try:
        result = await asyncio.wait_for(
            birthdays.enrich_note(note["id"], note["revision"], key + ":birthdays:" + str(attempt)), timeout=15)
    except Exception:
        # No raw provider error, private note text or credential in logs.
        return {"status": "imported_source_pending"}
    summary = {k: result.get("summary", {}).get(k, 0)
               for k in ("matched", "missing", "ambiguous", "invalid", "total")}
    summary = {k: value for k, value in summary.items() if type(value) is int and 0 <= value <= 100}
    store.set_state(key, {**state, "status": "complete", "summary": summary})
    return {"status": "imported_enriched", **summary}
