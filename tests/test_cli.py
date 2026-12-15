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
from repoport.context.parser import parse_context  # noqa: E402
from repoport.project.config import GLOBAL_CONFIG_DIR_ENV  # noqa: E402
from repoport.transfer.state import (  # noqa: E402
    RestoreInfo,
    load_restore_info,
    save_restore_info,
    sha256_text,
)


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
                "[ГОТОВО]: Значения подставлены: 4\n"
                "  Изменено файлов: 2\n"
                "[ИНФО]: Значения из mask_map.json подставлены: 2\n"
                "    - __MASK_URL_01__: app/a.py\n"
                "    - __MASK_URL_01__: app/b.py\n"
                "    - __MASK_URL_02__: app/b.py\n"
                "[ВНИМАНИЕ]: Плейсхолдеры без значений в mask_map.json: 1\n"
                "    - __MASK_URL_03__: app/b.py\n"
                "[ВНИМАНИЕ]: Плейсхолдеры отсутствуют в mask_map.json: 1\n"
                "    - __MASK_URL_04__: app/b.py\n",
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
                "[ВНИМАНИЕ]: Плейсхолдеры без значений в mask_map.json: 1\n"
                "    - __MASK_URL_01__: app/a.py\n",
            )
            self.assertNotIn("[ИНФО]: Значения из", stdout.getvalue())


