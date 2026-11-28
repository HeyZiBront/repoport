"""
Части ФИО в полях с говорящими именами.

Детектор ``persons`` ищет ФИО в свободном тексте и не маскирует одиночные
слова. Но в моделях, фикстурах и JSON ФИО обычно разложено по полям:
``{"name": "Алина", "surname": "Морозова"}``. Здесь такие значения
маскируются по имени ключа — так же, как значения секретов по ключу
``password``: ключ остаётся видимым, заменяется только значение.

Поддерживаемые записи:

- словари, JSON, аргументы и присваивания: ``"surname": "Морозова"``,
  ``last_name="Морозова"``, ``self.surname = "Морозова"``,
  ``surname: str = "Морозова"``, ``user.surname == "Морозова"``;
- YAML и ``.env`` без кавычек: ``surname: Морозова``, ``SURNAME=Морозова``;
- XML: ``<surname>Морозова</surname>``.

Классы ключей:

- фамилия, имя, отчество (``surname``, ``last_name``, ``first_name``,
  ``patronymic``, ``фамилия``…) и полное ФИО (``fio``, ``full_name``) —
  маскируется любое значение из слов на кириллице;
- просто ``name`` (в том числе ``user_name``, ``displayName``) — им
  называют что угодно, поэтому значение маскируется, только если это имя
  из словаря («Алина») или ФИО, найденное детектором.

Значения латиницей, с цифрами, шаблоны (``{name}``) и заглушки («Не
указано», «Тест») не маскируются.
"""

from __future__ import annotations

import re

from repoport.masking.persons import analyze_word, find_person_spans, is_stop_word

#: Классы ключей.
FIRST, LAST, MIDDLE, FULL, NAME = "first", "last", "middle", "full", "name"

_SEP = r"[_\-]?"

#: Ключи латиницей (без учёта регистра) → класс. Длинные варианты раньше.
_LATIN_KEYS = (
    rf"first{_SEP}name|given{_SEP}name|last{_SEP}name|family{_SEP}name|sur{_SEP}name"
    rf"|middle{_SEP}name|second{_SEP}name|patronymic|full{_SEP}name|fio|name"
)
_CYRILLIC_KEYS = "фамилия|имя|отчество|фио"

_KEY_CLASSES: dict[str, str] = {
    "firstname": FIRST, "givenname": FIRST, "имя": FIRST,
    "lastname": LAST, "familyname": LAST, "surname": LAST, "фамилия": LAST,
    "middlename": MIDDLE, "secondname": MIDDLE, "patronymic": MIDDLE, "отчество": MIDDLE,
    "fullname": FULL, "fio": FULL, "фио": FULL,
    "name": NAME,
}

#: Ключ: необязательный префикс (``user_``, ``self.``, ``userLast…``) и
#: ключевое слово как последний компонент идентификатора. Префикс ленивый,
#: чтобы ``firstName`` читался как ``firstName``, а не ``first`` + ``Name``.
_KEY = (
    r"(?:(?<![A-Za-z0-9_])(?:[A-Za-z0-9]+[_.\-]|[a-z0-9]+(?=[A-Z]))*?"
    rf"(?P<kw>(?i:{_LATIN_KEYS}))(?![A-Za-z0-9])"
    rf"|(?<!\w)(?P<rkw>(?i:{_CYRILLIC_KEYS}))(?!\w))"
    r"['\"]?"
)

#: Значение в кавычках; фигурные скобки исключены (f-строки и шаблоны).
_QUOTED = r"(?:[rRbBuU]{0,2}\"(?P<dq>[^\"\r\n\\{}]*)\"|[rRbBuU]{0,2}'(?P<sq>[^'\r\n\\{}]*)')"

#: Значение без кавычек: только слова на кириллице до конца строки.
_BARE = r"(?P<bare>[А-ЯЁа-яё][А-ЯЁа-яё.\- \t‐-—]*?)[ \t]*(?:#.*)?\r?$"

#: Присваивание, пара через двоеточие, сравнение, аннотация типа.
_ASSIGN_RE = re.compile(
    _KEY
    + r"(?:[ \t]*:[ \t]*[A-Za-z_][\w.\[\], |]*?)?"  # необязательная аннотация
    + r"[ \t]*(?:==|=|:)[ \t]*"
    + _QUOTED
)

#: YAML без кавычек: ``surname: Морозова``, в том числе элемент списка.
_YAML_RE = re.compile(r"(?m)^[ \t]*(?:-[ \t]+)?" + _KEY + r"[ \t]*:[ \t]+" + _BARE)

#: Строка .env: ``SURNAME=Морозова`` без отступа.
_ENV_RE = re.compile(r"(?m)^(?:export[ \t]+)?" + _KEY + r"=" + _BARE)

