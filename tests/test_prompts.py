"""Тесты выбора стандартных, встроенных и локальных промптов."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME  # noqa: E402
from repoport.project.prompts import (  # noqa: E402
    PromptError,
    available_prompts,
    load_prompt_header,
)


class PromptSelectionTest(unittest.TestCase):
    """Проверки загрузки промпта по имени."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "project"
        self.config_dir = self.project / CONFIG_DIR_NAME
        self.config_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_prompt_is_unchanged(self) -> None:
        (self.config_dir / "prompt.md").write_text("  Локальный промпт\n", encoding="utf-8")

        self.assertEqual(load_prompt_header(self.project), "Локальный промпт\n\n")
        self.assertEqual(
            load_prompt_header(self.project, "default"),
            "Локальный промпт\n\n",
        )

    def test_missing_default_prompt_is_empty(self) -> None:
        self.assertEqual(load_prompt_header(self.project), "")

    def test_builtin_rpa_prompt(self) -> None:
        text = load_prompt_header(self.project, "rpa")

        self.assertTrue(text.startswith("# Роль\n"))
        self.assertIn("# README — Паспорт бота", text)
        self.assertIn("## 10. Дополнительная информация", text)
        self.assertNotIn("=====", text)
        self.assertTrue(text.endswith("\n\n"))

    def test_local_prompt_overrides_builtin(self) -> None:
        prompts = self.config_dir / "prompts"
        prompts.mkdir()
        (prompts / "rpa.md").write_text("Промпт проекта\n", encoding="utf-8")

        self.assertEqual(
            load_prompt_header(self.project, "rpa"),
            "Промпт проекта\n\n",
        )

    def test_available_prompts(self) -> None:
        prompts = self.config_dir / "prompts"
        prompts.mkdir()
        (prompts / "custom.md").write_text("Пользовательский\n", encoding="utf-8")

        self.assertEqual(available_prompts(self.project), ("custom", "default", "rpa"))

    def test_unknown_and_unsafe_names_are_rejected(self) -> None:
        for name in ("unknown", "../rpa", "rpa.md", "/tmp/prompt"):
            with self.subTest(name=name):
                with self.assertRaises(PromptError):
                    load_prompt_header(self.project, name)


if __name__ == "__main__":
    unittest.main()
