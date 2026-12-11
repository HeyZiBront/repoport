"""Тесты объединения настроек и фильтрации файлов."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME  # noqa: E402
from repoport.project.config import ConfigError, GLOBAL_CONFIG_DIR_ENV, load_settings  # noqa: E402
from repoport.project.ignores import FileFilter  # noqa: E402


class SettingsTest(unittest.TestCase):
    """Проверки проектного и глобального конфигов."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.project = self.tmp / "project"
        (self.project / CONFIG_DIR_NAME).mkdir(parents=True)
        self.old_env = os.environ.get(GLOBAL_CONFIG_DIR_ENV)
        os.environ[GLOBAL_CONFIG_DIR_ENV] = str(self.tmp / "global")

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop(GLOBAL_CONFIG_DIR_ENV, None)
        else:
            os.environ[GLOBAL_CONFIG_DIR_ENV] = self.old_env

    def write(self, path: Path, text: str) -> None:
        """Записывает тестовый конфиг."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_global_merge_and_project_removal(self) -> None:
        self.write(
            self.tmp / "global" / "config.toml",
            '[include]\nextensions = [".ini"]\n'
            '[ignore]\nrules = ["global-dir"]\n'
            '[mask]\nterms = ["~Company"]\n',
        )
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            '[include]\nextensions = [".py", "!.ini"]\n[ignore]\nrules = ["local-dir"]\n',
        )

        settings = load_settings(self.project)

        self.assertIn(".py", settings.include_extensions)
        self.assertNotIn(".ini", settings.include_extensions)
        self.assertEqual(settings.ignore_rules, frozenset({"global-dir", "local-dir"}))
        self.assertEqual(settings.mask_terms, ("~Company",))

    def test_urls_ignore_merge_and_removal(self) -> None:
        self.assertEqual(load_settings(self.project).mask_urls_ignore, ())
        self.write(
            self.tmp / "global" / "config.toml",
            '[mask]\nurls_ignore = ["localhost", "*.example"]\n',
        )
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            '[mask]\nurls_ignore = ["https://a.example/x", "!*.example"]\n',
        )

        settings = load_settings(self.project)

        self.assertEqual(settings.mask_urls_ignore, ("https://a.example/x", "localhost"))

    def test_hosts_merge_and_removal(self) -> None:
        self.assertEqual(load_settings(self.project).mask_hosts, ())
        self.write(
            self.tmp / "global" / "config.toml",
            '[mask]\nhosts = ["*.example", "localhost"]\n',
        )
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            '[mask]\nhosts = ["api.example.org", "!*.example"]\n',
        )

        settings = load_settings(self.project)

        self.assertEqual(settings.mask_hosts, ("api.example.org", "localhost"))

    def test_hosts_must_be_list(self) -> None:
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            '[mask]\nhosts = "example.com"\n',
        )

        with self.assertRaises(ConfigError):
            load_settings(self.project)

    def test_secrets_ignore_merge_and_removal(self) -> None:
        self.assertEqual(load_settings(self.project).mask_secrets_ignore, ())
        self.write(
            self.tmp / "global" / "config.toml",
            '[mask]\nsecrets_ignore = ["Пароль", "demo"]\n',
        )
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            '[mask]\nsecrets_ignore = ["значение", "!demo"]\n',
        )

        settings = load_settings(self.project)

        self.assertEqual(settings.mask_secrets_ignore, ("значение", "Пароль"))

    def test_invalid_flag_is_rejected(self) -> None:
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            '[mask]\nenabled = "yes"\n',
        )
        with self.assertRaises(ConfigError):
            load_settings(self.project)

    def test_context_defaults(self) -> None:
        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            "[mask]\nenabled = false\n",
        )

        settings = load_settings(self.project)

        self.assertFalse(settings.context_split)
        self.assertEqual(settings.context_max_chars, 100000)

    def test_context_scalar_priority(self) -> None:
        self.write(
            self.tmp / "global" / "config.toml",
            "[context]\nsplit = true\nmax_chars = 200000\n",
        )
        settings = load_settings(self.project)
        self.assertTrue(settings.context_split)
        self.assertEqual(settings.context_max_chars, 200000)

        self.write(
            self.project / CONFIG_DIR_NAME / "config.toml",
            "[context]\nsplit = false\nmax_chars = 500\n",
        )
        settings = load_settings(self.project)
        self.assertFalse(settings.context_split)
        self.assertEqual(settings.context_max_chars, 500)

    def test_context_split_must_be_boolean(self) -> None:
        for value in ('"yes"', "1", "1.5", "[]"):
            with self.subTest(value=value):
                self.write(
                    self.project / CONFIG_DIR_NAME / "config.toml",
                    f"[context]\nsplit = {value}\n",
                )
                with self.assertRaises(ConfigError):
                    load_settings(self.project)

    def test_context_max_chars_must_be_positive_integer(self) -> None:
        for value in ("true", '"100"', "1.5", "[]", "0", "-1"):
            with self.subTest(value=value):
                self.write(
                    self.project / CONFIG_DIR_NAME / "config.toml",
                    f"[context]\nsplit = false\nmax_chars = {value}\n",
                )
                with self.assertRaises(ConfigError):
                    load_settings(self.project)

    def test_file_filter(self) -> None:
        settings = load_settings(self.project)
        file_filter = FileFilter.from_settings(
            self.project,
            settings,
        )

        self.assertTrue(file_filter.is_included(self.project / "main.py"))
        self.assertTrue(file_filter.is_included(self.project / "Dockerfile"))
        self.assertFalse(file_filter.is_included(self.project / "image.png"))
        self.assertTrue(file_filter.is_ignored(self.project / ".env"))
        self.assertTrue(file_filter.is_ignored(self.project / "venv" / "main.py"))


if __name__ == "__main__":
    unittest.main()