#: XML: ``<surname>Морозова</surname>``.
_XML_RE = re.compile(
    rf"<(?P<tag>(?i:{_LATIN_KEYS}|{_CYRILLIC_KEYS}))(?:\s[^<>]*)?>(?P<xml>[^<>\r\n]+)</(?P=tag)>"
)

_RULES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (_XML_RE, ("xml",)),
    (_ASSIGN_RE, ("dq", "sq")),
    (_YAML_RE, ("bare",)),
    (_ENV_RE, ("bare",)),
)

#: Слово на кириллице (возможно, через дефис или тире) или инициал.
_WORD_RE = re.compile(r"[А-ЯЁа-яё]+(?:[-‐-—][А-ЯЁа-яё]+)*")
_INITIAL_RE = re.compile(r"[А-ЯЁ]\.(?:[А-ЯЁ]\.)?")

#: Заглушки и подписи вместо значения: «Не указано», «Тест», «Обязательное».
_DUMMY_VALUES: frozenset[str] = frozenset(
    """
    неизвестно неизвестен неизвестна указан указана указано пусто пустой
    отсутствует тест тестовый тестовая тестовое пример значение строка
    поле обязательно обязательное обязательный введите укажите заполните
    неверно неверный неверное некорректно некорректный ошибка формат
    пользователь пользователя клиент сотрудник гость аноним администратор
    """.split()
)

#: Начала слов «фамилия», «имя», «отчество», «ФИО» во всех формах: значение
#: с ними — подпись поля («Фамилия», «Введите имя»), а не ФИО.
_LABEL_PREFIXES: tuple[str, ...] = ("фамил", "отчеств", "имя", "имен", "имени", "фио")

#: Максимум слов в значении поля.
_MAX_WORDS = {FIRST: 3, LAST: 3, MIDDLE: 3, FULL: 5, NAME: 4}


def _key_class(match: re.Match[str]) -> str | None:
    """Определяет класс ключа по совпадению."""
    groups = match.groupdict()
    raw = groups.get("kw") or groups.get("rkw") or groups.get("tag") or ""
    return _KEY_CLASSES.get(re.sub(r"[_\-]", "", raw.lower()))


def accept_value(key_class: str, value: str) -> bool:
    """
    Решает, является ли значение поля частью ФИО.

    Args:
        key_class: класс ключа (FIRST, LAST, MIDDLE, FULL, NAME).
        value: значение без кавычек и крайних пробелов.

    Returns:
        bool: True, если значение нужно маскировать.
    """
    words = value.split()
    if not words or len(words) > _MAX_WORDS[key_class]:
        return False

    for word in words:
        if _INITIAL_RE.fullmatch(word):
            continue
        if not _WORD_RE.fullmatch(word) or not analyze_word(word).capitalized:
            return False  # латиница, цифры, строчные, смешанный регистр
    plain = [analyze_word(w) for w in words if not _INITIAL_RE.fullmatch(w)]
    if not plain:
        return key_class == FULL
    for info in plain:
        if is_stop_word(info.norm) or info.norm in _DUMMY_VALUES:
            return False  # «Не указано», «Тест», «Неверный формат»
        if info.norm.startswith(_LABEL_PREFIXES):
            return False  # подпись поля: «Фамилия», «Имя пользователя»

    if key_class != NAME:
        if len(plain) == 1:
            return True
        # Несколько слов: хотя бы одно похоже на часть ФИО.
        return any(
            info.name is not None or info.surname is not None or info.patronymic is not None
            for info in plain
        ) or find_person_spans(value) == [(0, len(value))]

    # Просто «name»: имя из словаря или ФИО, найденное детектором.
    if len(words) == 1:
        info = analyze_word(words[0])
        return info.capitalized and info.name is not None and not info.name.ambiguous
    return find_person_spans(value) == [(0, len(value))]


def find_person_field_spans(text: str) -> list[tuple[int, int]]:
    """
    Находит значения полей с частями ФИО.

    Args:
        text: исходный текст.

    Returns:
        list[tuple[int, int]]: границы значений (без кавычек и пробелов),
            без пересечений, в порядке следования.
    """
    if not re.search("[А-Яа-яЁё]", text):
        return []

    spans: list[tuple[int, int]] = []
    for pattern, groups in _RULES:
        for match in pattern.finditer(text):
            key_class = _key_class(match)
            if key_class is None:
                continue
            group = next((g for g in groups if match.group(g)), None)
            if group is None:
                continue
            start, end = match.span(group)
            raw = text[start:end]
            # Крайние пробелы остаются в тексте, в плейсхолдер — только значение.
            start += len(raw) - len(raw.lstrip())
            end -= len(raw) - len(raw.rstrip())
            if start < end and accept_value(key_class, text[start:end]):
                spans.append((start, end))

    spans.sort()
    result: list[tuple[int, int]] = []
    for span in spans:
        if not result or span[0] >= result[-1][1]:
            result.append(span)
    return result
