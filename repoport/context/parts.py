"""Генерация, проверка и объединение частей переносимого контекста."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from repoport.context.parser import (
    ContextFormatError,
    ParsedContext,
    RestoredFile,
    load_context,
    parse_context,
    parse_tree_text,
)
from repoport.context.render import (
    META_PREFIX,
    TREE_FENCE_CLOSE,
    TREE_FENCE_OPEN,
    TREE_HEADER_PREFIX,
    render_diff_markdown,
    render_file_section,
    render_markdown,
    render_tree,
)
from repoport.project.collector import CollectedFile, ProjectSnapshot, select_snapshot_files

MANIFEST_FILE_NAME = "manifest.json"
TREE_FILE_NAME = "tree.txt"
_MANIFEST_KEYS_V1 = frozenset(
    {"format_version", "id", "root_name", "base", "mode", "max_chars", "deleted", "parts"}
)
_MANIFEST_KEYS_V2 = _MANIFEST_KEYS_V1 | {"tree"}
_PART_KEYS = frozenset({"name", "files"})


@dataclass(frozen=True)
class ContextPart:
    """Одна отрендеренная часть и ожидаемые пути её секций."""

    number: int
    filename: str
    text: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class ContextBundle:
    """Полный логический комплект и данные manifest."""

    root_name: str
    context_id: str
    base_id: str
    mode: str
    max_chars: int
    deleted_files: frozenset[str]
    tree_text: str
    parts: tuple[ContextPart, ...]


@dataclass(frozen=True)
class _ManifestPart:
    """Запись manifest о части после проверки схемы."""

    name: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class _Manifest:
    """Проверенные данные manifest без содержимого частей."""

    format_version: int
    root_name: str
    context_id: str
    base_id: str
    mode: str
    max_chars: int
    deleted: tuple[str, ...]
    tree_file: str
    parts: tuple[_ManifestPart, ...]


def _part_meta(meta: dict[str, str], mode: str, number: int) -> dict[str, str]:
    """Добавляет служебные поля части, сохраняя порядок общих meta."""
    result = {
        key: value
        for key, value in meta.items()
        if key not in {"mode", "split", "part", "parts"}
    }
    if mode == "diff":
        result["mode"] = "diff"
    result["split"] = "true"
    result["part"] = str(number)
    return result


def _render_part(
    snapshot: ProjectSnapshot,
    files: tuple[CollectedFile, ...],
    sections: dict[str, str],
    prompt_header: str,
    meta: dict[str, str],
    mode: str,
    deleted_files: frozenset[str],
    number: int,
) -> str:
    """Рендерит обвязку через одиночные renderer и добавляет целые секции."""
    current_meta = _part_meta(meta, mode, number)
    current_prompt = prompt_header if number == 1 else ""
    selected_paths = frozenset(file.rel_path for file in files)
    if mode == "diff":
        selected = select_snapshot_files(snapshot, selected_paths)
        empty_snapshot = ProjectSnapshot(
            root_name=snapshot.root_name,
            tree=selected.tree,
            files=(),
        )
        base = render_diff_markdown(
            empty_snapshot,
            deleted_files if number == 1 else frozenset(),
            prompt_header=current_prompt,
            meta=current_meta,
            include_tree=False,
            include_deleted=number == 1,
        )
    else:
        empty_snapshot = ProjectSnapshot(
            root_name=snapshot.root_name,
            tree=snapshot.tree,
            files=(),
        )
        base = render_markdown(
            empty_snapshot,
            prompt_header=current_prompt,
            meta=current_meta,
            include_tree=False,
        )
    return base + "\n".join(sections[file.rel_path] for file in files)


def render_context_parts(
    snapshot: ProjectSnapshot,
    prompt_header: str,
    meta: dict[str, str],
    max_chars: int,
    deleted_files: frozenset[str] = frozenset(),
) -> ContextBundle:
    """Распределяет целые секции full/diff за один проход.

    Args:
        snapshot: полный снимок либо уже выбранный снимок операций diff.
        prompt_header: prompt, который помещается только в первую часть.
        meta: общие служебные данные логического контекста.
        max_chars: ориентировочный лимит символов rendered части.
        deleted_files: полный набор удалений diff.

    Returns:
        ContextBundle: части в порядке записи и данные для manifest.

    Raises:
        ValueError: если лимит неположительный, full пуст или имеет удаления.
    """
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise ValueError("max_chars должен быть положительным целым.")
    mode = "diff" if meta.get("mode") == "diff" else "full"
    if mode == "full" and deleted_files:
        raise ValueError("полный контекст не может содержать удаления diff.")
    if mode == "full" and not snapshot.files:
        raise ValueError("нельзя разбить пустой полный snapshot на части.")

    sections = {
        file.rel_path: render_file_section(snapshot.root_name, file)
        for file in snapshot.files
    }
    groups: list[tuple[CollectedFile, ...]] = []
    current: list[CollectedFile] = []
    for file in snapshot.files:
        candidate = tuple([*current, file])
        candidate_text = _render_part(
            snapshot,
            candidate,
            sections,
            prompt_header,
            meta,
            mode,
            deleted_files,
            len(groups) + 1,
        )
        if current and len(candidate_text) > max_chars:
            groups.append(tuple(current))
            current = [file]
        else:
            current = list(candidate)

    if current or mode == "diff":
        groups.append(tuple(current))

    parts = tuple(
        ContextPart(
            number=number,
            filename=f"part-{number:03d}.md",
            text=_render_part(
                snapshot,
                files,
                sections,
                prompt_header,
                meta,
                mode,
                deleted_files,
                number,
            ),
            files=tuple(file.rel_path for file in files),
        )
        for number, files in enumerate(groups, start=1)
    )
    tree_lines = render_tree(snapshot.tree)
    tree_text = "\n".join(tree_lines) + "\n" if tree_lines else ""
    return ContextBundle(
        root_name=snapshot.root_name,
        context_id=meta.get("id", ""),
        base_id=meta.get("base", ""),
        mode=mode,
        max_chars=max_chars,
        deleted_files=deleted_files,
        tree_text=tree_text,
        parts=parts,
    )


def manifest_payload(bundle: ContextBundle) -> dict[str, object]:
    """Возвращает JSON-совместимый manifest версии 2."""
    return {
        "format_version": 2,
        "id": bundle.context_id,
        "root_name": bundle.root_name,
        "base": bundle.base_id,
        "mode": bundle.mode,
        "max_chars": bundle.max_chars,
        "deleted": sorted(bundle.deleted_files),
        "tree": TREE_FILE_NAME,
        "parts": [
            {"name": part.filename, "files": list(part.files)}
            for part in bundle.parts
        ],
    }


def _error(path: Path, message: str) -> ContextFormatError:
    """Создаёт ошибку формата с путём проблемного файла."""
    return ContextFormatError(f"{path}: {message}")


def _valid_relative_path(rel_path: str) -> bool:
    """Проверяет относительный POSIX-путь без небезопасных сегментов."""
    posix = PurePosixPath(rel_path)
    return bool(
        rel_path
        and "\\" not in rel_path
        and not posix.is_absolute()
        and all(part not in ("", ".", "..") for part in rel_path.split("/"))
        and ":" not in posix.parts[0]
    )


def _path_list(value: object, field: str, path: Path) -> tuple[str, ...]:
    """Проверяет список уникальных относительных путей."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _error(path, f"{field} должен быть списком строк.")
    paths = tuple(value)
    if len(set(paths)) != len(paths):
        raise _error(path, f"{field} содержит дубликаты.")
    for rel_path in paths:
        if not _valid_relative_path(rel_path):
            raise _error(path, f"{field} содержит небезопасный путь: {rel_path!r}.")
    return paths