class CliDiffTest(unittest.TestCase):
    """Проверки генерации инкрементального diff через CLI."""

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
                "[ОШИБКА]: Невозможно создать diff: "
                "базовые хеши отсутствуют или несогласованы\n"
                "  Повторите восстановление из исходного полного контекста текущей версией\n",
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
                "[ОШИБКА]: Невозможно создать diff: "
                "не указан идентификатор базовой выгрузки\n",
            )

    def test_default_prompt_is_not_loaded_on_restored_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            prompt_path = base_dir / CONFIG_DIR_NAME / "prompt.md"
            prompt_path.write_text("СТАНДАРТНЫЙ ПРОМПТ\n", encoding="utf-8")
            (base_dir / "a.py").write_text("changed\n", encoding="utf-8")
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with patch("repoport.cli.generate.load_prompt_header") as load_prompt:
                    with redirect_stdout(stdout):
                        result = main(["md", "--base", str(base_dir), "--yes"])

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
            (base_dir / "a.py").write_text("changed\n", encoding="utf-8")
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()):
                    result = main(
                        ["md", "--base", str(base_dir), "--prompt", "default", "--yes"]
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
                    result = main(["md", "--base", str(base_dir), "--yes"])

            self.assertEqual(result, 0)
            self.assertIn("[ГОТОВО]: Diff записан: ", stdout.getvalue())
            self.assertIn("Файлов с содержимым: 2\n  Удалённых файлов: 1", stdout.getvalue())
            content = (base_dir / CONFIG_DIR_NAME / "context.md").read_text(encoding="utf-8")
            self.assertIn(
                f"  Размер контекста: {len(content)} символов, "
                f"{len(content.encode('utf-8'))} байт (UTF-8)\n",
                stdout.getvalue(),
            )

    def test_no_changes_do_not_write_diff_or_advance_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            before = load_restore_info(base_dir)
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with patch("builtins.input") as confirm:
                    with redirect_stdout(stdout):
                        result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 0)
            confirm.assert_not_called()
            self.assertIn("[ИНФО]: Изменений нет: diff не создан", stdout.getvalue())
            self.assertFalse((base_dir / CONFIG_DIR_NAME / "context.md").exists())
            self.assertEqual(load_restore_info(base_dir), before)

    def test_declined_diff_preserves_output_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            (base_dir / "a.py").write_text("changed\n", encoding="utf-8")
            output = base_dir / CONFIG_DIR_NAME / "context.md"
            output.write_bytes(b"previous\n")
            before = load_restore_info(base_dir)
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with patch("builtins.input", return_value="n") as confirm:
                    with redirect_stdout(stdout):
                        result = main(["md", "--base", str(base_dir)])

            self.assertEqual(result, 0)
            confirm.assert_called_once_with("Сгенерировать diff? [y/n]: ")
            self.assertIn("[ИНФО]: Генерация diff отменена", stdout.getvalue())
            self.assertEqual(output.read_bytes(), b"previous\n")
            self.assertEqual(load_restore_info(base_dir), before)

    def test_write_error_does_not_advance_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            (base_dir / "a.py").write_text("changed\n", encoding="utf-8")
            before = load_restore_info(base_dir)
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    result = main(
                        [
                            "md",
                            "--base",
                            str(base_dir),
                            "--yes",
                            "--output",
                            str(base_dir / CONFIG_DIR_NAME),
                        ]
                    )

            self.assertEqual(result, 1)
            self.assertEqual(load_restore_info(base_dir), before)

    def test_confirmed_diff_advances_base_to_diff_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = self._create_restored_project(root)
            (base_dir / "a.py").write_text("changed\n", encoding="utf-8")
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with patch("builtins.input", return_value="y"):
                    with redirect_stdout(StringIO()):
                        result = main(["md", "--base", str(base_dir)])

            output = base_dir / CONFIG_DIR_NAME / "context.md"
            parsed = parse_context(output.read_text(encoding="utf-8"))
            info = load_restore_info(base_dir)
            self.assertEqual(result, 0)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.base, parsed.context_id)
            self.assertEqual(info.files, frozenset({"a.py"}))
            self.assertEqual(info.hashes, {"a.py": sha256_text("changed\n")})
            self.assertEqual(info.touched_files, frozenset())

    def test_full_output_contains_actual_character_and_byte_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "proj"
            base_dir.mkdir()
            (base_dir / "unicode.py").write_text("TEXT = 'Привет 🙂'\n", encoding="utf-8")
            stdout = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()):
                    main(["init", "--base", str(base_dir)])
                with redirect_stdout(stdout):
                    result = main(["md", "--base", str(base_dir)])

            content = (base_dir / CONFIG_DIR_NAME / "context.md").read_text(encoding="utf-8")
            self.assertEqual(result, 0)
            self.assertIn(
                f"  Размер контекста: {len(content)} символов, "
                f"{len(content.encode('utf-8'))} байт (UTF-8)\n",
                stdout.getvalue(),
            )

    def test_full_context_success_output_has_no_diff_counters(self) -> None:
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
            self.assertIn("[ГОТОВО]: Контекст записан: ", stdout.getvalue())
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
                f"[ОШИБКА]: Diff не подходит для восстановления проекта: {context_path}\n"
                f"  Примените его к существующему проекту: repoport -s {context_path}\n",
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
        self.assertIn("manifest.json", help_text)
        self.assertIn("отдельные части", help_text)
        self.assertIn("инкрементальный diff", md_help)
        self.assertIn("--yes", md_help)
        self.assertIn("без явного --prompt", md_help)
        self.assertIn("КАТАЛОГ", md_help)
        self.assertIn("[context].split = true", md_help)
        self.assertIn("tree.txt", md_help)
        self.assertIn("не должен совпадать с корнем --base", md_help)
        self.assertNotIn("--full", help_text + md_help)

    def test_full_mode_flag_does_not_exist(self) -> None:
        with redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as result:
                build_parser().parse_args(_normalize_argv(["--full"]))

        self.assertEqual(result.exception.code, 2)

    def test_argument_errors_use_common_prefix(self) -> None:
        cases = (
            (
                ["-r", "one.md", "-s", "two.md"],
                "Параметры -r и -s нельзя использовать вместе",
            ),
            (
                ["-r", "one.md", "md"],
                "Параметр -r нельзя использовать вместе с командой md",
            ),
            (
                ["--dest", "project"],
                "Параметры --dest и --force используются только с -r или -s",
            ),
        )
        for argv, message in cases:
            with self.subTest(argv=argv):
                stderr = StringIO()
                with redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as result:
                        main(argv)

                self.assertEqual(result.exception.code, 2)
                self.assertIn("Использование:", stderr.getvalue())
                self.assertTrue(stderr.getvalue().endswith(f"[ОШИБКА]: {message}\n"))


