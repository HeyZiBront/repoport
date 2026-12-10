"""
Восстановление проекта из разобранного Markdown-контекста.

Записывает файлы на диск, сохраняет сведения о выгрузке-основе и создаёт шаблон
карты маскирования. Разбор текста выполняется в ``context.parser``, а проверка
путей — в ``transfer.paths``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from repoport.context.parser import ParsedContext
from repoport.masking.mask_map import PLACEHOLDER_RE, MaskMap
from repoport.project.config import get_mask_map_path
from repoport.transfer.paths import UnsafePathError, safe_target
from repoport.transfer.state import (
    RestoreInfo,
    load_pending,
    save_pending,
    save_restore_info,
    sha256_text,
)

__all__ = [
    "DestinationNotEmptyError",
    "RestoreReport",
    "UnsafePathError",
    "restore_project",
    "safe_target",
    "write_placeholder_template",
]


class DestinationNotEmptyError(Exception):
    """Папка назначения не пуста, а перезапись не разрешена."""


@dataclass
class RestoreReport:
    """
    Итог восстановления.

    Attributes:
        destination: папка, в которую восстановлен проект.
        written: количество записанных файлов.
        placeholders: количество плейсхолдеров маскирования в файлах.
        warnings: расхождения между деревом и секциями.
    """

    destination: Path
    written: int = 0
    placeholders: int = 0
    warnings: list[str] = field(default_factory=list)


def restore_project(parsed: ParsedContext, destination: Path, force: bool = False) -> RestoreReport:
    """
    Записывает файлы из разобранного контекста в папку назначения.

    Поведение:
    - все пути проверяются до записи первого файла;
    - непустая папка назначения допускается только с ``force=True``;
      в этом случае файлы из контекста перезаписываются, остальные файлы
      в папке не трогаются;
    - содержимое записывается побайтово, без преобразования переводов строк.

    Args:
        parsed: разобранный контекст.
        destination: папка назначения.
        force: разрешить запись в непустую папку.

    Returns:
        RestoreReport: итог восстановления.

    Raises:
        UnsafePathError: если какой-либо путь небезопасен.
        DestinationNotEmptyError: если папка не пуста, а force не задан.
    """
    destination = destination.expanduser().resolve()
    targets = [(safe_target(destination, file.rel_path), file) for file in parsed.files]

    if destination.exists() and any(destination.iterdir()) and not force:
        raise DestinationNotEmptyError(
            f"папка {destination} не пуста. Укажите другую через --dest "
            "или разрешите перезапись через --force."
        )

    report = RestoreReport(destination=destination)

    section_paths = {file.rel_path for file in parsed.files}
    for missing in sorted(parsed.tree_files - section_paths):
        report.warnings.append(f"файл есть в дереве, но нет его содержимого: {missing}")
    for extra in sorted(section_paths - parsed.tree_files):
        report.warnings.append(f"содержимое есть, но файла нет в дереве: {extra}")

    for target, file in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file.text.encode("utf-8"))
        report.written += 1
        report.placeholders += len(PLACEHOLDER_RE.findall(file.text))

    return report


def write_placeholder_template(destination: Path, parsed: ParsedContext) -> tuple[int, int]:
    """
    Создаёт или дополняет ``.repoport/mask_map.json`` пустыми значениями.

    Поведение:
    - в карту попадает каждый плейсхолдер, найденный в восстановленных файлах;
    - уже заполненные значения существующей карты не меняются;
    - счётчики поднимаются до максимальных номеров, чтобы новые значения на
      этой машине не получили занятые номера;
    - все найденные плейсхолдеры отмечаются как ожидающие заполнения
      (``pending.json``) — только их подставляет ``repoport -a``;
    - в ``restore.json`` записываются выгрузка-основа, список
      восстановленных файлов и хеши их содержимого.

    Args:
        destination: папка восстановленного проекта.
        parsed: разобранный контекст.

    Returns:
        tuple[int, int]: (всего плейсхолдеров в файлах, добавлено новых записей).

    Raises:
        MaskMapFormatError: если существующая карта повреждена.
    """
    destination = destination.expanduser().resolve()
    save_restore_info(
        destination,
        RestoreInfo(
            base=parsed.context_id,
            files=frozenset(file.rel_path for file in parsed.files),
            hashes={file.rel_path: sha256_text(file.text) for file in parsed.files},
        ),
    )

    found = sorted({p for file in parsed.files for p in PLACEHOLDER_RE.findall(file.text)})
    if not found:
        return 0, 0

    mask_map = MaskMap.load(get_mask_map_path(destination))
    added = sum(mask_map.ensure_placeholder(placeholder) for placeholder in found)
    mask_map.save()
    save_pending(destination, load_pending(destination) | set(found))
    return len(found), added
