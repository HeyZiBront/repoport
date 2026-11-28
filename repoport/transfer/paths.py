"""Проверка путей файлов, восстанавливаемых из контекста."""

from __future__ import annotations

from pathlib import Path, PurePosixPath


class UnsafePathError(Exception):
    """Путь файла в контексте ведёт за пределы папки назначения."""


def safe_target(destination: Path, rel_path: str) -> Path:
    """
    Вычисляет путь файла внутри папки назначения.

    Args:
        destination: папка назначения (абсолютный путь).
        rel_path: относительный путь из контекста.

    Returns:
        Path: абсолютный путь файла.

    Raises:
        UnsafePathError: если путь абсолютный, содержит ``..``, обратный
            слэш, диск Windows или иным способом выходит за пределы папки.
    """
    posix = PurePosixPath(rel_path)
    if (
        not rel_path
        or "\\" in rel_path
        or posix.is_absolute()
        or any(part in ("", ".", "..") for part in rel_path.split("/"))
        or ":" in posix.parts[0]
    ):
        raise UnsafePathError(f"недопустимый путь файла в контексте: {rel_path!r}")

    target = (destination / Path(*posix.parts)).resolve()
    if not target.is_relative_to(destination.resolve()):
        raise UnsafePathError(f"путь выходит за пределы папки назначения: {rel_path}")
    return target
