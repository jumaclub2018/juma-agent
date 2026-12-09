"""Deterministic matching of registered aliases, not a contact directory.

Russian full names may be reordered and declined. We generate forms from the
stored name; we never use edit distance, transliteration, nicknames or a guessed
surname. Every possible registered match is returned for the caller to resolve.
"""
from __future__ import annotations

import re
import unicodedata
from itertools import permutations


FIRST_NAMES = frozenset("""
александр алексей анатолий андрей антон аркадий арсений артем артур борис
вадим валентин валерий василий виктор виталий владимир владислав вячеслав
геннадий георгий глеб григорий даниил денис дмитрий евгений егор захар игорь
иван илья кирилл константин лев леонид максим матвей михаил никита николай
олег павел петр роман руслан семен сергей станислав степан тимофей тимур
федор эдуард юрий ярослав
александра алина алла анастасия ангелина анна антонина валентина валерия
вера вероника виктория галина дарья диана евгения екатерина елена елизавета
жанна зинаида зоя инна ирина ксения лариса лидия любовь людмила маргарита
марина мария надежда наталия наталья нина оксана олеся ольга полина раиса
светлана софия софья таисия тамара татьяна ульяна юлия яна
""".split())
SPECIAL_FORMS = {
    "илья": {"илья", "ильи", "илье", "илью", "ильей", "ильею"},
    "павел": {"павел", "павла", "павлу", "павлом", "павле"},
    "лев": {"лев", "льва", "льву", "львом", "льве"},
    "любовь": {"любовь", "любови", "любовью"},
}
CYRILLIC_NAME = re.compile(r"[а-я]+(?:-[а-я]+)*")
WORDS = re.compile(r"[\w@]+(?:-[\w]+)*", re.UNICODE)


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е").split())


def _parts(alias: str) -> tuple[str, str]:
    alias = normalize(alias)
    # These are precisely the disambiguators added by business.available_alias.
    # They do not make a second person disappear when the owner says only the
    # shared full name. Saying the suffix explicitly can select that person.
    match = re.fullmatch(r"(.+?)(\s+@[a-z0-9_]{1,64}|\s+-?\d+(?:\s+\(\d+\))?)", alias)
    return (match.group(1), match.group(2)) if match else (alias, "")


def _forms(word: str, *, first: bool = False) -> set[str]:
    if "-" in word:
        # Compound names are exact-only; declining only half can change identity.
        return {word}
    if first and word in SPECIAL_FORMS:
        return SPECIAL_FORMS[word]
    result = {word}
    if not first and word.endswith(("ова", "ева", "ина", "ына")):
        return result | {word[:-1] + x for x in ("ой", "ою", "у")}
    if not first and word.endswith(("ский", "цкий")):
        return result | {word[:-2] + x for x in ("ого", "ому", "им", "ом")}
    if not first and word.endswith(("ый", "ой")):
        return result | {word[:-2] + x for x in ("ого", "ому", "ым", "ом")}
    if not first and word.endswith("ая"):
        return result | {word[:-2] + x for x in ("ой", "ою", "ую")}
    if not first and word.endswith("яя"):
        return result | {word[:-2] + x for x in ("ей", "ею", "юю")}
    if not first and word.endswith(("ов", "ев", "ин", "ын")):
        return result | {word + x for x in ("а", "у", "ым", "е")}
    if not first and word.endswith(("ко", "их", "ых", "е", "и", "о", "у", "ю")):
        return result
    if word.endswith("ия"):
        return result | {word[:-1] + x for x in ("и", "ю", "ей", "ею")}
    if word.endswith("ий"):
        return result | {word[:-1] + x for x in ("я", "ю", "ем", "и")}
    if word.endswith(("й", "ь")):
        return result | {word[:-1] + x for x in ("я", "ю", "ем", "е")}
    if word.endswith("а"):
        vowel = "и" if word[-2:-1] in "гкхжчшщ" else "ы"
        return result | {word[:-1] + x for x in (vowel, "е", "у", "ой", "ою")}
    if word.endswith("я"):
        return result | {word[:-1] + x for x in ("и", "е", "ю", "ей", "ею")}
    if word[-1:] in "бвгджзклмнпрстфхцчшщ":
        return result | {word + x for x in ("а", "у", "ом", "е")}
    return result