def _validate_manifest(raw: object, path: Path) -> _Manifest:
    """Проверяет закрытую схему manifest и межзаписные инварианты."""
    if not isinstance(raw, dict):
        raise _error(path, "manifest должен содержать JSON-объект.")
    version = raw.get("format_version")
    if isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2):
        raise _error(path, "format_version должен быть числом 1 или 2.")
    expected_keys = _MANIFEST_KEYS_V1 if version == 1 else _MANIFEST_KEYS_V2
    if set(raw) != expected_keys:
        missing = sorted(expected_keys - set(raw))
        unknown = sorted(set(raw) - expected_keys)
        raise _error(path, f"неверный состав ключей; отсутствуют: {missing}, лишние: {unknown}.")

    tree_file = ""
    if version == 2:
        tree_file = raw["tree"]
        if tree_file != TREE_FILE_NAME:
            raise _error(path, f"tree должен быть равен {TREE_FILE_NAME}.")
    context_id = raw["id"]
    root_name = raw["root_name"]
    if not isinstance(context_id, str) or not context_id:
        raise _error(path, "id должен быть непустой строкой.")
    if not isinstance(root_name, str) or not root_name:
        raise _error(path, "root_name должен быть непустой строкой.")
    base_id = raw["base"]
    if not isinstance(base_id, str):
        raise _error(path, "base должен быть строкой.")
    mode = raw["mode"]
    if mode not in ("full", "diff"):
        raise _error(path, "mode должен быть full или diff.")
    if mode == "diff" and not base_id:
        raise _error(path, "diff требует непустой base.")
    max_chars = raw["max_chars"]
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise _error(path, "max_chars должен быть положительным целым.")

    deleted = _path_list(raw["deleted"], "deleted", path)
    if tuple(sorted(deleted)) != deleted:
        raise _error(path, "deleted должен быть канонически отсортирован.")
    if mode == "full" and deleted:
        raise _error(path, "full manifest не может содержать deleted.")

    raw_parts = raw["parts"]
    if not isinstance(raw_parts, list) or not raw_parts:
        raise _error(path, "parts должен быть непустым списком.")
    parts: list[_ManifestPart] = []
    seen_files: set[str] = set()
    for number, raw_part in enumerate(raw_parts, start=1):
        if not isinstance(raw_part, dict) or set(raw_part) != _PART_KEYS:
            raise _error(path, f"parts[{number - 1}] должен содержать только name и files.")
        expected_name = f"part-{number:03d}.md"
        if raw_part["name"] != expected_name:
            raise _error(path, f"ожидалось имя части {expected_name}.")
        files = _path_list(raw_part["files"], f"parts[{number - 1}].files", path)
        if mode == "full" and not files:
            raise _error(path, f"полная часть {expected_name} не может быть пустой.")
        repeated = seen_files & set(files)
        if repeated:
            raise _error(path, f"файл повторяется в разных частях: {sorted(repeated)[0]}.")
        seen_files.update(files)
        parts.append(_ManifestPart(name=expected_name, files=files))

    if mode == "diff" and any(not part.files for part in parts):
        if len(parts) != 1 or parts[0].files:
            raise _error(path, "пустая diff-часть допустима только как единственная часть.")
    overlap = seen_files & set(deleted)
    if overlap:
        raise _error(path, f"файл одновременно изменён и удалён: {sorted(overlap)[0]}.")

    return _Manifest(
        format_version=version,
        root_name=root_name,
        context_id=context_id,
        base_id=base_id,
        mode=mode,
        max_chars=max_chars,
        deleted=deleted,
        tree_file=tree_file,
        parts=tuple(parts),
    )


