"""Общие функции и коды возврата командной строки."""

from __future__ import annotations

import sys
from pathlib import Path

EXIT_OK = 0
EXIT_ERROR = 1


def _resolve_base_dir(base: str) -> Path | None:
    """
    Вычисляет и проверяет корень проекта.

    Args:
        base: значение аргумента --base.

    Returns:
        Path | None: абсолютный путь либо None, если каталога нет
            (сообщение об ошибке уже напечатано).
    """
    base_dir = Path(base).expanduser().resolve()
    if not base_dir.is_dir():
        print(f"[ОШИБКА] Директория {base_dir} не найдена.", file=sys.stderr)
        return None
    return base_dir


def _configure_utf8_output() -> None:
    """Настраивает UTF-8 для стандартного вывода и ошибок, если потоки это позволяют."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass
