"""
Подсистема маскирования.

Публичный интерфейс:

- ``MaskMap`` — карта соответствий «плейсхолдер → исходное значение»
- ``mask_text`` / ``unmask_text`` — прямое и обратное преобразование
- ``compile_term_rules`` — пользовательские термины из ``[mask].terms``
- ``compile_host_rules`` — hostname из ``[mask].hosts``
- ``compile_person_rule`` — маскирование ФИО (``[mask].persons``)
- ``compile_url_ignore`` — белый список URL (``[mask].urls_ignore``)
- ``find_unknown_placeholders`` — проверка целостности перед применением
"""

from repoport.masking.engine import (
    DEFAULT_PERSON_RULE,
    MaskingStats,
    PersonRule,
    TermRule,
    compile_person_rule,
    compile_term_rules,
    find_unknown_placeholders,
    mask_text,
    unmask_text,
)
from repoport.masking.hosts import HostRule, compile_host_rules
from repoport.masking.mask_map import MaskMap, MaskMapFormatError
from repoport.masking.url_ignore import UrlIgnoreRule, compile_url_ignore

__all__ = [
    "DEFAULT_PERSON_RULE",
    "HostRule",
    "MaskMap",
    "MaskMapFormatError",
    "MaskingStats",
    "PersonRule",
    "TermRule",
    "UrlIgnoreRule",
    "compile_host_rules",
    "compile_person_rule",
    "compile_term_rules",
    "compile_url_ignore",
    "find_unknown_placeholders",
    "mask_text",
    "unmask_text",
]
