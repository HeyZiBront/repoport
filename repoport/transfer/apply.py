"""
Подстановка значений плейсхолдеров в файлы проекта (``repoport -a``).

Сценарий: проект восстановлен из контекста (``-r``) или в него применены
изменения с другой машины (``-s``). Плейсхолдеры, значения которых здесь
неизвестны, записаны в ``.repoport/mask_map.json`` с пустыми значениями и
отмечены как ожидающие (``.repoport/pending.json``). Пользователь вписывает
значения, а эта команда заменяет плейсхолдеры в файлах.

Свойства:

- подставляются только ожидающие плейсхолдеры. Плейсхолдер, буквально
  написанный в исходниках (пример в документации), не трогается, даже если
  в карте есть значение с тем же именем;
- обрабатываются те же файлы, что попадают в контекст;
- незаполненные и неизвестные плейсхолдеры остаются в файлах и попадают
  в отчёт;
- файлы перезаписываются побайтово, только если в них что-то изменилось;
- после подстановки обновляются хеши базового снимка последнего ``-s`` для
  файлов, которые не менялись с момента синхронизации;
- повторный запуск безопасен.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from repoport.project.collector import collect_project
from repoport.project.ignores import FileFilter
from repoport.masking import MaskMap
from repoport.masking.mask_map import PLACEHOLDER_RE


@dataclass
class ApplyReport:
    """
    Итог подстановки.

    Attributes:
        files_changed: количество изменённых файлов.
        replacements: количество подставленных значений.
        applied: плейсхолдеры, значения которых подставлены.
        filled: заполненные плейсхолдеры и файлы, в которых выполнена подстановка.
        unfilled: незаполненные ожидающие плейсхолдеры → первый файл.
        unknown: плейсхолдеры, которых нет в карте → первый файл.
    """

    files_changed: int = 0
    replacements: int = 0
    applied: set[str] = field(default_factory=set)
    filled: set[tuple[str, str]] = field(default_factory=set)
    unfilled: dict[str, str] = field(default_factory=dict)
    unknown: dict[str, str] = field(default_factory=dict)


def apply_mask_map(
    base_dir: Path,
    file_filter: FileFilter,
    mask_map: MaskMap,
    pending: set[str],
) -> ApplyReport:
    """
    Подставляет заполненные значения ожидающих плейсхолдеров в файлы.

    Args:
        base_dir: корень проекта.
        file_filter: фильтр файлов проекта.
        mask_map: карта маскирования проекта.
        pending: плейсхолдеры, ожидающие заполнения.

    Returns:
        ApplyReport: итог подстановки.

    Raises:
        UndecodableFileError: если какой-либо файл не читается как utf-8.
    """
    report = ApplyReport()
    snapshot = collect_project(base_dir, file_filter)

    def replace(match: re.Match[str]) -> str:
        """Подставляет значение ожидающего плейсхолдера, если оно заполнено."""
        placeholder = match.group(0)
        if placeholder not in pending:
            return placeholder
        original = mask_map.original_for(placeholder)
        if original is None:
            return placeholder
        report.replacements += 1
        report.applied.add(placeholder)
        return original

    for file in snapshot.files:
        found = PLACEHOLDER_RE.findall(file.text)
        if not found:
            continue

        for placeholder in found:
            if placeholder not in pending:
                continue
            if placeholder not in mask_map.entries:
                report.unknown.setdefault(placeholder, file.rel_path)
            elif mask_map.original_for(placeholder) is None:
                report.unfilled.setdefault(placeholder, file.rel_path)
            else:
                report.filled.add((placeholder, file.rel_path))

        new_text = PLACEHOLDER_RE.sub(replace, file.text)
        if new_text != file.text:
            (base_dir / file.rel_path).write_bytes(new_text.encode("utf-8"))
            report.files_changed += 1

    return report