class CliContextPartsTest(unittest.TestCase):
    """Проверки комплектной генерации, размеров и безопасной очистки."""

    def _create_project(
        self,
        root: Path,
        files: dict[str, str],
        split: bool = True,
        max_chars: int = 200,
    ) -> Path:
        """Создаёт настроенный временный проект без чтения реальных конфигов."""
        base_dir = root / "proj"
        for rel_path, text in files.items():
            target = base_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        config_dir = base_dir / CONFIG_DIR_NAME
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text(
            "[mask]\nenabled = false\n\n"
            f"[context]\nsplit = {str(split).lower()}\nmax_chars = {max_chars}\n",
            encoding="utf-8",
        )
        return base_dir

    def _run(self, base_dir: Path, *args: str) -> tuple[int, str, str]:
        """Запускает md с изолированным глобальным конфигом."""
        stdout = StringIO()
        stderr = StringIO()
        with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(base_dir.parent / "global")}):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(["md", "--base", str(base_dir), "--yes", *args])
        return result, stdout.getvalue(), stderr.getvalue()

    def test_bundle_sizes_match_sum_and_exclude_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(
                Path(tmp),
                {
                    "a.py": "a = 'Привет'\n" * 10,
                    "b.py": "b = 2\n" * 10,
                    "c.py": "c = 3\n" * 10,
                },
            )

            result, stdout, stderr = self._run(base_dir)

            self.assertEqual(result, 0, stderr)
            output_dir = base_dir / CONFIG_DIR_NAME / "context"
            payload = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertGreater(len(payload["parts"]), 1)
            texts = [
                (output_dir / part["name"]).read_text(encoding="utf-8")
                for part in payload["parts"]
            ]
            tree_text = (output_dir / "tree.txt").read_text(encoding="utf-8")
            total_chars = len(tree_text) + sum(len(text) for text in texts)
            total_bytes = len(tree_text.encode("utf-8")) + sum(
                len(text.encode("utf-8")) for text in texts
            )
            self.assertEqual(payload["format_version"], 2)
            self.assertEqual(payload["tree"], "tree.txt")
            self.assertIn(f"  Частей: {len(texts)}\n", stdout)
            self.assertIn(
                f"  Размер контекста: {total_chars} символов, {total_bytes} байт (UTF-8)\n",
                stdout,
            )
            self.assertIn(
                f"  Дерево: {len(tree_text)} символов, "
                f"{len(tree_text.encode('utf-8'))} байт (UTF-8)\n",
                stdout,
            )
            for part, text in zip(payload["parts"], texts):
                self.assertIn(
                    f"    - {part['name']}: {len(text)} символов, "
                    f"{len(text.encode('utf-8'))} байт (UTF-8)\n",
                    stdout,
                )

    def test_diff_bundle_sizes_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files = {"a.py": "old\n" * 10, "deleted.py": "delete\n"}
            base_dir = self._create_project(Path(tmp), files, max_chars=160)
            save_restore_info(
                base_dir,
                RestoreInfo(
                    base="base456",
                    files=frozenset(files),
                    hashes={path: sha256_text(text) for path, text in files.items()},
                ),
            )
            (base_dir / "a.py").write_text("new\n" * 10, encoding="utf-8")
            (base_dir / "deleted.py").unlink()

            result, stdout, stderr = self._run(base_dir)

            self.assertEqual(result, 0, stderr)
            output_dir = base_dir / CONFIG_DIR_NAME / "context"
            payload = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
            texts = [
                (output_dir / part["name"]).read_text(encoding="utf-8")
                for part in payload["parts"]
            ]
            self.assertEqual(payload["mode"], "diff")
            tree_text = (output_dir / "tree.txt").read_text(encoding="utf-8")
            total_chars = len(tree_text) + sum(len(text) for text in texts)
            total_bytes = len(tree_text.encode("utf-8")) + sum(
                len(text.encode("utf-8")) for text in texts
            )
            self.assertIn("Файлов с содержимым: 1\n  Удалённых файлов: 1", stdout)
            self.assertIn(
                f"  Размер контекста: {total_chars} символов, {total_bytes} байт (UTF-8)\n",
                stdout,
            )

    def test_oversized_part_prints_one_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(
                Path(tmp), {"big.py": "x" * 1000}, max_chars=100
            )

            result, stdout, stderr = self._run(base_dir)

            self.assertEqual(result, 0, stderr)
            part = base_dir / CONFIG_DIR_NAME / "context" / "part-001.md"
            size = len(part.read_text(encoding="utf-8"))
            self.assertEqual(stdout.count("[ВНИМАНИЕ]: Превышен лимит части part-001.md:"), 1)
            self.assertIn(
                f"[ВНИМАНИЕ]: Превышен лимит части part-001.md: {size} символов "
                "при лимите 100",
                stdout,
            )

    def test_output_is_file_or_directory_by_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            single = self._create_project(root / "single", {"a.py": "a\n"}, split=False)
            result, _, stderr = self._run(single, "--output", "single.md")
            self.assertEqual(result, 0, stderr)
            self.assertTrue((single / "single.md").is_file())

            bundle = self._create_project(root / "bundle", {"a.py": "a\n"})
            result, _, stderr = self._run(bundle, "--output", "bundle-output")
            self.assertEqual(result, 0, stderr)
            self.assertTrue((bundle / "bundle-output" / "manifest.json").is_file())

    def test_existing_file_rejected_as_bundle_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(Path(tmp), {"a.py": "a\n"})
            output = base_dir / "occupied"
            output.write_text("keep", encoding="utf-8")

            result, stdout, stderr = self._run(base_dir, "--output", "occupied")

            self.assertEqual(result, 1)
            self.assertEqual(output.read_text(encoding="utf-8"), "keep")
            self.assertIn("должен быть каталогом", stderr)
            self.assertNotIn("[ГОТОВО]", stdout)

    def test_bundle_output_project_root_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, output in enumerate((".", "subdir/..", "absolute")):
                with self.subTest(output=output):
                    base_dir = self._create_project(root / str(index), {"a.py": "a = 1\n"})
                    previous_result, _, previous_stderr = self._run(
                        base_dir, "--output", "previous"
                    )
                    self.assertEqual(previous_result, 0, previous_stderr)
                    before = {
                        path.relative_to(base_dir): path.read_bytes()
                        for path in base_dir.rglob("*")
                        if path.is_file()
                    }
                    requested_output = str(base_dir) if output == "absolute" else output

                    result, stdout, stderr = self._run(
                        base_dir, "--output", requested_output
                    )

                    self.assertEqual(result, 1)
                    self.assertIn("не должен совпадать с корнем проекта", stderr)
                    self.assertNotIn("[ГОТОВО]", stdout)
                    self.assertFalse((base_dir / "manifest.json").exists())
                    self.assertFalse((base_dir / "part-001.md").exists())
                    after = {
                        path.relative_to(base_dir): path.read_bytes()
                        for path in base_dir.rglob("*")
                        if path.is_file()
                    }
                    self.assertEqual(after, before)

    def test_output_directory_excluded_from_next_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(Path(tmp), {"a.py": "a\n"})

            first_result, _, _ = self._run(base_dir, "--output", "exported")
            first = json.loads(
                (base_dir / "exported" / "manifest.json").read_text(encoding="utf-8")
            )
            second_result, _, _ = self._run(base_dir, "--output", "exported")
            second = json.loads(
                (base_dir / "exported" / "manifest.json").read_text(encoding="utf-8")
            )

            self.assertEqual(first_result, 0)
            self.assertEqual(second_result, 0)
            files = [path for part in second["parts"] for path in part["files"]]
            self.assertFalse(any(path.startswith("exported/") for path in files))
            self.assertEqual(second["id"], first["id"])

    def test_stale_parts_cleanup_and_invalid_previous_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(
                Path(tmp),
                {"a.py": "a\n" * 20, "b.py": "b\n" * 20, "c.py": "c\n" * 20},
                max_chars=120,
            )
            output_dir = base_dir / CONFIG_DIR_NAME / "context"
            result, _, stderr = self._run(base_dir)
            self.assertEqual(result, 0, stderr)
            manifest = output_dir / "manifest.json"
            valid_manifest = manifest.read_bytes()
            payload = json.loads(valid_manifest)
            old_names = [part["name"] for part in payload["parts"]]
            self.assertGreater(len(old_names), 1)
            foreign = output_dir / "part-999.md"
            foreign.write_text("foreign", encoding="utf-8")
            keep = output_dir / "keep.txt"
            keep.write_text("keep", encoding="utf-8")
            config_path = base_dir / CONFIG_DIR_NAME / "config.toml"
            config_path.write_text(
                config_path.read_text(encoding="utf-8").replace("max_chars = 120", "max_chars = 100000"),
                encoding="utf-8",
            )

            manifest.write_text("{broken", encoding="utf-8")
            before = {name: (output_dir / name).read_bytes() for name in old_names}
            result, stdout, _ = self._run(base_dir)
            self.assertEqual(result, 1)
            self.assertNotIn("[ГОТОВО]", stdout)
            self.assertEqual(
                {name: (output_dir / name).read_bytes() for name in old_names}, before
            )

            manifest.write_bytes(valid_manifest)
            result, _, stderr = self._run(base_dir)
            self.assertEqual(result, 0, stderr)
            self.assertTrue((output_dir / "part-001.md").is_file())
            for name in old_names[1:]:
                self.assertFalse((output_dir / name).exists())
            self.assertEqual(foreign.read_text(encoding="utf-8"), "foreign")
            self.assertEqual(keep.read_text(encoding="utf-8"), "keep")

    def test_empty_full_split_rejected_before_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(Path(tmp), {})

            result, stdout, stderr = self._run(base_dir)

            self.assertEqual(result, 1)
            self.assertIn("пустой полный snapshot", stderr)
            self.assertNotIn("[ГОТОВО]", stdout)
            self.assertFalse((base_dir / CONFIG_DIR_NAME / "context").exists())

    def test_single_part_split_still_creates_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = self._create_project(Path(tmp), {"a.py": "a\n"}, max_chars=100000)

            result, _, stderr = self._run(base_dir)

            self.assertEqual(result, 0, stderr)
            output_dir = base_dir / CONFIG_DIR_NAME / "context"
            payload = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["parts"], [{"name": "part-001.md", "files": ["a.py"]}])

    def test_single_and_bundle_full_ids_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"a.py": "a = 1\n", "b.py": "b = 2\n"}
            single = self._create_project(root / "single", files, split=False)
            bundle = self._create_project(root / "bundle", files, split=True)

            single_result, _, _ = self._run(single)
            bundle_result, _, _ = self._run(bundle)

            self.assertEqual(single_result, 0)
            self.assertEqual(bundle_result, 0)
            parsed = parse_context(
                (single / CONFIG_DIR_NAME / "context.md").read_text(encoding="utf-8")
            )
            payload = json.loads(
                (bundle / CONFIG_DIR_NAME / "context" / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(payload["id"], parsed.context_id)


if __name__ == "__main__":
    unittest.main()
