"""Conservative Russian request-prefix handling for owner-reviewed voice text.

Only a recognised conversational introduction and first action word can
change. The rest of the user's wording (including quoted message content)
is retained exactly. No inferred recipient, content, or permission.
"""
from __future__ import annotations

import re

# Imperatives are already supported by the command engine. Colloquial
# infinitives and feminine forms are accepted only after a request intro.
_ACTIONS = {
    "напиши": ("напиши", "напишите", "написать", "напишешь", "написала", "напишем"),
    "отправь": ("отправь", "отправьте", "отправить", "отправишь", "отправила", "отправим"),
    "передай": ("передай", "передать", "передашь", "передала", "передадим"),
    "сообщи": ("сообщи", "сообщить", "сообщишь", "сообщила", "сообщим"),
    "ответь": ("ответь", "ответить", "ответишь", "ответила", "ответим"),
    "найди": ("найди", "найти", "найдешь", "нашла", "найдем"),
    "поищи": ("поищи", "поискать", "поищешь", "поискала", "поищем"),
    "проверь": ("проверь", "проверить", "проверишь", "проверила", "проверим"),
    "посмотри": ("посмотри", "посмотреть", "посмотришь", "посмотрела", "посмотрим"),
    "покажи": ("покажи", "показать", "покажешь", "показала", "покажем"),
    "прочитай": ("прочитай", "прочитать", "прочитаешь", "прочитала", "прочитаем"),
    "запиши": ("запиши", "записать", "запишешь", "записала", "запишем"),
    "добавь": ("добавь", "добавить", "добавишь", "добавила", "добавим"),
    "создай": ("создай", "создать", "создашь", "создала", "создадим"),
    "запланируй": ("запланируй", "запланировать", "запланируешь", "запланировала", "запланируем"),
    "напомни": ("напомни", "напомнить", "напомнишь", "напомнила", "напомним"),
    "сохрани": ("сохрани", "сохранить", "сохранишь", "сохранила", "сохраним"),
    "запомни": ("запомни", "запомнить", "запомнишь", "запомнила", "запомним"),
    "перенеси": ("перенеси", "перенести", "перенесешь", "перенесла", "перенесем"),
    "измени": ("измени", "изменить", "изменишь", "изменила", "изменим"),
    "отметь": ("отметь", "отметить", "отметишь", "отметила", "отметим"),
    "расскажи": ("расскажи", "рассказать", "расскажешь", "рассказала"),
    "объясни": ("объясни", "объяснить", "объяснишь", "объяснила"),
}
_FORMS = {form: action for action, forms in _ACTIONS.items() for form in forms}
_FILLER = re.compile(r"^(слушай|ну|так|пожалуйста|давай)\b(?:\s*[,.:]\s*|\s+)", re.I)
_POLITE = re.compile(
    r"^(?:(?:ты\s+)?(?:можешь|можете|могла\s+бы|не\s+могла\s+бы|могли\s+бы)"
    r"|(?:ты\s+бы\s+могла)"
    r"|(?:мне\s+(?:нужно|надо)|я\s+хочу)\s*,?\s+чтобы\s+ты)\b(?:\s*,\s*|\s+)",
    re.I,
)
_WORD = re.compile(r"^[а-яё]+", re.I)


def natural_request(text: str) -> str:
    """Normalise only a direct, owner-reviewed request's beginning."""
    if not isinstance(text, str):
        return text
    value = text.lstrip()
    if not value:
        return text
    introduced = False
    for _ in range(4):
        m = _FILLER.match(value)
        if not m:
            break
        introduced |= m.group(1).casefold() == "давай"
        value = value[m.end():]
    m = _POLITE.match(value)
    if m:
        introduced = True
        value = value[m.end():]
        for _ in range(2):
            filler = re.match(r"^(?:пожалуйста|мне|для\s+меня)\b(?:\s*,\s*|\s+)", value, re.I)
            if not filler:
                break
            value = value[filler.end():]
    word = _WORD.match(value)
    if not word:
        return text
    form = word.group().casefold().replace("ё", "е")
    action = _FORMS.get(form)
    if action is None or (not introduced and form != action):
        return text
    # A full stop after the action is kept, just like all following content.
    # Do not rewrite negative/conditional language, quotes, or dictation.
    return action.capitalize() + value[word.end():]


