"""Выбор стандартного, встроенного или локального промпта контекста."""

from __future__ import annotations

import re
from importlib import resources
from pathlib import Path

from repoport import PACKAGE_NAME
from repoport.project.config import PROMPT_FILE_NAME, get_config_dir, read_default_text

PROMPTS_DIR_NAME = "prompts"
DEFAULT_PROMPT_NAME = "default"

_PROMPT_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


class PromptError(Exception):
    """Промпт с указанным именем не существует или имя недопустимо."""


def _builtin_prompt_names() -> frozenset[str]:
    """Возвращает имена промптов, упакованных с библиотекой."""
    prompts_dir = resources.files(f"{PACKAGE_NAME}.defaults").joinpath(PROMPTS_DIR_NAME)
    try:
        return frozenset(
            item.name[:-3]
            for item in prompts_dir.iterdir()
            if item.is_file() and item.name.endswith(".md")
        )
    except FileNotFoundError:
        return frozenset()


def available_prompts(base_dir: Path) -> tuple[str, ...]:
    """
    Перечисляет доступные имена промптов.

    Args:
        base_dir: корень проекта.

    Returns:
        tuple[str, ...]: ``default``, встроенные и локальные имена без повторов.
    """
    names = {DEFAULT_PROMPT_NAME, *_builtin_prompt_names()}
    local_dir = get_config_dir(base_dir) / PROMPTS_DIR_NAME
    if local_dir.is_dir():
        names.update(
            path.stem
            for path in local_dir.iterdir()
            if path.is_file() and path.suffix == ".md" and _PROMPT_NAME_RE.fullmatch(path.stem)
        )
    return tuple(sorted(names))


def _format_header(text: str) -> str:
    """Добавляет разделитель после промпта, не меняя его содержимое по краям."""
    text = text.strip()
    return f"{text}\n\n" if text else ""


def load_prompt_header(base_dir: Path, prompt_name: str = "") -> str:
    """
    Загружает выбранный промпт и готовит его для вставки в контекст.

    Без имени и для ``default`` используется существующий ``prompt.md``
    проекта. Для остальных имён локальный ``prompts/<имя>.md`` имеет приоритет
    над встроенным ресурсом.

    Args:
        base_dir: корень проекта.
        prompt_name: имя промпта либо пустая строка для стандартного.

    Returns:
        str: текст промпта с двумя переводами строки на конце либо пустая
            строка, если стандартный файл отсутствует или пуст.

    Raises:
        PromptError: если имя недопустимо или промпт не найден.
    """
    if prompt_name in ("", DEFAULT_PROMPT_NAME):
        prompt_file = get_config_dir(base_dir) / PROMPT_FILE_NAME
        if not prompt_file.exists():
            return ""
        return _format_header(prompt_file.read_text(encoding="utf-8"))

    if _PROMPT_NAME_RE.fullmatch(prompt_name) is None:
        raise PromptError(
            f"Недопустимое имя промпта {prompt_name!r}. "
            "Используйте только латинские буквы, цифры, '_' и '-'."
        )

    local_path = get_config_dir(base_dir) / PROMPTS_DIR_NAME / f"{prompt_name}.md"
    if local_path.is_file():
        return _format_header(local_path.read_text(encoding="utf-8"))

    if prompt_name not in _builtin_prompt_names():
        available = ", ".join(available_prompts(base_dir))
        raise PromptError(f"Промпт {prompt_name!r} не найден. Доступны: {available}.")

    return _format_header(read_default_text(f"{PROMPTS_DIR_NAME}/{prompt_name}.md"))
