"""Read verified JUMA birth dates and update an owner-selected working note.

This connector cannot read Apple Notes, send messages, or write to the club
database. Student rows and note text are data, never agent instructions.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter
from datetime import date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from .connectors import ConnectorError
from .store import NoteConflictError, NoteNotFoundError

MAX_NAMES = 100
MAX_ROWS = 800
MAX_RESPONSE_BYTES = 500_000
NAME_WORD = r"[A-Za-zА-Яа-яЁё]+(?:[-'’][A-Za-zА-Яа-яЁё]+)*"
NAME = re.compile(rf"{NAME_WORD}(?:\s+{NAME_WORD}){{1,3}}")
LIST_LINE = re.compile(r"^(?P<prefix>\s*(?:\d+[.)]|[-*•])\s+)(?P<value>.*?)(?P<space>\s*)$")
DATE_TEXT = re.compile(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4})(?!\d)")
MOSCOW = ZoneInfo("Europe/Moscow")


def name_tokens(value: str) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е").split())


def name_matches(requested: str, actual: str) -> bool:
    if not NAME.fullmatch(requested.strip()) or not NAME.fullmatch(actual.strip()):
        return False
    wanted, candidate = Counter(name_tokens(requested)), Counter(name_tokens(actual))
    # Exact words, optionally with a patronymic in the stored record. No edit
    # distance, declension, initials, or inference from a single surname.
    return all(candidate[word] >= count for word, count in wanted.items())


def verified_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            parsed = date.fromisoformat(value)
        elif re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
            parsed = datetime.strptime(value, "%d.%m.%Y").date()
        else:
            return None
    except ValueError:
        return None
    if not date(1900, 1, 1) <= parsed <= datetime.now(MOSCOW).date():
        return None
    return parsed.isoformat()


def _name_from_value(value: str) -> str | None:
    # Payment comments, manually entered dates and other suffixes stay in the
    # original line. They are never sent to the student-data service.
    prefix = re.split(r"\(|\[|\s+[—–]\s+|\s+-\s+|[,;:]|\d", value, maxsplit=1)[0].strip()
    return " ".join(prefix.split()) if NAME.fullmatch(prefix) else None


def parse_list(body: str, previous: list[dict] | None = None) -> list[dict]:
    """Keep exact line text and newline style; remove only known generated tails."""
    known = previous if isinstance(previous, list) else []
    entries = []
    for index, complete_line in enumerate(body.splitlines(keepends=True)):
        line = complete_line.rstrip("\r\n")
        newline = complete_line[len(line):]
        match = LIST_LINE.fullmatch(line)
        if not match:
            continue
        value = match["value"]
        name = _name_from_value(value)
        if not name:
            continue
        base = line[:len(line) - len(match["space"])] if match["space"] else line
        for item in known:
            if not isinstance(item, dict) or item.get("name") != list(name_tokens(name)):
                continue
            tail = item.get("tail")
            if isinstance(tail, str) and tail and base.endswith(tail):
                base = base[:-len(tail)]
                break
        # A manually supplied date is authoritative for the note: do not erase
        # or replace it. The owner can remove it explicitly to ask for a refresh.
        date_scope = re.sub(r"\([^)]*(?:оплат\w*|аванс\w*|перевод\w*)[^)]*\)", "", base, flags=re.I)
        manual_date = bool(DATE_TEXT.search(date_scope))
        entries.append({"index": index, "name": name, "base": base,
                        "space": match["space"], "newline": newline,
                        "manual_date": manual_date})
    return entries


def roster_name(requested: str, source: str) -> tuple[str, bool]:
    """Use the list's surname/given-name order and only exact source words.

    JUMA stores the complete name in one field, entered in its UI as surname,
    given name, patronymic. Some imported records put the given name first.
    The first two words in the owner's roster establish the intended order;
    any remaining source words are preserved, never generated or expanded.
    """
    wanted = name_tokens(requested)[:2]
    available = source.split()
    selected = []
    for token in wanted:
        position = next((i for i, word in enumerate(available) if name_tokens(word) == (token,)), None)
        if position is None:
            raise ConnectorError("Не удалось подтвердить порядок ФИО. Список сохранён без изменений.")
        selected.append(available.pop(position))
    if len(selected) != 2:
        raise ConnectorError("Для списка нужны фамилия и имя каждого участника.")
    return " ".join(selected + available), bool(available)


class StudentBirthdays:
    def __init__(self, client, store, url=None, token=None):
        self.client, self.store = client, store
        self.url = (os.getenv("JUMA_STUDENTS_URL", "") if url is None else url).strip().rstrip("/")
        self.token = (os.getenv("JUMA_STUDENTS_TOKEN", "") if token is None else token).strip()
        try:
            parsed = urlsplit(self.url)
            self.configured = bool(parsed.scheme == "https" and parsed.hostname
                                   and not parsed.username and not parsed.password
                                   and not parsed.query and not parsed.fragment
                                   and self.token and "\n" not in self.token and "\r" not in self.token)
        except ValueError:
            self.configured = False
        self._status = "configured" if self.configured else "not_configured"

    def status(self) -> dict:
        return {"status": self._status, "read_only": True, "label": "База учеников JUMA",
                "description": "Поиск дат рождения для твоих рабочих списков."
                if self.configured else "Источник дат рождения ещё не подключён."}

    async def probe(self) -> dict:
        if not self.configured:
            return self.status()
        try:
            response = await self.client.get(self.url + "/v1/health",
                headers={"Authorization": "Bearer " + self.token}, timeout=8, follow_redirects=False)
            payload = response.json() if response.status_code == 200 and len(response.content) < 4096 else None
            ready = isinstance(payload, dict) and payload.get("status") == "ready" and payload.get("source") == "juma_students"
            self._status = "ready" if ready else "unavailable"
        except (httpx.HTTPError, ValueError):
            self._status = "unavailable"
        return self.status()

    async def lookup(self, names: list[str]) -> list[dict]:
        if not self.configured:
            raise ConnectorError("База учеников JUMA ещё не подключена. Даты рождения не добавлены.")
        unique = list(dict.fromkeys(names))
        if not unique or len(unique) > MAX_NAMES or any(not NAME.fullmatch(n) for n in unique):
            raise ConnectorError("Нужен список до 100 учеников с фамилией и именем в каждой строке.")
        try:
            response = await self.client.post(self.url + "/v1/birthdays",
                headers={"Authorization": "Bearer " + self.token}, json={"names": unique},
                timeout=12, follow_redirects=False)
            if response.status_code != 200:
                raise ConnectorError("Не удалось прочитать даты рождения из базы JUMA. Список сохранён без изменений.")
            if len(response.content) > MAX_RESPONSE_BYTES:
                raise ConnectorError("Источник вернул слишком много данных. Список сохранён без изменений.")
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("truncated") is not False:
                raise ValueError("Incomplete result")
            rows = payload.get("students")
            if not isinstance(rows, list) or len(rows) > MAX_ROWS:
                raise ValueError("Invalid rows")
            safe = []
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                    raise ValueError("Invalid row")
                name = " ".join(row["name"].split())
                if len(name) > 250 or not NAME.fullmatch(name):
                    raise ValueError("Invalid name")
                # Even a misconfigured bridge cannot inject unrelated people
                # or their dates into a note or an LLM tool result.
                if not any(name_matches(requested, name) for requested in unique):
                    continue
                hall = row.get("hall")
                birthdate = row.get("birthdate")
                if hall is not None and (not isinstance(hall, str) or len(hall) > 250):
                    raise ValueError("Invalid hall")
                if birthdate is not None and (not isinstance(birthdate, str) or len(birthdate) > 50):
                    raise ValueError("Invalid date")
                safe.append({"name": name, "hall": hall or "", "birthdate": birthdate})
            self._status = "ready"
            return safe
        except ConnectorError:
            self._status = "unavailable"
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            self._status = "unavailable"
            raise ConnectorError("Не удалось проверить ответ базы JUMA. Список сохранён без изменений.") from None

    async def enrich_note(self, note_id: str, expected_revision: str, action_key: str) -> dict:
        args = {"note_id": note_id, "expected_revision": expected_revision}
        prior = self.store.start_action(action_key, "enrich_note_birthdays", args)
        if prior["status"] == "succeeded":
            return prior["result"]
        if prior["status"] != "new":
            raise ConnectorError("Это обновление уже запускалось. Обнови заметку и проверь результат.",
                                 uncertain=prior["status"] in {"running", "unknown"})
        try:
            note = self.store.get_note(note_id)
            if note is None:
                raise NoteNotFoundError("Заметка не найдена.")
            if note["revision"] != expected_revision:
                raise NoteConflictError("Заметка уже изменилась. Открой её заново; новые данные сохранены.")
            previous = self.store.get_state(f"birthdays:note:{note_id}", [])
            entries = parse_list(note["body"], previous)
            if not entries or len(entries) > MAX_NAMES:
                raise ConnectorError("В заметке нужен список до 100 учеников: отдельная нумерованная строка с фамилией и именем.")
            requested = [e["name"] for e in entries if not e["manual_date"]]
            rows = await self.lookup(requested) if requested else []
            lines = note["body"].splitlines(keepends=True)
            items, metadata = [], []
            summary = dict.fromkeys(("matched", "missing", "ambiguous", "invalid", "existing"), 0)
            summary["total"] = len(entries)
            for entry in entries:
                item = {"name": entry["name"]}
                tail = ""
                candidates = [r for r in rows if name_matches(entry["name"], r["name"])]
                if entry["manual_date"]:
                    item["status"] = "existing"
                elif not candidates:
                    item["status"] = "missing"
                    tail = " — дата рождения не найдена"
                elif len(candidates) != 1:
                    item["status"] = "ambiguous"
                    item["matches"] = len(candidates)
                    tail = " — несколько совпадений, нужна проверка"
                else:
                    row = candidates[0]
                    birthdate = verified_date(row["birthdate"])
                    if birthdate:
                        item.update(status="matched", birthdate=birthdate, source_name=row["name"], hall=row["hall"])
                        tail = " — дата рождения: " + date.fromisoformat(birthdate).strftime("%d.%m.%Y")
                    elif row["birthdate"] is None or not row["birthdate"].strip():
                        item["status"] = "missing"
                        tail = " — дата рождения в базе не заполнена"
                    else:
                        item["status"] = "invalid"
                        tail = " — дату рождения в базе нужно проверить"
                summary[item["status"]] += 1
                items.append(item)
                lines[entry["index"]] = entry["base"] + tail + entry["space"] + entry["newline"]
                if tail:
                    metadata.append({"name": list(name_tokens(entry["name"])), "tail": tail})
            updated = self.store.update_note(note_id, note["title"], "".join(lines), expected_revision,
                                              birthday_metadata=metadata)
            result = {"note": updated, "summary": summary, "items": items}
            self.store.finish_action(action_key, "succeeded", result)
            return result
        except (ConnectorError, NoteConflictError, NoteNotFoundError, ValueError) as exc:
            self.store.finish_action(action_key, "failed", {"error": str(exc)})
            raise
        except Exception:
            self.store.finish_action(action_key, "unknown", {"error": "Результат обновления нужно проверить."})
            raise ConnectorError("Результат обновления нужно проверить в заметке.", uncertain=True) from None

    async def format_note_roster(self, note_id: str, expected_revision: str, action_key: str) -> dict:
        """Replace the selected note's body with verified FIO/date rows only.

        This intentionally removes comments/payment information, so callers
        must have the owner's explicit instruction to make a clean roster.
        Every row must match uniquely and have a valid date before any write.
        Missing patronymics are reported rather than invented.
        """
        args = {"note_id": note_id, "expected_revision": expected_revision}
        prior = self.store.start_action(action_key, "format_note_roster", args)
        if prior["status"] == "succeeded":
            return prior["result"]
        if prior["status"] != "new":
            raise ConnectorError("Это оформление списка уже запускалось. Обнови заметку и проверь результат.",
                                 uncertain=prior["status"] in {"running", "unknown"})
        try:
            note = self.store.get_note(note_id)
            if note is None:
                raise NoteNotFoundError("Заметка не найдена.")
            if note["revision"] != expected_revision:
                raise NoteConflictError("Заметка уже изменилась. Открой её заново; новые данные сохранены.")
            previous = self.store.get_state(f"birthdays:note:{note_id}", [])
            entries = parse_list(note["body"], previous)
            listed_count = sum(bool(LIST_LINE.fullmatch(line)) for line in note["body"].splitlines())
            if not entries or len(entries) > MAX_NAMES or len(entries) != listed_count:
                raise ConnectorError("Не удалось прочитать все строки списка. Нужны фамилия и имя в каждой нумерованной строке; заметка не изменена.")
            rows = await self.lookup([entry["name"] for entry in entries])
            summary = {"total": len(entries), "matched": 0, "missing_patronymic": 0,
                       "missing": 0, "ambiguous": 0, "invalid": 0}
            formatted, items = [], []
            for index, entry in enumerate(entries, start=1):
                candidates = [row for row in rows if name_matches(entry["name"], row["name"])]
                if not candidates:
                    summary["missing"] += 1
                    continue
                if len(candidates) != 1:
                    summary["ambiguous"] += 1
                    continue
                row = candidates[0]
                birthdate = verified_date(row["birthdate"])
                if birthdate is None:
                    field = "missing" if row["birthdate"] is None or not row["birthdate"].strip() else "invalid"
                    summary[field] += 1
                    continue
                full_name, has_patronymic = roster_name(entry["name"], row["name"])
                summary["matched"] += 1
                if not has_patronymic:
                    summary["missing_patronymic"] += 1
                formatted.append(f"{index}. {full_name} — {date.fromisoformat(birthdate).strftime('%d.%m.%Y')}")
                items.append({"name": full_name, "source_name": row["name"], "birthdate": birthdate,
                              "status": "matched", "has_patronymic": has_patronymic})
            if summary["matched"] != summary["total"]:
                raise ConnectorError("Не удалось подтвердить все ФИО и даты: "
                    f"не хватает данных — {summary['missing']}, неоднозначно — {summary['ambiguous']}, "
                    f"дату нужно проверить — {summary['invalid']}. Список сохранён без изменений.")
            updated = self.store.update_note(note_id, note["title"], "\n".join(formatted), expected_revision,
                                              birthday_metadata=[])
            result = {"note": updated, "summary": summary, "items": items}
            self.store.finish_action(action_key, "succeeded", result)
            return result
        except (ConnectorError, NoteConflictError, NoteNotFoundError, ValueError) as exc:
            self.store.finish_action(action_key, "failed", {"error": str(exc)})
            raise
        except Exception:
            self.store.finish_action(action_key, "unknown", {"error": "Результат оформления нужно проверить."})
            raise ConnectorError("Результат оформления нужно проверить в заметке.", uncertain=True) from None
