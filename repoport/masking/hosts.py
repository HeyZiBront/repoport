"""Компиляция и поиск hostname, заданных в ``[mask].hosts``."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

from repoport.masking.mask_map import PLACEHOLDER_RE
from repoport.masking.patterns import URL_RE

_HOST_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*(?![A-Za-z0-9_.-])"
)


@dataclass(frozen=True)
class HostRule:
    """Скомпилированные шаблоны hostname из ``[mask].hosts``."""

    patterns: tuple[str, ...]


def compile_host_rules(entries: list[str] | tuple[str, ...]) -> HostRule:
    """Компилирует записи настройки без пустых значений и дубликатов.

    Args:
        entries: точные hostname и wildcard-шаблоны из настройки.

    Returns:
        HostRule: неизменяемое правило с шаблонами в нижнем регистре.
    """
    patterns: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        pattern = entry.strip().lower()
        if not pattern or pattern in seen:
            continue
        seen.add(pattern)
        patterns.append(pattern)
    return HostRule(patterns=tuple(patterns))


def find_host_spans(text: str, rule: HostRule) -> list[tuple[int, int]]:
    """Возвращает непересекающиеся spans подходящих hostname без URL и плейсхолдеров.

    Args:
        text: текст после применения автоматических правил маскирования.
        rule: скомпилированные шаблоны hostname.

    Returns:
        list[tuple[int, int]]: отсортированные spans подходящих кандидатов.
    """
    if not rule.patterns:
        return []

    protected_spans = [
        match.span()
        for pattern in (URL_RE, PLACEHOLDER_RE)
        for match in pattern.finditer(text)
    ]
    spans: list[tuple[int, int]] = []
    for match in _HOST_CANDIDATE_RE.finditer(text):
        start, end = match.span()
        if any(
            start < protected_end and end > protected_start
            for protected_start, protected_end in protected_spans
        ):
            continue
        candidate = match.group(0)
        if any(
            fnmatch.fnmatchcase(candidate.casefold(), pattern)
            for pattern in rule.patterns
        ):
            spans.append((start, end))
    return spans
