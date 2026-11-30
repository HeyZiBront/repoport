"""Тесты системного вывода CLI."""

from __future__ import annotations

import sys
import unittest
from contextlib import redirect_stdout
from io import BytesIO, TextIOWrapper
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport.cli import main  # noqa: E402
from repoport.cli.parser import _normalize_argv, build_parser  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