def _name_forms(alias: str) -> list[set[str]] | None:
    words = _parts(alias)[0].split()
    # A full registered name is required. A lone first name or surname is not
    # expanded to whichever similarly named contact happens to be available.
    if not 2 <= len(words) <= 3 or not all(CYRILLIC_NAME.fullmatch(w) for w in words):
        return None
    if not any(w in FIRST_NAMES for w in words):
        return None
    return [_forms(word, first=word in FIRST_NAMES) for word in words]


def _same_name(words: list[str], forms: list[set[str]]) -> bool:
    return len(words) == len(forms) and any(
        all(word in variants for word, variants in zip(words, order))
        for order in permutations(forms)
    )


def alias_candidates(reference: str, targets: list[dict]) -> list[dict]:
    """Resolve an entire model/user reference to all compatible known targets."""
    reference = normalize(reference)
    reference_base, reference_suffix = _parts(reference)
    words = reference_base.split()
    found = []
    for target in targets:
        alias = normalize(target["alias"])
        forms = _name_forms(alias)
        suffix = _parts(alias)[1]
        if reference == alias or forms and _same_name(words, forms) and (not reference_suffix or reference_suffix == suffix):
            found.append(target)
    return _unique(found)


def _unique(targets: list[dict]) -> list[dict]:
    result, seen = [], set()
    for target in targets:
        identity = (target["platform"], str(target["chat_id"]))
        if identity not in seen:
            result.append(target)
            seen.add(identity)
    return result


def _spans(text: str, alias: str) -> list[tuple[int, int]]:
    alias = normalize(alias)
    spans = [(m.start(), m.end()) for m in re.finditer(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", text)]
    forms = _name_forms(alias)
    suffix = _parts(alias)[1]
    if forms:
        words = list(WORDS.finditer(text))
        size = len(forms)
        for start in range(len(words) - size + 1):
            group = words[start:start + size]
            if any(text[a.end():b.start()].strip() for a, b in zip(group, group[1:])):
                continue
            if _same_name([w.group() for w in group], forms):
                spans.append((group[0].start(), group[-1].end()))
                if suffix and re.match(re.escape(suffix) + r"(?!\w)", text[group[-1].end():]):
                    spans.append((group[0].start(), group[-1].end() + len(suffix)))
    return spans


def without_recipient(text: str, target: dict) -> str:
    """Remove complete occurrences to detect a send command with no payload."""
    text = normalize(text)
    for start, end in sorted(set(_spans(text, target["alias"])), reverse=True):
        text = text[:start] + " " * (end - start) + text[end:]
    return text


def mentioned_recipients(text: str, targets: list[dict]) -> list[dict]:
    """Find complete registered names, keeping ambiguity between identities."""
    text = normalize(text)
    matches = []
    for target in targets:
        for start, end in _spans(text, target["alias"]):
            # A person mentioned as a topic/source is not the addressee.
            if re.search(r"\b(?:про|о|об|от)\s*$", text[:start]):
                continue
            matches.append((start, end, target))
    # A full named contact is more specific than a registered short alias inside
    # the very same phrase. Equal-span matches remain ambiguous.
    found = [target for start, end, target in matches if not any(
        a <= start and end <= b and (a < start or end < b) for a, b, _ in matches
    )]
    return _unique(found)


def address_context(text: str) -> str:
    """Separate unquoted message body from owner address/clarification text.

    The caller already strips quotes. This is intentionally conservative: names
    appearing only after a colon or 'со словами/что' cannot authorize sending.
    """
    lines = []
    for line in text.splitlines():
        line = re.sub(r"^\s*Уточнение владельца:\s*", "", line, flags=re.I)
        line = re.split(r":|[—–]|\b(?:со\s+словами|с\s+текстом|следующее|что)\b", line, maxsplit=1, flags=re.I)[0]
        lines.append(line)
    return "\n".join(lines)