def _read_manifest(path: Path) -> _Manifest:
    """Читает и схемно проверяет manifest без загрузки частей."""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _error(path, f"manifest не читается как UTF-8: {error}") from error
    try:
        raw: object = json.loads(text)
    except json.JSONDecodeError as error:
        raise _error(path, f"manifest не является корректным JSON: {error}") from error
    return _validate_manifest(raw, path)


def _read_part(
    path: Path,
    *,
    root_name: str | None = None,
    embedded_tree: bool = True,
) -> tuple[str, ParsedContext]:
    """Читает часть строго как UTF-8 и разбирает существующим parser."""
    if not path.is_file():
        raise _error(path, "перечисленная часть отсутствует или не является файлом.")
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _error(path, f"часть не читается как UTF-8: {error}") from error
    try:
        return text, parse_context(
            text,
            root_name=root_name,
            embedded_tree=embedded_tree,
        )
    except ContextFormatError as error:
        raise _error(path, str(error)) from error


def _read_tree(path: Path, manifest: _Manifest) -> tuple[str, frozenset[str]]:
    """Читает общее дерево комплекта формата 2 строго как UTF-8."""
    tree_path = path.parent / manifest.tree_file
    if not tree_path.is_file():
        raise _error(tree_path, "общее дерево отсутствует или не является файлом.")
    try:
        text = tree_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _error(tree_path, f"дерево не читается как UTF-8: {error}") from error
    return text, parse_tree_text(text)


