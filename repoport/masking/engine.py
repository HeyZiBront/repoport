"""
Движок маскирования и обратного восстановления текста.

Маскирование обратимо: каждое найденное значение заменяется на стабильный
типизированный плейсхолдер, а соответствие сохраняется в ``MaskMap``.

Свойства, на которые опирается остальная утилита:

- **идемпотентность** — повторное маскирование уже замаскированного текста
  ничего не меняет: значения, содержащие плейсхолдер, пропускаются;
- **стабильность** — одно и то же значение всегда получает один и тот же
  плейсхолдер, поэтому повторная генерация не создаёт ложных изменений;
- **обратимость** — ``unmask_text`` восстанавливает исходный текст,
  включая исходный регистр пользовательских терминов и падеж ФИО.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from repoport.masking.mask_map import (
    KIND_HOST,
    KIND_LITERAL,
    KIND_PERSON,
    KIND_SECRET,
    KIND_TERM,
    KIND_URL,
    PLACEHOLDER_RE,
    MaskMap,
)
from repoport.masking.hosts import HostRule, find_host_spans
from repoport.masking.patterns import RULES, Rule
from repoport.masking.person_fields import find_person_field_spans
from repoport.masking.persons import find_person_spans, normalize_ignore_list, normalize_phrase
from repoport.masking.url_ignore import UrlIgnoreRule, is_url_ignored

#: Префикс, включающий режим подстроки для пользовательского термина.
SUBSTRING_PREFIX = "~"


@dataclass
class MaskingStats:
    """
    Статистика одного прохода маскирования.

    Attributes:
        replacements: количество замен по типам значений.
    """

    replacements: Counter[str] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        """Общее количество выполненных замен."""
        return sum(self.replacements.values())


@dataclass(frozen=True)
class TermRule:
    """
    Скомпилированное правило для пользовательского термина.

    Attributes:
        pattern: регулярное выражение для поиска термина.
    """

    pattern: re.Pattern[str]


def compile_term_rules(terms: list[str]) -> list[TermRule]:
    """
    Компилирует правила поиска пользовательских терминов.

    Режимы:
    - обычная строка (``internal-host``) — совпадение как целого слова,
      подстроки внутри идентификаторов не затрагиваются;
    - строка с префиксом ``~`` (``~ProjectX``) — совпадение в том числе
      внутри других слов.

    Термины сортируются по убыванию длины, чтобы длинные фразы маскировались
    раньше своих частей.

    Args:
        terms: список терминов из раздела ``[mask].terms`` настроек.

    Returns:
        list[TermRule]: скомпилированные правила.
    """
    unique: dict[tuple[bool, str], str] = {}
    for term in terms:
        raw = term.strip()
        substring_mode = raw.startswith(SUBSTRING_PREFIX)
        value = raw[len(SUBSTRING_PREFIX):] if substring_mode else raw
        if not value:
            continue
        unique.setdefault((substring_mode, value.casefold()), value)

    ordered = sorted(unique.items(), key=lambda item: len(item[1]), reverse=True)

    rules: list[TermRule] = []
    for (substring_mode, _), value in ordered:
        escaped = re.escape(value)
        if substring_mode or re.search(r"\s", value) is not None:
            pattern = re.compile(escaped, flags=re.IGNORECASE | re.UNICODE)
        else:
            pattern = re.compile(rf"(?<!\w){escaped}(?!\w)", flags=re.IGNORECASE | re.UNICODE)
        rules.append(TermRule(pattern=pattern))

    return rules


@dataclass(frozen=True)
class PersonRule:
    """
    Настройки автоматического маскирования ФИО.

    Attributes:
        ignore: нормализованные фразы, которые не считаются ФИО
            (``[mask].persons_ignore``).
    """

    ignore: frozenset[str] = frozenset()


#: Правило по умолчанию: ФИО маскируются, исключений нет.
DEFAULT_PERSON_RULE = PersonRule()


def compile_person_rule(enabled: bool, ignore: list[str] | tuple[str, ...] = ()) -> PersonRule | None:
    """
    Готовит правило маскирования ФИО из настроек.

    Args:
        enabled: значение ``[mask].persons``.
        ignore: фразы из ``[mask].persons_ignore``; сравниваются с найденным
            ФИО целиком без учёта регистра, «ё»/«е», вида тире и пробелов.

    Returns:
        PersonRule | None: правило либо None, если маскирование ФИО выключено.
    """
    if not enabled:
        return None
    return PersonRule(ignore=normalize_ignore_list(list(ignore)))


def _pick_group(match: re.Match[str], group: int | str | tuple[str, ...]) -> int | str | None:
    """
    Выбирает группу совпадения, значение которой нужно заменить.

    Args:
        match: совпадение правила.
        group: номер, имя или кортеж имён групп из правила.

    Returns:
        int | str | None: первая непустая группа либо None, если заменять нечего
            (например, значение в кавычках пустое: ``password = ""``).
    """
    candidates = group if isinstance(group, tuple) else (group,)
    for candidate in candidates:
        try:
            value = match.group(candidate)
        except IndexError:  # pragma: no cover - защита от опечатки в имени группы
            continue
        if value:
            return candidate
    return None


def _apply_rule(
    text: str,
    rule: Rule,
    mask_map: MaskMap,
    stats: MaskingStats,
    url_ignore: UrlIgnoreRule | None = None,
    secret_ignore: frozenset[str] | None = None,
) -> str:
    """
    Применяет одно правило автоматического маскирования.

    Args:
        text: исходный текст.
        rule: правило маскирования.
        mask_map: карта маскирования (пополняется при необходимости).
        stats: статистика замен.
        url_ignore: белый список URL, которые не маскируются.
        secret_ignore: значения, которые не считаются секретами.

    Returns:
        str: текст после применения правила.
    """

    def replace(match: re.Match[str]) -> str:
        """Заменяет целевую часть совпадения на плейсхолдер."""
        whole = match.group(0)

        group = _pick_group(match, rule.group)
        if group is None:
            return whole

        target = match.group(group)
        if PLACEHOLDER_RE.search(target):
            return whole
        if rule.accept is not None and not rule.accept(match, target):
            return whole
        if (
            rule.kind == KIND_SECRET
            and secret_ignore is not None
            and target in secret_ignore
        ):
            return whole
        if (
            rule.kind == KIND_URL
            and url_ignore is not None
            and is_url_ignored(target, url_ignore)
        ):
            return whole

        placeholder = mask_map.placeholder_for(rule.kind, target)
        stats.replacements[rule.kind] += 1

        if group == 0:
            return placeholder

        start, end = match.span(group)
        offset = match.start()
        return whole[: start - offset] + placeholder + whole[end - offset:]

    return rule.pattern.sub(replace, text)


def _apply_host_rule(
    text: str,
    host_rule: HostRule,
    mask_map: MaskMap,
    stats: MaskingStats,
) -> str:
    """Заменяет найденные hostname на стабильные HOST-плейсхолдеры."""
    spans = find_host_spans(text, host_rule)
    if not spans:
        return text

    parts: list[str] = []
    position = 0
    for start, end in spans:
        found = text[start:end]
        parts.append(text[position:start])
        parts.append(mask_map.placeholder_for(KIND_HOST, found))
        stats.replacements[KIND_HOST] += 1
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _apply_term_rule(
    text: str,
    term_rule: TermRule,
    mask_map: MaskMap,
    stats: MaskingStats,
) -> str:
    """
    Применяет одно правило пользовательского термина.

    Плейсхолдер выдаётся на каждое уникальное написание термина, поэтому при
    обратном восстановлении сохраняется исходный регистр.

    Args:
        text: исходный текст.
        term_rule: правило термина.
        mask_map: карта маскирования.
        stats: статистика замен.

    Returns:
        str: текст после применения правила.
    """

    def replace(match: re.Match[str]) -> str:
        """Заменяет найденное написание термина на плейсхолдер."""
        found = match.group(0)
        if PLACEHOLDER_RE.search(found):
            return found

        placeholder = mask_map.placeholder_for(KIND_TERM, found)
        stats.replacements[KIND_TERM] += 1
        return placeholder

    return term_rule.pattern.sub(replace, text)


def _apply_person_rule(
    text: str,
    person_rule: PersonRule,
    mask_map: MaskMap,
    stats: MaskingStats,
) -> str:
    """
    Заменяет найденные ФИО на плейсхолдеры ``__MASK_PERSON_NN__``.

    Источники:
    - значения полей с говорящими ключами (``"surname": "Морозова"``) —
      ``person_fields``; при пересечении они важнее;
    - ФИО в свободном тексте — ``persons``.

    Каждое точное написание (включая падеж и регистр) получает свой
    плейсхолдер, поэтому восстановление возвращает исходный текст побайтово.

    Args:
        text: текст после остальных правил.
        person_rule: настройки маскирования ФИО.
        mask_map: карта маскирования.
        stats: статистика замен.

    Returns:
        str: текст с замаскированными ФИО.
    """
    field_spans = [
        (start, end)
        for start, end in find_person_field_spans(text)
        if normalize_phrase(text[start:end]) not in person_rule.ignore
    ]
    spans = list(field_spans)
    for start, end in find_person_spans(text, person_rule.ignore):
        if all(end <= f_start or start >= f_end for f_start, f_end in field_spans):
            spans.append((start, end))
    if not spans:
        return text
    spans.sort()

    parts: list[str] = []
    position = 0
    for start, end in spans:
        found = text[start:end]
        if PLACEHOLDER_RE.search(found):  # pragma: no cover - защита от двойной замены
            continue
        parts.append(text[position:start])
        parts.append(mask_map.placeholder_for(KIND_PERSON, found))
        stats.replacements[KIND_PERSON] += 1
        position = end
    parts.append(text[position:])
    return "".join(parts)


def escape_literal_placeholders(
    text: str,
    mask_map: MaskMap,
    pending: set[str],
    stats: MaskingStats | None = None,
) -> str:
    """
    Экранирует плейсхолдеры, буквально написанные в исходниках.

    Плейсхолдер в исходном файле бывает двух видов:
    - ожидающий заполнения (есть в ``pending``) — проект восстановлен из
      контекста, значение ещё не подставлено. Он остаётся как есть;
    - буквальный текст — например, пример в документации. Он заменяется на
      ``__MASK_LITERAL_NN__`` со значением, равным исходному тексту. Иначе
      пример совпал бы с настоящим плейсхолдером той же карты и при
      подстановке превратился бы в настоящее значение.

    Args:
        text: исходный текст файла.
        mask_map: карта маскирования.
        pending: плейсхолдеры, ожидающие заполнения.
        stats: накопитель статистики.

    Returns:
        str: текст с экранированными буквальными плейсхолдерами.
    """

    def replace(match: re.Match[str]) -> str:
        """Заменяет буквальный плейсхолдер на плейсхолдер типа LITERAL."""
        found = match.group(0)
        if found in pending:
            return found
        if stats is not None:
            stats.replacements[KIND_LITERAL] += 1
        return mask_map.placeholder_for(KIND_LITERAL, found)

    return PLACEHOLDER_RE.sub(replace, text)


def mask_text(
    text: str,
    mask_map: MaskMap,
    term_rules: list[TermRule] | None = None,
    stats: MaskingStats | None = None,
    person_rule: PersonRule | None = DEFAULT_PERSON_RULE,
    url_ignore: UrlIgnoreRule | None = None,
    secret_ignore: frozenset[str] | None = None,
    host_rule: HostRule | None = None,
) -> tuple[str, MaskingStats]:
    """
    Маскирует текст.

    Порядок применения:
    1. автоматические правила из ``patterns.RULES`` (секреты, URL, e-mail);
    2. hostname из ``[mask].hosts``;
    3. пользовательские термины — раньше ФИО, чтобы явно заданные термины
       сохраняли свои плейсхолдеры ``TERM``;
    4. ФИО на кириллице (``persons``).

    Args:
        text: исходный текст.
        mask_map: карта маскирования, пополняется новыми значениями.
        term_rules: скомпилированные правила пользовательских терминов.
        stats: накопитель статистики; создаётся новый, если не передан.
        person_rule: настройки маскирования ФИО; None — ФИО не маскируются.
        url_ignore: белый список URL, которые не маскируются.
        secret_ignore: значения, которые не считаются секретами.
        host_rule: скомпилированные шаблоны hostname; None — правило выключено.

    Returns:
        tuple[str, MaskingStats]: замаскированный текст и статистика замен.
    """
    result_stats = stats if stats is not None else MaskingStats()

    for rule in RULES:
        text = _apply_rule(
            text, rule, mask_map, result_stats, url_ignore, secret_ignore
        )

    if host_rule is not None:
        text = _apply_host_rule(text, host_rule, mask_map, result_stats)

    for term_rule in term_rules or []:
        text = _apply_term_rule(text, term_rule, mask_map, result_stats)

    if person_rule is not None:
        text = _apply_person_rule(text, person_rule, mask_map, result_stats)

    return text, result_stats


def unmask_text(text: str, mask_map: MaskMap) -> str:
    """
    Восстанавливает исходные значения вместо плейсхолдеров.

    Неизвестные плейсхолдеры и плейсхолдеры с незаполненным (пустым)
    значением остаются в тексте без изменений — их наличие следует проверять
    через ``find_unknown_placeholders``.

    Args:
        text: замаскированный текст.
        mask_map: карта маскирования.

    Returns:
        str: текст с восстановленными значениями.
    """

    def replace(match: re.Match[str]) -> str:
        """Подставляет исходное значение, если плейсхолдер известен."""
        placeholder = match.group(0)
        original = mask_map.original_for(placeholder)
        return placeholder if original is None else original

    return PLACEHOLDER_RE.sub(replace, text)


def find_unknown_placeholders(text: str, mask_map: MaskMap) -> list[str]:
    """
    Находит плейсхолдеры, которых нет в карте маскирования.

    Такие плейсхолдеры означают, что текст пришёл из другой карты, был
    искажён либо значение ещё не заполнено.

    Args:
        text: проверяемый текст.
        mask_map: карта маскирования.

    Returns:
        list[str]: отсортированный список неизвестных плейсхолдеров без повторов.
    """
    unknown = {
        placeholder
        for placeholder in PLACEHOLDER_RE.findall(text)
        if mask_map.original_for(placeholder) is None
    }
    return sorted(unknown)
