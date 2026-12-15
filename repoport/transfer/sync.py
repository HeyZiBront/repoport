"""
Применение изменений с другой машины (``repoport -s``).

Сценарий: машина А выгрузила контекст (идентификатор ``id``, снимок
``.repoport/snapshots/<id>.json``). Машина Б восстановила из него проект,
изменила его и выгрузила новый контекст со строкой ``base=<id>``. Машина А
применяет этот контекст к своему проекту.

Решение по каждому файлу принимается по трём состояниям: снимок выгрузки А,
новый контекст с Б и текущий файл на А.

| Снимок А | Контекст Б        | Сейчас на А        | Действие            |
|----------|-------------------|--------------------|---------------------|
| нет      | есть              | нет                | создать             |
| нет      | есть              | есть (другой)      | конфликт            |
| есть     | как в снимке      | любой              | не трогать          |
| есть     | изменён           | как в снимке       | перезаписать        |
| есть     | изменён           | изменён / удалён   | конфликт            |
| есть     | нет               | как в снимке       | удалить             |
| есть     | нет               | изменён            | конфликт            |

Файлы с конфликтом не трогаются; версия с Б (с подставленными значениями)
сохраняется в ``.repoport/conflicts/<id>/`` для ручного сравнения.

Плейсхолдеры в контексте с Б:
- номер не больше счётчика снимка — плейсхолдер выдан на А, значение
  подставляется из карты А;
- номер больше счётчика снимка — значение появилось на Б и на А неизвестно.
  Ему выдаётся новый плейсхолдер карты А с пустым значением (номер на Б мог
  совпасть с номером, выданным на А уже после выгрузки), он отмечается как
  ожидающий, и после заполнения его подставляет ``repoport -a``.

После применения полного контекста снимок ``base`` обновляется до его файлов.
Для diff файловые операции и явные удаления сливаются с базовым снимком, а
неупомянутые записи сохраняются. Результат сохраняется под идентификатором
применённого diff и становится основой следующего diff из той же рабочей копии Б.
Счётчики исходной выгрузки при этом сохраняются, а сопоставление новых
плейсхолдеров Б и А накапливается в ``synced.json``: совпадение номеров у разных
значений не приводит к подстановке чужого значения.

Без снимка (контекст без ``base`` или снимок удалён) удалять и проверять
конфликты нельзя: применение возможно только с ``force`` и сводится к
записи файлов из контекста.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from repoport.context.parser import ParsedContext
from repoport.masking.mask_map import PLACEHOLDER_RE, MaskMap
from repoport.transfer.paths import safe_target
from repoport.transfer.state import Snapshot, get_conflicts_dir, sha256_bytes, sha256_text


@dataclass
class SyncReport:
    """
    Итог применения изменений.

    Attributes:
        created: созданные файлы.
        updated: перезаписанные файлы.
        deleted: удалённые файлы.
        unchanged: количество файлов без изменений.
        conflicts: (путь, причина) — файлы, которые не тронуты.
        conflicts_dir: папка с версиями файлов с Б для конфликтов.
        new_placeholders: плейсхолдер → (файл, строка) для значений,
            которые нужно вписать в карту.
        snapshot_used: применялся ли снимок выгрузки.
        snapshot_files: хеши после применения контекста и подстановки
            значений карты А; основа следующего сравнения.
    """

    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unchanged: int = 0
    conflicts: list[tuple[str, str]] = field(default_factory=list)
    conflicts_dir: Path | None = None
    new_placeholders: dict[str, tuple[str, int]] = field(default_factory=dict)
    snapshot_used: bool = False
    snapshot_files: dict[str, str] = field(default_factory=dict)


def _remap_and_unmask(
    text: str,
    mask_map: MaskMap,
    snapshot: Snapshot | None,
    remap: dict[str, str],
) -> str:
    """
    Подставляет значения карты А и переименовывает плейсхолдеры, выданные на Б.

    Args:
        text: замаскированный текст файла из контекста.
        mask_map: карта маскирования А (пополняется плейсхолдерами с Б).
        snapshot: снимок выгрузки либо None.
        remap: общий для всех файлов словарь «плейсхолдер Б → плейсхолдер А».

    Returns:
        str: текст с настоящими значениями; неизвестные значения остаются
            плейсхолдерами карты А.
    """

    def replace(match: re.Match[str]) -> str:
        """Подставляет значение или плейсхолдер карты А."""
        placeholder = match.group(0)
        mapped = remap.get(placeholder)

        if mapped is None:
            parsed = MaskMap.parse_placeholder(placeholder)
            if snapshot is not None and parsed is not None:
                kind, number = parsed
                if number > snapshot.counters.get(kind, 0):
                    mapped = mask_map.new_placeholder(kind)
                    remap[placeholder] = mapped
            if mapped is None:
                mapped = placeholder

        original = mask_map.original_for(mapped)
        if original is not None:
            return original

        mask_map.ensure_placeholder(mapped)
        return mapped

    return PLACEHOLDER_RE.sub(replace, text)


def _read_bytes(path: Path) -> bytes | None:
    """
    Читает файл, если он существует.

    Args:
        path: путь к файлу.

    Returns:
        bytes | None: содержимое либо None.
    """
    return path.read_bytes() if path.is_file() else None


def _remove_empty_parents(path: Path, stop: Path) -> None:
    """
    Удаляет опустевшие каталоги от файла вверх до корня проекта.

    Args:
        path: путь удалённого файла.
        stop: корень проекта (не удаляется).
    """
    parent = path.parent
    while parent != stop and stop in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def _collect_pending(text: str, rel_path: str, mask_map: MaskMap, report: SyncReport) -> set[str]:
    """
    Находит в итоговом тексте плейсхолдеры без значения.

    Args:
        text: текст файла после подстановки.
        rel_path: относительный путь файла.
        mask_map: карта маскирования А.
        report: отчёт, куда записывается первое место каждого плейсхолдера.

    Returns:
        set[str]: плейсхолдеры без значения.
    """
    found: set[str] = set()
    for line_number, line in enumerate(text.split("\n"), start=1):
        for placeholder in PLACEHOLDER_RE.findall(line):
            if mask_map.original_for(placeholder) is None:
                found.add(placeholder)
                report.new_placeholders.setdefault(placeholder, (rel_path, line_number))
    return found


def sync_project(
    parsed: ParsedContext,
    base_dir: Path,
    mask_map: MaskMap,
    snapshot: Snapshot | None,
    remap: dict[str, str] | None = None,
) -> tuple[SyncReport, set[str]]:
    """
    Применяет контекст с другой машины к проекту.

    Args:
        parsed: разобранный контекст с машины Б.
        base_dir: корень проекта на машине А.
        mask_map: карта маскирования проекта А.
        snapshot: снимок выгрузки-основы либо None (тогда только запись файлов).
        remap: сохранённое сопоставление плейсхолдеров Б и А; пополняется
            при обнаружении новых значений.

    Returns:
        tuple[SyncReport, set[str]]: отчёт и плейсхолдеры, ожидающие заполнения.

    Raises:
        UnsafePathError: если путь файла в контексте небезопасен.
    """
    base_dir = base_dir.resolve()
    report = SyncReport(snapshot_used=snapshot is not None)
    if parsed.is_diff and snapshot is not None:
        report.snapshot_files = dict(snapshot.files)
    remap = remap if remap is not None else {}
    pending: set[str] = set()
    conflict_versions: list[tuple[str, bytes]] = []

    writes: list[tuple[Path, str, bytes, bool]] = []
    for file in parsed.files:
        target = safe_target(base_dir, file.rel_path)
        text = _remap_and_unmask(file.text, mask_map, snapshot, remap)
        report.snapshot_files[file.rel_path] = sha256_text(text)
        new_bytes = text.encode("utf-8")
        current = _read_bytes(target)

        if current == new_bytes:
            report.unchanged += 1
            continue

        if snapshot is None:
            writes.append((target, file.rel_path, new_bytes, current is None))
            pending |= _collect_pending(text, file.rel_path, mask_map, report)
            continue

        exported = snapshot.files.get(file.rel_path)
        if exported is None:
            if current is None:
                writes.append((target, file.rel_path, new_bytes, True))
                pending |= _collect_pending(text, file.rel_path, mask_map, report)
            else:
                report.conflicts.append((file.rel_path, "создан и на А, и на Б"))
                conflict_versions.append((file.rel_path, new_bytes))
            continue

        if sha256_text(text) == exported:
            report.unchanged += 1
            continue

        if current is not None and sha256_bytes(current) == exported:
            writes.append((target, file.rel_path, new_bytes, False))
            pending |= _collect_pending(text, file.rel_path, mask_map, report)
        elif current is None:
            report.conflicts.append((file.rel_path, "изменён на Б, удалён на А"))
            conflict_versions.append((file.rel_path, new_bytes))
        else:
            report.conflicts.append((file.rel_path, "изменён и на А, и на Б"))
            conflict_versions.append((file.rel_path, new_bytes))

    deletions: list[tuple[Path, str]] = []
    if snapshot is not None and parsed.is_diff:
        for rel_path in sorted(parsed.deleted_files):
            target = safe_target(base_dir, rel_path)
            exported = snapshot.files.get(rel_path)
            report.snapshot_files.pop(rel_path, None)
            if exported is None:
                continue
            current = _read_bytes(target)
            if current is None:
                continue
            if sha256_bytes(current) == exported:
                deletions.append((target, rel_path))
            else:
                report.conflicts.append((rel_path, "удалён на Б, изменён на А"))
    elif snapshot is not None:
        in_context = {file.rel_path for file in parsed.files}
        for rel_path, exported in sorted(snapshot.files.items()):
            if rel_path in in_context:
                continue
            target = safe_target(base_dir, rel_path)
            current = _read_bytes(target)
            if current is None:
                continue
            if sha256_bytes(current) == exported:
                deletions.append((target, rel_path))
            else:
                report.conflicts.append((rel_path, "удалён на Б, изменён на А"))

    for target, rel_path, data, is_new in writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        (report.created if is_new else report.updated).append(rel_path)

    for target, rel_path in deletions:
        target.unlink()
        _remove_empty_parents(target, base_dir)
        report.deleted.append(rel_path)

    if conflict_versions:
        conflicts_dir = get_conflicts_dir(base_dir, parsed.context_id or "unknown")
        for rel_path, data in conflict_versions:
            version_path = safe_target(conflicts_dir, rel_path)
            version_path.parent.mkdir(parents=True, exist_ok=True)
            version_path.write_bytes(data)
        report.conflicts_dir = conflicts_dir

    return report, pending
