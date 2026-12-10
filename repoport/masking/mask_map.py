"""
Карта маскирования: соответствие «плейсхолдер → исходное значение».

Файл ``.repoport/mask_map.json`` содержит исходные, незамаскированные
значения и является локальным секретом. Он не должен попадать ни в один
репозиторий и ни в один сгенерированный контекст.

Однажды выданный плейсхолдер закрепляется за значением, пока значение
встречается в проекте. Это даёт два важных свойства:

- повторные запуски дают идентичный результат, поэтому диффы содержат только
  реальные изменения кода, а не перенумерованные заглушки;
- маскирование обратимо, то есть ответ модели можно вернуть к исходным
  значениям.

Записи, не встретившиеся при очередной генерации, удаляются
(``prune_unused``), но счётчики не уменьшаются: номер удалённого
плейсхолдера больше никогда не выдаётся другому значению. Поэтому старый
ответ модели не может быть восстановлен с чужими значениями — в худшем
случае плейсхолдер окажется неизвестным.

Пустое значение (``"__MASK_URL_01__": ""``) означает «плейсхолдер известен,
значение ещё не заполнено». Такие записи создаёт ``repoport -r`` на машине,
где проект восстановлен из контекста; пользователь вписывает значения, а
``repoport -a`` подставляет их в файлы. Пустая запись сохраняется, пока её
плейсхолдер встречается в файлах проекта.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

FORMAT_VERSION = 1

#: Плейсхолдер вида __MASK_URL_01__
PLACEHOLDER_RE = re.compile(r"__MASK_[A-Z]+_\d+__")

#: Типы маскируемых значений. Тип виден модели и подсказывает ей,
#: с какими данными она имеет дело.
KIND_URL = "URL"
KIND_HOST = "HOST"
KIND_EMAIL = "EMAIL"
KIND_JWT = "JWT"
KIND_TOKEN = "TOKEN"
KIND_SECRET = "SECRET"
KIND_PEM = "PEM"
KIND_TERM = "TERM"
#: ФИО на кириллице, найденные автоматически.
KIND_PERSON = "PERSON"
#: Плейсхолдер, буквально написанный в исходниках (пример в документации).
#: Его значение — сам текст плейсхолдера; так он не путается с настоящими.
KIND_LITERAL = "LITERAL"


class MaskMapFormatError(Exception):
    """Файл карты маскирования повреждён или несовместим по версии формата."""


@dataclass
class MaskMap:
    """
    Карта маскирования, привязанная к файлу на диске.

    Attributes:
        path: путь к файлу карты.
        counters: счётчики выданных плейсхолдеров по типам.
        entries: соответствие «плейсхолдер → исходное значение».
        used: плейсхолдеры, выданные или подтверждённые в текущем запуске.
    """

    path: Path
    counters: dict[str, int] = field(default_factory=dict)
    entries: dict[str, str] = field(default_factory=dict)
    used: set[str] = field(default_factory=set, repr=False)
    _reverse: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    _dirty: bool = field(default=False, repr=False)

    @classmethod
    def load(cls, path: Path) -> "MaskMap":
        """
        Загружает карту с диска. Если файла нет, возвращает пустую карту.

        Args:
            path: путь к файлу карты.

        Returns:
            MaskMap: загруженная или новая карта.

        Raises:
            MaskMapFormatError: если файл повреждён или версия формата не поддерживается.
        """
        if not path.exists():
            return cls(path=path)

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise MaskMapFormatError(
                f"Файл {path} не является корректным JSON: {error}. "
                'Проверьте экранирование в значениях: \\\\ вместо \\ и \\" вместо ".'
            ) from error

        if not isinstance(raw, dict):
            raise MaskMapFormatError(f"Файл {path} имеет неожиданную структуру.")

        version = raw.get("format_version")
        if version != FORMAT_VERSION:
            raise MaskMapFormatError(
                f"Файл {path} имеет версию формата {version!r}, "
                f"поддерживается {FORMAT_VERSION}."
            )

        entries = raw.get("entries") or {}
        counters = raw.get("counters") or {}

        if not isinstance(entries, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in entries.items()
        ):
            raise MaskMapFormatError(
                f"Файл {path}: значения в entries должны быть строками "
                '(пустая строка "" — значение не заполнено).'
            )

        mask_map = cls(path=path, counters=dict(counters), entries=dict(entries))
        mask_map._rebuild_reverse()
        return mask_map

    def _rebuild_reverse(self) -> None:
        """Перестраивает обратный индекс «(тип, значение) → плейсхолдер»."""
        self._reverse = {}
        for placeholder, original in self.entries.items():
            kind = self._kind_of(placeholder)
            if kind is not None and original:
                self._reverse[(kind, original)] = placeholder

    @staticmethod
    def _kind_of(placeholder: str) -> str | None:
        """
        Извлекает тип из плейсхолдера.

        Args:
            placeholder: строка вида ``__MASK_URL_01__``.

        Returns:
            str | None: тип (``URL``) либо None, если строка не похожа на плейсхолдер.
        """
        parts = placeholder.strip("_").split("_")
        if len(parts) < 3 or parts[0] != "MASK":
            return None
        return "_".join(parts[1:-1])

    def placeholder_for(self, kind: str, original: str) -> str:
        """
        Возвращает плейсхолдер для значения, выдавая новый при первой встрече.

        Args:
            kind: тип значения (одна из констант ``KIND_*``).
            original: исходное значение в точном исходном написании.

        Returns:
            str: плейсхолдер вида ``__MASK_URL_01__``.
        """
        key = (kind, original)
        existing = self._reverse.get(key)
        if existing is not None:
            self.used.add(existing)
            return existing

        number = self.counters.get(kind, 0) + 1
        self.counters[kind] = number
        placeholder = f"__MASK_{kind}_{number:02d}__"

        self.entries[placeholder] = original
        self._reverse[key] = placeholder
        self.used.add(placeholder)
        self._dirty = True

        return placeholder

    def new_placeholder(self, kind: str) -> str:
        """
        Выдаёт новый плейсхолдер с пустым значением.

        Нужен, когда значение неизвестно на этой машине — например, его
        добавили на машине Б, а применяют изменения на машине А.

        Args:
            kind: тип значения.

        Returns:
            str: новый плейсхолдер.
        """
        number = self.counters.get(kind, 0) + 1
        self.counters[kind] = number
        placeholder = f"__MASK_{kind}_{number:02d}__"
        self.entries[placeholder] = ""
        self.used.add(placeholder)
        self._dirty = True
        return placeholder

    @staticmethod
    def parse_placeholder(placeholder: str) -> tuple[str, int] | None:
        """
        Разбирает плейсхолдер на тип и номер.

        Args:
            placeholder: строка вида ``__MASK_URL_01__``.

        Returns:
            tuple[str, int] | None: (тип, номер) либо None.
        """
        if not PLACEHOLDER_RE.fullmatch(placeholder):
            return None
        kind, _, number = placeholder.strip("_")[len("MASK_"):].rpartition("_")
        return kind, int(number)

    def ensure_placeholder(self, placeholder: str) -> bool:
        """
        Добавляет плейсхолдер с пустым значением, если его ещё нет в карте.

        Счётчик типа поднимается до номера плейсхолдера, чтобы новые
        значения на этой машине не получили уже занятый номер.

        Args:
            placeholder: плейсхолдер вида ``__MASK_URL_01__``.

        Returns:
            bool: True, если запись была добавлена.
        """
        kind = self._kind_of(placeholder)
        if kind is None:
            return False

        number = int(placeholder.strip("_").rsplit("_", 1)[-1])
        if number > self.counters.get(kind, 0):
            self.counters[kind] = number
            self._dirty = True

        if placeholder in self.entries:
            return False

        self.entries[placeholder] = ""
        self._dirty = True
        return True

    def mark_used(self, placeholders: list[str]) -> None:
        """
        Отмечает плейсхолдеры, встретившиеся в файлах как есть.

        Нужно, чтобы очистка не удалила записи с пустыми значениями, пока
        соответствующие плейсхолдеры ещё стоят в файлах проекта.

        Args:
            placeholders: найденные в тексте плейсхолдеры.
        """
        self.used.update(placeholder for placeholder in placeholders if placeholder in self.entries)

    def original_for(self, placeholder: str) -> str | None:
        """
        Возвращает исходное значение по плейсхолдеру.

        Args:
            placeholder: плейсхолдер вида ``__MASK_URL_01__``.

        Returns:
            str | None: исходное значение либо None, если плейсхолдер неизвестен
                или его значение ещё не заполнено.
        """
        return self.entries.get(placeholder) or None

    def prune_unused(self) -> int:
        """
        Удаляет записи, которые не использовались в текущем запуске.

        Поведение:
        - вызывать после маскирования всего проекта, перед ``save``;
        - счётчики не уменьшаются, номера удалённых плейсхолдеров
          не переиспользуются;
        - если значение позже снова появится в проекте, оно получит
          новый плейсхолдер.

        Returns:
            int: количество удалённых записей.
        """
        unused = [placeholder for placeholder in self.entries if placeholder not in self.used]
        for placeholder in unused:
            original = self.entries.pop(placeholder)
            kind = self._kind_of(placeholder)
            if kind is not None:
                self._reverse.pop((kind, original), None)

        if unused:
            self._dirty = True
        return len(unused)

    def save(self) -> bool:
        """
        Сохраняет карту на диск, если она изменилась.

        Запись атомарная: сначала во временный файл, затем переименование.

        Returns:
            bool: True, если файл был записан.
        """
        if not self._dirty:
            return False

        payload = {
            "format_version": FORMAT_VERSION,
            "counters": dict(sorted(self.counters.items())),
            "entries": dict(sorted(self.entries.items())),
        }

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)

        self._dirty = False
        return True