def starts_request(text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    value = natural_request(text).lstrip()
    word = _WORD.match(value)
    return bool(word and word.group().casefold().replace("ё", "е") in _ACTIONS)


# Spoken headers are metadata, not message content. These patterns operate
# only on the part before an explicit dictation boundary.
_SEND_START = re.compile(r"^(?:напиши|напишите|отправь|отправьте|передай|сообщи|ответь|пошли|отошли)\b\s*", re.I)
_TELEGRAM = r"telegram|телеграм(?:е|ме|м)?|телеграмм"
_MAX = r"max|макс(?:е)?"
_PLATFORM = re.compile(r"\b(?:в|через|по)\s+(?:мессенджер[еу]?\s+)?(" + _TELEGRAM + "|" + _MAX + r")\b", re.I)
_HEADER_WORDS = re.compile(r"^(?:(?:пожалуйста|мне|сообщение|сообщеньице|текст|личное\s+сообщение|в\s+чат|чату|контакту|контакт|для|кому)\b[\s,:—–]*)+", re.I)
_HEADER_END = re.compile(r"(?:\s+(?:сообщение|сообщеньице|текст|пожалуйста))+$", re.I)
_BOUNDARY = re.compile(r"[,:\u2014\u2013]\s*|\b(?:что|со\s+словами|с\s+текстом|следующее)\b\s*|(?=[«“\"])", re.I)


def _send_header(value):
    platforms = {_PLATFORM_KIND(m.group(1)) for m in _PLATFORM.finditer(value)}
    if len(platforms) > 1:
        return None
    cleaned = _PLATFORM.sub(" ", value).strip(" \t,:\u2014\u2013")
    cleaned = _HEADER_WORDS.sub("", cleaned).strip(" \t,:\u2014\u2013")
    cleaned = _HEADER_END.sub("", cleaned).strip(" \t,:\u2014\u2013")
    cleaned = _HEADER_WORDS.sub("", cleaned).strip(" \t,:\u2014\u2013")
    # Do not let a quoted name, a discussion about somebody, or punctuation
    # from a second clause become an inferred destination.
    if (not cleaned or len(cleaned) > 240 or re.search(r"[,:\u2014\u2013«»“”\";!?]", cleaned)
            or re.search(r"\b(?:про|об|о|от|если|когда|или|либо|затем|потом)\b", cleaned, re.I)):
        return None
    return cleaned, next(iter(platforms), None)


def _PLATFORM_KIND(value):
    return "max" if value.casefold() in {"max", "макс", "максе"} else "telegram"


def reviewed_send_parts(text):
    """Extract an explicitly dictated address/body without guessing names.

    A colon after the messenger, e.g. 'в Телеграме: Рощин, привет',
    is a header separator, not the beginning of the message. The caller
    resolves the resulting reference against authorised connector targets.
    """
    value = natural_request(text).strip()
    start = _SEND_START.match(value)
    if not start:
        return None
    tail = value[start.end():].strip()
    for mark in _BOUNDARY.finditer(tail):
        header = _send_header(tail[:mark.start()])
        if not header:
            continue
        body = tail[mark.end():].strip()
        body = re.sub(r"^(?:что|со\s+словами|с\s+текстом|следующее)\b[\s,:]*", "", body, count=1, flags=re.I)
        # A spoken pause can precede the messenger or the word 'сообщение';
        # in that case continue scanning for the actual dictation boundary.
        if _PLATFORM.match(body) or re.match(r"^(?:сообщение|текст)\s*[,:\u2014\u2013]", body, re.I):
            continue
        quote = re.fullmatch(r"«([^»]*)»|“([^”]*)”|\"([^\"]*)\"", body, re.S)
        if quote:
            body = next(part for part in quote.groups() if part is not None).strip()
        if body:
            return {"reference": header[0], "platform": header[1], "body": body}
    header = _send_header(tail.rstrip("."))
    if header:
        return {"reference": header[0], "platform": header[1], "body": None}
    return None