def _ordered_deleted(text: str) -> tuple[str, ...]:
    """Возвращает удаления в исходном порядке из уже разобранной diff-части."""
    lines = text.split("\n")
    tree_header = next(
        index
        for index, line in enumerate(lines)
        if line.rstrip("\r").startswith(TREE_HEADER_PREFIX)
        and line.rstrip("\r").endswith(":")
        and index + 2 < len(lines)
        and lines[index + 2].rstrip("\r") == TREE_FENCE_OPEN
    )
    index = tree_header + 3
    while lines[index].rstrip("\r") != TREE_FENCE_CLOSE:
        index += 1
    index += 1
    while not lines[index].rstrip("\r"):
        index += 1
    index += 1
    while not lines[index].rstrip("\r"):
        index += 1
    index += 1
    deleted: list[str] = []
    while lines[index].rstrip("\r") != TREE_FENCE_CLOSE:
        deleted.append(lines[index].rstrip("\r"))
        index += 1
    return tuple(deleted)


def _merge_bundle(path: Path, manifest: _Manifest) -> ParsedContext:
    """Проверяет все части и объединяет их в единый ParsedContext."""
    is_v2 = manifest.format_version == 2
    common_tree = frozenset()
    if is_v2:
        _, common_tree = _read_tree(path, manifest)
    loaded = [
        _read_part(
            path.parent / part.name,
            root_name=manifest.root_name if is_v2 else None,
            embedded_tree=not is_v2,
        )
        for part in manifest.parts
    ]
    parsed_parts = [parsed for _, parsed in loaded]
    first = parsed_parts[0]
    if not is_v2:
        common_tree = first.tree_files
    if is_v2 and not first.meta.get("version"):
        raise _error(path.parent / manifest.parts[0].name, "в meta отсутствует version.")
    seen_files: set[str] = set()
    merged_files: list[RestoredFile] = []

    for number, ((text, parsed), entry) in enumerate(zip(loaded, manifest.parts), start=1):
        part_path = path.parent / entry.name
        common_keys = ("date", "time", "id", "base", "version") if is_v2 else (
            "date",
            "time",
            "id",
            "base",
        )
        for key in common_keys:
            if parsed.meta.get(key, "") != first.meta.get(key, ""):
                raise _error(part_path, f"поле {key} отличается от первой части.")
        if parsed.root_name != first.root_name:
            raise _error(part_path, "root_name отличается от первой части.")
        if parsed.root_name != manifest.root_name:
            raise _error(part_path, "root_name не совпадает с manifest.")
        if parsed.context_id != manifest.context_id:
            raise _error(part_path, "id не совпадает с manifest.")
        if parsed.base_id != manifest.base_id:
            raise _error(part_path, "base не совпадает с manifest.")
        if parsed.is_diff != (manifest.mode == "diff"):
            raise _error(part_path, "mode не совпадает с manifest.")
        if parsed.meta.get("split") != "true":
            raise _error(part_path, "в meta отсутствует split=true.")
        if parsed.meta.get("part") != str(number):
            raise _error(part_path, f"ожидался part={number}.")
        if "parts" in parsed.meta:
            raise _error(part_path, "meta parts запрещён.")

        section_paths = tuple(file.rel_path for file in parsed.files)
        if section_paths != entry.files:
            missing = sorted(set(entry.files) - set(section_paths))
            extra = sorted(set(section_paths) - set(entry.files))
            if missing or extra:
                raise _error(
                    part_path,
                    f"секции не совпадают с files; отсутствуют: {missing}, лишние: {extra}.",
                )
            raise _error(part_path, "порядок файловых секций не совпадает с files.")
        repeated = seen_files & set(section_paths)
        if repeated:
            raise _error(part_path, f"повторная секция файла {sorted(repeated)[0]}.")
        seen_files.update(section_paths)
        merged_files.extend(parsed.files)

        if is_v2:
            if manifest.mode == "diff" and number == 1:
                if tuple(sorted(parsed.deleted_files)) != manifest.deleted:
                    raise _error(part_path, "deleted первой части не совпадает с manifest.")
            elif parsed.deleted_files:
                raise _error(part_path, "удаления допустимы только в первой diff-части.")
        elif manifest.mode == "full":
            if parsed.tree_files != common_tree:
                raise _error(part_path, "полное дерево отличается от первой части.")
        elif number == 1:
            if _ordered_deleted(text) != manifest.deleted:
                raise _error(part_path, "deleted первой части не совпадает с manifest.")
        elif parsed.deleted_files:
            raise _error(part_path, "удаления допустимы только в первой diff-части.")

    if is_v2:
        if seen_files != common_tree:
            raise _error(path, "общее дерево не совпадает с объединением files.")
        tree_files = common_tree
        deleted_files = frozenset(manifest.deleted)
    elif manifest.mode == "full":
        if seen_files != common_tree:
            raise _error(path, "объединение files не совпадает с полным деревом.")
        tree_files = common_tree
        deleted_files = frozenset()
    else:
        tree_files = frozenset().union(*(parsed.tree_files for parsed in parsed_parts))
        if tree_files != seen_files:
            raise _error(path, "объединённое дерево diff не совпадает с files.")
        deleted_files = frozenset(manifest.deleted)

    meta = {
        "date": first.meta.get("date", ""),
        "time": first.meta.get("time", ""),
    }
    if first.meta.get("version"):
        meta["version"] = first.meta["version"]
    meta["id"] = manifest.context_id
    if manifest.base_id:
        meta["base"] = manifest.base_id
    if manifest.mode == "diff":
        meta["mode"] = "diff"
    return ParsedContext(
        root_name=manifest.root_name,
        files=tuple(merged_files),
        tree_files=tree_files,
        meta=meta,
        deleted_files=deleted_files,
    )


def load_context_source(path: Path) -> ParsedContext:
    """Загружает одиночный Markdown либо объединяет комплект.

    Args:
        path: путь к Markdown или manifest.json.

    Returns:
        ParsedContext: одиночный разбор либо проверенное объединение частей.

    Raises:
        ContextFormatError: если вход, manifest или любая часть повреждены.
    """
    if path.name == MANIFEST_FILE_NAME:
        manifest = _read_manifest(path)
        return _merge_bundle(path, manifest)
    try:
        parsed = load_context(path)
    except ContextFormatError as error:
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        first_line = next((line for line in text.split("\n") if line.strip()), "")
        if first_line.startswith(META_PREFIX) and " split=true" in first_line:
            raise _error(path, "это часть комплекта; укажите manifest.json.") from error
        raise _error(path, str(error)) from error
    except OSError as error:
        raise _error(path, f"файл не читается: {error}") from error
    if parsed.meta.get("split") == "true":
        raise _error(path, "это часть комплекта; укажите manifest.json.")
    return parsed
