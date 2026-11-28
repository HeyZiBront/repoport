"""Тесты единого имени продукта, пакета и консольной команды."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - ветка для Python 3.9 и 3.10
    import tomli as tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import (  # noqa: E402
    CLI_ALIASES,
    CONFIG_DIR_NAME,
    PACKAGE_NAME,
    PROJECT_NAME,
    PROJECT_TITLE,
)
from repoport.cli.parser import build_parser  # noqa: E402
from repoport.context.render import META_PREFIX  # noqa: E402
from repoport.project.config import GLOBAL_CONFIG_DIR_ENV, read_default_text  # noqa: E402


class IdentityTest(unittest.TestCase):
    """Проверки согласованности runtime-имени и метаданных сборки."""

    def test_pyproject_matches_identity(self) -> None:
        root = Path(__file__).resolve().parent.parent
        raw = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))

        self.assertEqual(raw["project"]["name"], PROJECT_NAME)
        entrypoint = f"{PACKAGE_NAME}.cli:main"
        self.assertEqual(
            raw["project"]["scripts"],
            {
                PROJECT_NAME: entrypoint,
                **{alias: entrypoint for alias in CLI_ALIASES},
            },
        )
        self.assertEqual(
            raw["tool"]["poetry"]["packages"],
            [{"include": PACKAGE_NAME}],
        )
        for resource in raw["tool"]["poetry"]["include"]:
            self.assertTrue(resource["path"].startswith(f"{PACKAGE_NAME}/defaults/"))

    def test_runtime_name_is_derived(self) -> None:
        env_prefix = PROJECT_NAME.upper().replace("-", "_")

        self.assertEqual(CONFIG_DIR_NAME, f".{PROJECT_NAME}")
        self.assertEqual(GLOBAL_CONFIG_DIR_ENV, f"{env_prefix}_CONFIG_DIR")
        self.assertEqual(META_PREFIX, f"<!-- {PROJECT_NAME}: ")
        self.assertEqual(build_parser().prog, PROJECT_NAME)

    def test_default_resources_use_identity(self) -> None:
        for filename in ("config.toml", "global_config.toml", "agents_prompt.md"):
            with self.subTest(filename=filename):
                text = read_default_text(filename)
                self.assertNotIn("{{PROJECT_NAME}}", text)
                self.assertNotIn("{{PROJECT_TITLE}}", text)
                self.assertNotIn("{{CONFIG_DIR_NAME}}", text)

        self.assertIn(PROJECT_NAME, read_default_text("config.toml"))
        self.assertIn(PROJECT_TITLE, read_default_text("agents_prompt.md"))

    def test_resources_accept_another_name(self) -> None:
        with mock.patch.multiple(
            f"{PACKAGE_NAME}.project.config",
            PROJECT_NAME="newport",
            PROJECT_TITLE="NewPort",
            CONFIG_DIR_NAME=".newport",
        ):
            config = read_default_text("config.toml")
            agents = read_default_text("agents_prompt.md")

        self.assertTrue(config.startswith("# Настройки newport"))
        self.assertIn('".newport"', config)
        self.assertIn("Masked Values and NewPort", agents)
        self.assertIn("`.newport/mask_map.json`", agents)
        self.assertIn("`newport -a`", agents)


if __name__ == "__main__":
    unittest.main()
