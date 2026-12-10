"""Тесты системного вывода CLI."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME  # noqa: E402
from repoport.cli import main  # noqa: E402
from repoport.cli.parser import _normalize_argv, build_parser  # noqa: E402
from repoport.project.config import GLOBAL_CONFIG_DIR_ENV  # noqa: E402
from repoport.transfer.state import RestoreInfo, save_restore_info, sha256_text  # noqa: E402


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


class CliDiffTest(unittest.TestCase):
    """Проверки генерации накопительного diff через CLI."""

    def _create_restored_project(
        self, root: Path, files: dict[str, str] | None = None, base: str = "base456"
    ) -> Path:
        """Создаёт настроенный проект с валидным baseline."""
        base_dir = root / "proj"
        base_dir.mkdir(parents=True)
        files = files if files is not None else {"a.py": "same\n"}
        for rel_path, text in files.items():
            (base_dir / rel_path).write_text(text, encoding="utf-8")
        config_dir = base_dir / CONFIG_DIR_NAME
        config_dir.mkdir()
        (config_dir / "config.toml").write_text("[mask]\nenabled = false\n", encoding="utf-8")
        (config_dir / "prompt.md").write_text("СТАНДАРТНЫЙ ПРОМПТ\n", encoding="utf-8")
        save_restore_info(
            base_dir,
            RestoreInfo(
                base=base,
                files=frozenset(files),
                hashes={rel_path: sha256_text(text) for rel_path, text in files.items()},
            ),
        )
        return base_dir

    def test_legacy_restore_without_hashes_gets_exact_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            restore_path = base_dir / CONFIG_DIR_NAME / "restore.json"
            restore_path.write_text(
                json.dumps({"format_version": 1, "base": "base456", "files": ["a.py"]}),
                encoding="utf-8",
            )
            stdout = StringIO()
            stderr = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 1)
            self.assertEqual(
                stderr.getvalue(),
                "[ОШИБКА] Невозможно создать diff: сведения о восстановлении не содержат "
                "согласованных базовых хешей. Повторите восстановление из исходного полного "
                "контекста текущей версией.\n",
            )
            self.assertNotIn("Предварительная оценка", stdout.getvalue())
            self.assertFalse((base_dir / CONFIG_DIR_NAME / "context.md").exists())

    def test_restore_without_base_gets_separate_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root, base="")
            stderr = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()), redirect_stderr(stderr):
                    result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 1)
            self.assertEqual(
                stderr.getvalue(),
                "[ОШИБКА] Невозможно создать diff: в сведениях о восстановлении отсутствует "
                "идентификатор базовой выгрузки.\n",
            )

    def test_default_prompt_is_not_loaded_on_restored_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            prompt_path = base_dir / CONFIG_DIR_NAME / "prompt.md"
            prompt_path.write_text("СТАНДАРТНЫЙ ПРОМПТ\n", encoding="utf-8")
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with patch("repoport.cli.generate.load_prompt_header") as load_prompt:
                    with redirect_stdout(stdout):
                        result = main(["md", "--base", str(base_dir)])

            load_prompt.assert_not_called()
            self.assertEqual(result, 0)
            self.assertNotIn("[ВНИМАНИЕ]", stdout.getvalue())
            self.assertNotIn(
                "СТАНДАРТНЫЙ ПРОМПТ",
                (base_dir / CONFIG_DIR_NAME / "context.md").read_text(encoding="utf-8"),
            )

    def test_explicit_prompt_is_included_in_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            (base_dir / CONFIG_DIR_NAME / "prompt.md").write_text(
                "ЯВНЫЙ ПРОМПТ\n", encoding="utf-8"
            )
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()):
                    result = main(
                        ["md", "--base", str(base_dir), "--prompt", "default"]
                    )

            self.assertEqual(result, 0)
            self.assertIn(
                "ЯВНЫЙ ПРОМПТ",
                (base_dir / CONFIG_DIR_NAME / "context.md").read_text(encoding="utf-8"),
            )

    def test_diff_output_contains_operation_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(
                root, {"changed.py": "old\n", "deleted.py": "delete\n"}
            )
            (base_dir / "changed.py").write_text("new\n", encoding="utf-8")
            (base_dir / "new.py").write_text("new\n", encoding="utf-8")
            (base_dir / "deleted.py").unlink()
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(stdout):
                    result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 0)
            self.assertIn("[OK] Diff записан в ", stdout.getvalue())
            self.assertIn("Файлов с содержимым: 2, удалённых файлов: 1", stdout.getvalue())

    def test_empty_diff_output_contains_zero_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(stdout):
                    result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 0)
            self.assertIn("Файлов с содержимым: 0, удалённых файлов: 0", stdout.getvalue())

    def test_full_context_success_output_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "proj"
            base_dir.mkdir()
            (base_dir / "a.py").write_text("same\n", encoding="utf-8")
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()):
                    main(["init", "--base", str(base_dir)])
                with redirect_stdout(stdout):
                    result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 0)
            self.assertIn("[OK] Контекст записан в ", stdout.getvalue())
            self.assertNotIn("Diff записан", stdout.getvalue())
            self.assertNotIn("Файлов с содержимым", stdout.getvalue())

    def test_restore_rejects_diff_without_creating_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            context_path = root / "diff.md"
            context_path.write_text(
                "<!-- repoport: date=11.12.2026 time=00:30 id=abc123 base=base456 mode=diff -->\n\n"
                "## Project tree proj:\n\n```text\n```\n\n"
                "## Deleted files:\n\n```text\n```\n\n"
                "## File contents:\n\n",
                encoding="utf-8",
            )
            destination = root / "destination"
            stderr = StringIO()
            with redirect_stdout(StringIO()), redirect_stderr(stderr):
                result = main(["-r", str(context_path), "--dest", str(destination)])

            self.assertEqual(result, 1)
            self.assertEqual(
                stderr.getvalue(),
                f"[ОШИБКА] Файл {context_path} содержит diff и не может использоваться "
                "для восстановления проекта. Используйте его с -s.\n",
            )
            self.assertFalse(destination.exists())

    def test_help_describes_diff_and_restore_sync_limits(self) -> None:
        help_text = build_parser().format_help()
        stdout = StringIO()
        with redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as result:
                main(["md", "-h"])

        self.assertEqual(result.exception.code, 0)
        md_help = stdout.getvalue()
        self.assertIn("полный контекст или diff", help_text)
        self.assertIn("только из полного файла контекста", help_text)
        self.assertIn("накопительный diff", md_help)
        self.assertIn("без явного --prompt", md_help)
        self.assertNotIn("--full", help_text + md_help)

    def test_full_mode_flag_does_not_exist(self) -> None:
        with redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as result:
                build_parser().parse_args(_normalize_argv(["--full"]))

        self.assertEqual(result.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
