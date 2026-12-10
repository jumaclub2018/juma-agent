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
