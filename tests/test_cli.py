"""Тесты системного вывода CLI."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME  # noqa: E402
from repoport.cli import main  # noqa: E402
from repoport.cli.parser import _normalize_argv, build_parser  # noqa: E402
from repoport.project.config import GLOBAL_CONFIG_DIR_ENV  # noqa: E402


class CliEncodingTest(unittest.TestCase):
    """Проверки вывода в терминалах с ограниченной кодировкой."""

    def test_help_is_utf8_with_cp1252_stream(self) -> None:
        buffer = BytesIO()
        stream = TextIOWrapper(buffer, encoding="cp1252")

        with redirect_stdout(stream):
            with self.assertRaises(SystemExit) as result:
                main(["--help"])

        self.assertEqual(result.exception.code, 0)
        stream.flush()
        output = buffer.getvalue().decode("utf-8")
        self.assertIn("Использование:", output)
        self.assertIn("Восстановить проект", output)


class CliPromptTest(unittest.TestCase):
    """Проверки аргумента выбора промпта."""

    def test_prompt_without_explicit_md_command(self) -> None:
        for argv in (["--prompt", "rpa"], ["--prompt=rpa"]):
            with self.subTest(argv=argv):
                args = build_parser().parse_args(_normalize_argv(argv))

                self.assertEqual(args.command, "md")
                self.assertEqual(args.prompt, "rpa")


class CliApplyOutputTest(unittest.TestCase):
    """Проверки вывода заполненных плейсхолдеров при подстановке."""

    def _create_project(
        self,
        base_dir: Path,
        files: dict[str, str],
        entries: dict[str, str],
        pending: set[str],
    ) -> None:
        """Создаёт временный проект с картой и ожидающими плейсхолдерами."""
        for rel_path, text in files.items():
            path = base_dir / rel_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))

        config_dir = base_dir / CONFIG_DIR_NAME
        config_dir.mkdir(parents=True)
        (config_dir / "mask_map.json").write_text(
            json.dumps({"format_version": 1, "entries": entries}),
            encoding="utf-8",
        )
        (config_dir / "pending.json").write_text(
            json.dumps({"format_version": 1, "placeholders": sorted(pending)}),
            encoding="utf-8",
        )

    def test_apply_prints_all_filled_placeholder_files_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "project"
            self._create_project(
                base_dir,
                {
                    "app/a.py": 'SHARED = "__MASK_URL_01__"\n',
                    "app/b.py": (
                        'SHARED = "__MASK_URL_01__"\n'
                        'FIRST = "__MASK_URL_02__"\n'
                        'SECOND = "__MASK_URL_02__"\n'
                        'EMPTY = "__MASK_URL_03__"\n'
                        'UNKNOWN = "__MASK_URL_04__"\n'
                    ),
                },
                {
                    "__MASK_URL_01__": "https://filled-one.example",
                    "__MASK_URL_02__": "https://filled-two.example",
                    "__MASK_URL_03__": "",
                },
                {
                    "__MASK_URL_01__",
                    "__MASK_URL_02__",
                    "__MASK_URL_03__",
                    "__MASK_URL_04__",
                },
            )

            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(stdout):
                    result = main(["-a", str(base_dir)])

            self.assertEqual(result, 0)
            self.assertEqual(
                stdout.getvalue(),
                "[OK] Подставлено значений: 4, изменено файлов: 2\n"
                "[i] Заполнено из mask_map.json: 2 — подставлены в файлах:\n"
                "   __MASK_URL_01__  (app/a.py)\n"
                "   __MASK_URL_01__  (app/b.py)\n"
                "   __MASK_URL_02__  (app/b.py)\n"
                "[i] Не заполнено в mask_map.json: 1 — остались в файлах:\n"
                "   __MASK_URL_03__  (app/b.py)\n"
                "[ВНИМАНИЕ] Плейсхолдеров нет в mask_map.json: 1:\n"
                "   __MASK_URL_04__  (app/b.py)\n",
            )

    def test_apply_omits_filled_block_without_replacements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "project"
            self._create_project(
                base_dir,
                {"app/a.py": 'EMPTY = "__MASK_URL_01__"\n'},
                {"__MASK_URL_01__": ""},
                {"__MASK_URL_01__"},
            )

            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(stdout):
                    result = main(["-a", str(base_dir)])

            self.assertEqual(result, 0)
            self.assertEqual(
                stdout.getvalue(),
                "[i] Не заполнено в mask_map.json: 1 — остались в файлах:\n"
                "   __MASK_URL_01__  (app/a.py)\n",
            )
            self.assertNotIn("[i] Заполнено из", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
