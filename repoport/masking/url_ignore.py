"""Белый список точных URL и шаблонов хостов для маскирования."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass


@dataclass(frozen=True)
class UrlIgnoreRule:
    """Скомпилированный белый список URL из ``[mask].urls_ignore``."""

    exact_urls: frozenset[str]
    host_patterns: tuple[str, ...]


def compile_url_ignore(entries: list[str] | tuple[str, ...]) -> UrlIgnoreRule:
    """
    Компилирует записи ``[mask].urls_ignore`` в правило.

    Args:
        entries: точные URL и шаблоны хостов.

    Returns:
        UrlIgnoreRule: неизменяемое правило без пустых записей и дубликатов хостов.
    """
    exact_urls: set[str] = set()
    host_patterns: list[str] = []
    seen_hosts: set[str] = set()

    for entry in entries:
        if not entry.strip():
            continue
        if "://" in entry:
            exact_urls.add(entry)
            continue
        pattern = entry.lower()
        if pattern not in seen_hosts:
            seen_hosts.add(pattern)
            host_patterns.append(pattern)

    return UrlIgnoreRule(
        exact_urls=frozenset(exact_urls),
        host_patterns=tuple(host_patterns),
    )


def is_url_ignored(url: str, rule: UrlIgnoreRule) -> bool:
    """
    Проверяет, входит ли URL в белый список.

    Args:
        url: найденный URL.
        rule: скомпилированный белый список.

    Returns:
        bool: True, если URL совпал с точной записью или шаблоном хоста.
    """
    if url in rule.exact_urls:
        return True

    scheme_separator = "://"
    if scheme_separator not in url:
        return False
    rest = url.split(scheme_separator, 1)[1]
    authority_end = len(rest)
    for delimiter in "/?#":
        position = rest.find(delimiter)
        if position != -1:
            authority_end = min(authority_end, position)
    authority = rest[:authority_end]

    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    if authority.startswith("["):
        closing_bracket = authority.find("]")
        host = authority if closing_bracket == -1 else authority[:closing_bracket + 1]
    else:
        host = authority.split(":", 1)[0]

    if not host:
        return False
    host = host.lower()
    return any(
        fnmatch.fnmatchcase(host, pattern)
        for pattern in rule.host_patterns
    )
