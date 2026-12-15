"""Тесты инкрементального diff восстановленного проекта."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME  # noqa: E402
from repoport.cli import main  # noqa: E402
from repoport.context.parser import ContextFormatError, parse_context  # noqa: E402
from repoport.context.parts import load_context_source  # noqa: E402
from repoport.context.render import (  # noqa: E402
    render_diff_markdown,
    render_file_section,
    render_markdown,
)
from repoport.project.collector import (  # noqa: E402
    CollectedFile,
    ProjectSnapshot,
    TreeNode,
    select_snapshot_files,
)
from repoport.masking import MaskMap  # noqa: E402
from repoport.project.config import GLOBAL_CONFIG_DIR_ENV, get_config_dir  # noqa: E402
from repoport.transfer.paths import UnsafePathError  # noqa: E402
from repoport.transfer.state import (  # noqa: E402
    RestoreInfo,
    Snapshot,
    StateFormatError,
    compute_diff_id,
    load_restore_info,
    load_snapshot,
    save_restore_info,
    sha256_text,
)
from repoport.transfer.sync import sync_project  # noqa: E402

META = {
    "date": "11.12.2026",
    "time": "00:30",
    "id": "abc123",
    "base": "base456",
    "mode": "diff",
}


def single_file_snapshot(rel_path: str = "app/a.py", text: str = "x = 1\n") -> ProjectSnapshot:
    """Создаёт снимок с одним файлом в каталоге app."""
    return ProjectSnapshot(
        root_name="proj",
        tree=(TreeNode("app", True, (TreeNode("a.py", False),)),),
        files=(CollectedFile(rel_path, text),),
    )


def render_diff(snapshot: ProjectSnapshot, deleted: frozenset[str] = frozenset()) -> str:
    """Рендерит diff с обязательными служебными идентификаторами."""
    return render_diff_markdown(snapshot, deleted, meta=META)


def empty_mask_map(base_dir: Path) -> MaskMap:
    """Создаёт пустую карту для временного проекта."""
    return MaskMap(path=base_dir / CONFIG_DIR_NAME / "mask_map.json")


class DiffFormatTest(unittest.TestCase):
    """Проверки формата и разбора инкрементального diff."""

    def test_full_context_has_no_diff_fields(self) -> None:
        parsed = parse_context(render_markdown(single_file_snapshot(), meta={"id": "abc123"}))

        self.assertFalse(parsed.is_diff)
        self.assertEqual(parsed.deleted_files, frozenset())

    def test_diff_roundtrip_preserves_changed_file_bytes(self) -> None:
        files = (
            CollectedFile("app/crlf.py", "a = 1\r\nb = 2\r\n"),
            CollectedFile("app/noeol.py", "x = 'Привет'  "),
            CollectedFile("docs/fences.md", "````python\ntext  \n````\n"),
        )
        snapshot = ProjectSnapshot(
            root_name="proj",
            tree=(
                TreeNode(
                    "app",
                    True,
                    (TreeNode("crlf.py", False), TreeNode("noeol.py", False)),
                ),
                TreeNode("docs", True, (TreeNode("fences.md", False),)),
            ),
            files=files,
        )

        parsed = parse_context(render_diff(snapshot))

        self.assertTrue(parsed.is_diff)
        self.assertEqual(
            [(file.rel_path, file.text) for file in parsed.files],
            [(file.rel_path, file.text) for file in files],
        )

    def test_diff_tree_contains_only_changed_files(self) -> None:
        snapshot = ProjectSnapshot(
            root_name="proj",
            tree=(
                TreeNode(
                    "app",
                    True,
                    (
                        TreeNode("changed.py", False),
                        TreeNode("unchanged.py", False),
                    ),
                ),
                TreeNode("docs", True, (TreeNode("deleted.md", False),)),
            ),
            files=(
                CollectedFile("app/changed.py", "new\n"),
                CollectedFile("app/unchanged.py", "same\n"),
                CollectedFile("docs/deleted.md", "old\n"),
            ),
        )

        selected = select_snapshot_files(snapshot, frozenset({"app/changed.py"}))
        parsed = parse_context(render_diff(selected, frozenset({"docs/deleted.md"})))

        self.assertEqual(parsed.tree_files, frozenset({"app/changed.py"}))
        self.assertEqual(selected.files, (CollectedFile("app/changed.py", "new\n"),))
        self.assertEqual(
            selected.tree,
            (TreeNode("app", True, (TreeNode("changed.py", False),)),),
        )

    def test_empty_deleted_fence_roundtrip(self) -> None:
        parsed = parse_context(render_diff(single_file_snapshot()))

        self.assertEqual(parsed.deleted_files, frozenset())
        self.assertEqual(len(parsed.files), 1)

    def test_empty_diff_roundtrip(self) -> None:
        snapshot = ProjectSnapshot(root_name="proj", tree=(), files=())

        parsed = parse_context(render_diff(snapshot))

        self.assertTrue(parsed.is_diff)
        self.assertEqual(parsed.files, ())
        self.assertEqual(parsed.tree_files, frozenset())
        self.assertEqual(parsed.deleted_files, frozenset())

    def test_full_context_still_requires_file(self) -> None:
        snapshot = ProjectSnapshot(root_name="proj", tree=(), files=())

        with self.assertRaises(ContextFormatError):
            parse_context(render_markdown(snapshot))

    def test_diff_requires_id_and_base(self) -> None:
        for key in ("id", "base"):
            with self.subTest(key=key):
                meta = {**META, key: ""}
                with self.assertRaises(ContextFormatError):
                    parse_context(
                        render_diff_markdown(single_file_snapshot(), frozenset(), meta=meta)
                    )

    def test_unknown_context_mode_rejected(self) -> None:
        text = render_diff(single_file_snapshot()).replace("mode=diff", "mode=partial")

        with self.assertRaises(ContextFormatError):
            parse_context(text)

    def test_full_context_with_deleted_section_rejected(self) -> None:
        text = render_diff(single_file_snapshot()).replace("mode=diff", "mode=full")

        with self.assertRaises(ContextFormatError):
            parse_context(text)

    def test_diff_requires_deleted_section(self) -> None:
        text = render_diff(single_file_snapshot())
        start = text.index("## Deleted files:")
        end = text.index("## File contents:")

        with self.assertRaises(ContextFormatError):
            parse_context(text[:start] + text[end:])

    def test_diff_duplicate_deleted_rejected(self) -> None:
        text = render_diff(single_file_snapshot(), frozenset({"old.py"}))
        text = text.replace("old.py\n```", "old.py\nold.py\n```")

        with self.assertRaises(ContextFormatError):
            parse_context(text)

    def test_diff_blank_deleted_line_rejected(self) -> None:
        text = render_diff(single_file_snapshot(), frozenset({"old.py"}))
        text = text.replace("old.py\n```", "old.py\n\n```")

        with self.assertRaises(ContextFormatError):
            parse_context(text)

    def test_diff_absolute_deleted_rejected(self) -> None:
        with self.assertRaises(ContextFormatError):
            parse_context(render_diff(single_file_snapshot(), frozenset({"/old.py"})))

    def test_diff_duplicate_file_rejected(self) -> None:
        snapshot = single_file_snapshot()
        snapshot = ProjectSnapshot(
            root_name=snapshot.root_name,
            tree=snapshot.tree,
            files=(snapshot.files[0], snapshot.files[0]),
        )

        with self.assertRaises(ContextFormatError):
            parse_context(render_diff(snapshot))

    def test_diff_deleted_and_file_overlap_rejected(self) -> None:
        with self.assertRaises(ContextFormatError):
            parse_context(render_diff(single_file_snapshot(), frozenset({"app/a.py"})))

    def test_diff_tree_file_mismatch_rejected(self) -> None:
        snapshot = ProjectSnapshot(
            root_name="proj",
            tree=(TreeNode("extra.py", False),),
            files=(CollectedFile("app/a.py", "x = 1\n"),),
        )

        with self.assertRaises(ContextFormatError):
            parse_context(render_diff(snapshot))

    def test_select_snapshot_files_empty(self) -> None:
        snapshot = single_file_snapshot()

        selected = select_snapshot_files(snapshot, frozenset())

        self.assertEqual(selected.files, ())
        self.assertEqual(selected.tree, ())
        self.assertEqual(selected.root_name, snapshot.root_name)
        self.assertEqual(len(snapshot.files), 1)
        self.assertNotEqual(snapshot.tree, ())

    def test_render_file_section_remains_shared(self) -> None:
        snapshot = single_file_snapshot()
        diff = render_diff(snapshot)

        self.assertIn(render_file_section(snapshot.root_name, snapshot.files[0]), diff)


class RestoreHashesTest(unittest.TestCase):
    """Проверки baseline-хешей в restore.json."""

    def test_restore_info_hashes_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            info = RestoreInfo(
                base="base456",
                files=frozenset({"app/a.py"}),
                hashes={"app/a.py": "a" * 64},
                touched_files=frozenset({"app/a.py", "created.py"}),
            )

            save_restore_info(base_dir, info)

            self.assertEqual(load_restore_info(base_dir), info)

    def test_legacy_restore_info_loads_without_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            config_dir = get_config_dir(base_dir)
            config_dir.mkdir(parents=True)
            (config_dir / "restore.json").write_text(
                json.dumps({"format_version": 1, "base": "base456", "files": ["a.py"]}),
                encoding="utf-8",
            )

            info = load_restore_info(base_dir)

            self.assertIsNotNone(info)
            self.assertEqual(info.hashes, {})
            self.assertEqual(info.touched_files, frozenset())

    def test_mismatched_restore_hashes_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            config_dir = get_config_dir(base_dir)
            config_dir.mkdir(parents=True)
            (config_dir / "restore.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "base": "base456",
                        "files": ["a.py"],
                        "hashes": {"b.py": "a" * 64},
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(StateFormatError):
                load_restore_info(base_dir)

    def test_invalid_restore_hash_format_rejected(self) -> None:
        invalid_values = (1, "A" * 64, "a" * 63, "g" * 64)
        for value in invalid_values:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                base_dir = Path(tmp)
                config_dir = get_config_dir(base_dir)
                config_dir.mkdir(parents=True)
                (config_dir / "restore.json").write_text(
                    json.dumps(
                        {
                            "format_version": 1,
                            "base": "base456",
                            "files": ["a.py"],
                            "hashes": {"a.py": value},
                        }
                    ),
                    encoding="utf-8",
                )

                with self.assertRaises(StateFormatError):
                    load_restore_info(base_dir)

    def test_invalid_touched_files_rejected(self) -> None:
        invalid_values = ("a.py", [1], ["a.py", "a.py"])
        for value in invalid_values:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                base_dir = Path(tmp)
                config_dir = get_config_dir(base_dir)
                config_dir.mkdir(parents=True)
                (config_dir / "restore.json").write_text(
                    json.dumps(
                        {
                            "format_version": 1,
                            "base": "base456",
                            "files": ["a.py"],
                            "hashes": {"a.py": "a" * 64},
                            "touched_files": value,
                        }
                    ),
                    encoding="utf-8",
                )

                with self.assertRaises(StateFormatError):
                    load_restore_info(base_dir)


class DiffOperationsTest(unittest.TestCase):
    """Проверки операций и идентификатора инкрементального diff."""

    def _restore_machines(
        self, root: Path, files: dict[str, str]
    ) -> tuple[Path, Path]:
        """Создаёт полный цикл А → Б и инициализирует настройки Б."""
        machine_a = root / "A" / "proj"
        machine_b = root / "B" / "proj"
        machine_a.mkdir(parents=True)
        for rel_path, text in files.items():
            target = machine_a / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        (machine_a / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["md", "--base", str(machine_a)]), 0)
                self.assertEqual(main(["md", "--base", str(machine_a)]), 0)
                full_context = machine_a / CONFIG_DIR_NAME / "context.md"
                self.assertEqual(
                    main(["-r", str(full_context), "--dest", str(machine_b)]), 0
                )
                self.assertEqual(main(["md", "--base", str(machine_b)]), 0)
        return machine_a, machine_b

    def _generate_diff(self, machine_b: Path) -> Path:
        """Генерирует diff и возвращает путь к нему."""
        root = machine_b.parents[1]
        with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["md", "--base", str(machine_b), "--yes"]), 0)
        return machine_b / CONFIG_DIR_NAME / "context.md"

    def _sync(self, machine_a: Path, context_path: Path) -> None:
        """Применяет переданный diff на машине А."""
        with redirect_stdout(StringIO()):
            self.assertEqual(
                main(["-s", str(context_path), "--dest", str(machine_a)]), 0
            )

    def test_changed_new_deleted_and_reverted_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machine_a = root / "A" / "proj"
            machine_b = root / "B" / "proj"
            machine_a.mkdir(parents=True)
            for rel_path, text in {
                "changed.py": "old\n",
                "reverted.py": "same\n",
                "deleted.py": "delete\n",
                "unchanged.py": "keep\n",
            }.items():
                (machine_a / rel_path).write_text(text, encoding="utf-8")

            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()):
                    main(["md", "--base", str(machine_a)])
                    main(["md", "--base", str(machine_a)])
                    full_context = machine_a / CONFIG_DIR_NAME / "context.md"
                    main(["-r", str(full_context), "--dest", str(machine_b)])
                    (machine_b / "changed.py").write_text("new\n", encoding="utf-8")
                    (machine_b / "new.py").write_text("new file\n", encoding="utf-8")
                    (machine_b / "deleted.py").unlink()
                    (machine_b / "reverted.py").write_text("temporary\n", encoding="utf-8")
                    (machine_b / "reverted.py").write_text("same\n", encoding="utf-8")
                    main(["md", "--base", str(machine_b), "--yes"])
                    main(["md", "--base", str(machine_b), "--yes"])

            parsed = parse_context(
                (machine_b / CONFIG_DIR_NAME / "context.md").read_text(encoding="utf-8")
            )
            file_paths = {file.rel_path for file in parsed.files}

            self.assertIn("changed.py", file_paths)
            self.assertIn("new.py", file_paths)
            self.assertIn("deleted.py", parsed.deleted_files)
            self.assertNotIn("reverted.py", file_paths)
            self.assertNotIn("unchanged.py", file_paths)

    def test_synced_change_revert_and_new_file_deletion_are_exported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            machine_a, machine_b = self._restore_machines(
                Path(tmp), {"a.py": "ORIGINAL\n", "keep.py": "KEEP\n"}
            )
            (machine_b / "a.py").write_text("CHANGED\n", encoding="utf-8")
            (machine_b / "new.py").write_text("NEW\n", encoding="utf-8")
            first = self._generate_diff(machine_b)
            first_parsed = parse_context(first.read_text(encoding="utf-8"))
            first_info = load_restore_info(machine_b)
            assert first_info is not None
            self.assertEqual(first_info.base, first_parsed.context_id)
            self.assertEqual(first_info.touched_files, frozenset())
            self._sync(machine_a, first)

            (machine_b / "a.py").write_text("ORIGINAL\n", encoding="utf-8")
            (machine_b / "new.py").unlink()
            second = self._generate_diff(machine_b)
            parsed = parse_context(second.read_text(encoding="utf-8"))

            files = {file.rel_path: file.text for file in parsed.files}
            self.assertEqual(parsed.base_id, first_parsed.context_id)
            self.assertEqual(files.get("a.py"), "ORIGINAL\n")
            self.assertIn("new.py", parsed.deleted_files)
            self.assertNotIn("keep.py", files)
            info = load_restore_info(machine_b)
            assert info is not None
            self.assertEqual(info.base, parsed.context_id)
            self.assertEqual(info.touched_files, frozenset())
            self._sync(machine_a, second)
            self.assertEqual(
                (machine_a / "a.py").read_text(encoding="utf-8"), "ORIGINAL\n"
            )
            self.assertFalse((machine_a / "new.py").exists())

            (machine_b / "a.py").write_text("CHANGED\n", encoding="utf-8")
            third = self._generate_diff(machine_b)
            third_parsed = parse_context(third.read_text(encoding="utf-8"))
            self.assertEqual(third_parsed.base_id, parsed.context_id)
            self.assertNotEqual(third_parsed.context_id, first_parsed.context_id)
            self._sync(machine_a, third)
            self.assertEqual(
                (machine_a / "a.py").read_text(encoding="utf-8"), "CHANGED\n"
            )

    def test_second_diff_contains_only_new_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            machine_a, machine_b = self._restore_machines(
                Path(tmp),
                {"a.py": "ORIGINAL\n", "other.py": "OTHER\n"},
            )
            (machine_b / "a.py").write_text("CHANGED\n", encoding="utf-8")
            (machine_b / "new.py").write_text("NEW\n", encoding="utf-8")
            first = self._generate_diff(machine_b)
            first_parsed = parse_context(first.read_text(encoding="utf-8"))
            self._sync(machine_a, first)

            (machine_b / "other.py").write_text("CHANGED OTHER\n", encoding="utf-8")
            second = self._generate_diff(machine_b)
            parsed = parse_context(second.read_text(encoding="utf-8"))

            files = {file.rel_path: file.text for file in parsed.files}
            self.assertEqual(parsed.base_id, first_parsed.context_id)
            self.assertEqual(files, {"other.py": "CHANGED OTHER\n"})
            self.assertEqual(parsed.deleted_files, frozenset())
            self._sync(machine_a, second)
            self.assertEqual(
                (machine_a / "a.py").read_text(encoding="utf-8"), "CHANGED\n"
            )
            self.assertEqual(
                (machine_a / "new.py").read_text(encoding="utf-8"), "NEW\n"
            )
            self.assertEqual(
                (machine_a / "other.py").read_text(encoding="utf-8"),
                "CHANGED OTHER\n",
            )

    def test_synced_baseline_deletion_can_be_restored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            machine_a, machine_b = self._restore_machines(
                Path(tmp), {"doomed.py": "ORIGINAL\n"}
            )
            (machine_b / "doomed.py").unlink()
            first = self._generate_diff(machine_b)
            self._sync(machine_a, first)
            self.assertFalse((machine_a / "doomed.py").exists())

            (machine_b / "doomed.py").write_text("ORIGINAL\n", encoding="utf-8")
            second = self._generate_diff(machine_b)
            parsed = parse_context(second.read_text(encoding="utf-8"))

            files = {file.rel_path: file.text for file in parsed.files}
            self.assertEqual(files.get("doomed.py"), "ORIGINAL\n")
            self.assertNotIn("doomed.py", parsed.deleted_files)
            self._sync(machine_a, second)
            self.assertEqual(
                (machine_a / "doomed.py").read_text(encoding="utf-8"),
                "ORIGINAL\n",
            )

    def test_no_changes_preserve_diff_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machine_a, machine_b = self._restore_machines(root, {"a.py": "ORIGINAL\n"})
            del machine_a
            (machine_b / "a.py").write_text("CHANGED\n", encoding="utf-8")
            first = self._generate_diff(machine_b)
            first_text = first.read_text(encoding="utf-8")
            first_info = load_restore_info(machine_b)
            config_path = machine_b / CONFIG_DIR_NAME / "config.toml"
            config_path.write_text(
                config_path.read_text(encoding="utf-8").replace(
                    "max_chars = 100000", "max_chars = 1"
                ),
                encoding="utf-8",
            )

            second = self._generate_diff(machine_b)
            second_text = second.read_text(encoding="utf-8")
            second_info = load_restore_info(machine_b)

            self.assertEqual(second_text.split("\n", 1)[1], first_text.split("\n", 1)[1])
            self.assertEqual(
                parse_context(second_text).context_id,
                parse_context(first_text).context_id,
            )
            self.assertIsNotNone(first_info)
            self.assertIsNotNone(second_info)
            assert first_info is not None and second_info is not None
            self.assertEqual(second_info, first_info)
            self.assertEqual(first_info.base, parse_context(first_text).context_id)
            self.assertEqual(first_info.touched_files, frozenset())

    def test_single_and_bundle_diff_have_same_operations_id_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            single_a, single_b = self._restore_machines(
                root / "single", {"a.py": "OLD\n", "deleted.py": "DELETE\n"}
            )
            bundle_a, bundle_b = self._restore_machines(
                root / "bundle", {"a.py": "OLD\n", "deleted.py": "DELETE\n"}
            )
            for machine in (single_b, bundle_b):
                (machine / "a.py").write_text("NEW\n" * 10, encoding="utf-8")
                (machine / "new.py").write_text("CREATED\n" * 10, encoding="utf-8")
                (machine / "deleted.py").unlink()
            config_path = bundle_b / CONFIG_DIR_NAME / "config.toml"
            config_path.write_text(
                config_path.read_text(encoding="utf-8")
                .replace("split = false", "split = true")
                .replace("max_chars = 100000", "max_chars = 120"),
                encoding="utf-8",
            )

            single_path = self._generate_diff(single_b)
            self._generate_diff(bundle_b)
            bundle_path = bundle_b / CONFIG_DIR_NAME / "context" / "manifest.json"
            single = parse_context(single_path.read_text(encoding="utf-8"))
            bundle = load_context_source(bundle_path)

            self.assertEqual(bundle.context_id, single.context_id)
            self.assertEqual(bundle.base_id, single.base_id)
            self.assertEqual(bundle.files, single.files)
            self.assertEqual(bundle.deleted_files, single.deleted_files)
            single_info = load_restore_info(single_b)
            bundle_info = load_restore_info(bundle_b)
            self.assertIsNotNone(single_info)
            self.assertIsNotNone(bundle_info)
            assert single_info is not None and bundle_info is not None
            self.assertEqual(bundle_info.touched_files, single_info.touched_files)
            self.assertEqual(bundle_info.files, single_info.files)
            self.assertEqual(bundle_info.hashes, single_info.hashes)

            self._sync(single_a, single_path)
            self._sync(bundle_a, bundle_path)
            single_snapshot = load_snapshot(single_a, single.context_id)
            bundle_snapshot = load_snapshot(bundle_a, bundle.context_id)
            self.assertIsNotNone(single_snapshot)
            self.assertIsNotNone(bundle_snapshot)
            assert single_snapshot is not None and bundle_snapshot is not None
            self.assertEqual(bundle_snapshot.files, single_snapshot.files)
            for rel_path in ("a.py", "new.py"):
                self.assertEqual(
                    (bundle_a / rel_path).read_bytes(), (single_a / rel_path).read_bytes()
                )
            self.assertFalse((bundle_a / "deleted.py").exists())

    def test_diff_id_depends_on_base_and_deletions(self) -> None:
        files = [("app/a.py", "new\n")]
        diff_id = compute_diff_id("base456", files, frozenset({"old.py"}))

        self.assertNotEqual(
            diff_id, compute_diff_id("other", files, frozenset({"old.py"}))
        )
        self.assertNotEqual(
            diff_id, compute_diff_id("base456", files, frozenset({"other.py"}))
        )

    def test_diff_id_stable_for_same_operations(self) -> None:
        files = [("app/a.py", "new\n")]

        first = compute_diff_id("base456", files, frozenset({"b.py", "a.py"}))
        second = compute_diff_id("base456", files, frozenset({"a.py", "b.py"}))

        self.assertEqual(first, second)
        self.assertEqual(len(first), 12)


class DiffSyncTest(unittest.TestCase):
    """Проверки применения diff и слияния snapshot."""

    def test_diff_sync_leaves_unmentioned_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            keep = base_dir / "keep.py"
            keep.write_text("local\n", encoding="utf-8")
            snapshot = Snapshot("base456", {"keep.py": sha256_text("base\n")}, {})
            parsed = parse_context(
                render_diff(ProjectSnapshot(root_name="proj", tree=(), files=()))
            )

            report, _ = sync_project(parsed, base_dir, empty_mask_map(base_dir), snapshot)

            self.assertEqual(keep.read_text(encoding="utf-8"), "local\n")
            self.assertEqual(report.created, [])
            self.assertEqual(report.updated, [])
            self.assertEqual(report.deleted, [])
            self.assertEqual(report.snapshot_files, snapshot.files)

    def test_diff_sync_applies_explicit_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            target = base_dir / "old.py"
            target.write_text("old\n", encoding="utf-8")
            snapshot = Snapshot("base456", {"old.py": sha256_text("old\n")}, {})
            parsed = parse_context(
                render_diff(
                    ProjectSnapshot(root_name="proj", tree=(), files=()),
                    frozenset({"old.py"}),
                )
            )

            report, _ = sync_project(parsed, base_dir, empty_mask_map(base_dir), snapshot)

            self.assertFalse(target.exists())
            self.assertEqual(report.deleted, ["old.py"])
            self.assertEqual(report.snapshot_files, {})

    def test_diff_sync_deletion_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            target = base_dir / "old.py"
            target.write_text("local\n", encoding="utf-8")
            snapshot = Snapshot("base456", {"old.py": sha256_text("old\n")}, {})
            parsed = parse_context(
                render_diff(
                    ProjectSnapshot(root_name="proj", tree=(), files=()),
                    frozenset({"old.py"}),
                )
            )

            report, _ = sync_project(parsed, base_dir, empty_mask_map(base_dir), snapshot)

            self.assertEqual(target.read_text(encoding="utf-8"), "local\n")
            self.assertEqual(
                report.conflicts, [("old.py", "удалён на Б, изменён на А")]
            )
            self.assertEqual(report.snapshot_files, {})

    def test_diff_sync_merges_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            (base_dir / "app").mkdir()
            (base_dir / "app/a.py").write_text("old\n", encoding="utf-8")
            (base_dir / "keep.py").write_text("keep\n", encoding="utf-8")
            (base_dir / "old.py").write_text("old\n", encoding="utf-8")
            snapshot = Snapshot(
                "base456",
                {
                    "app/a.py": sha256_text("old\n"),
                    "keep.py": sha256_text("keep\n"),
                    "old.py": sha256_text("old\n"),
                },
                {},
            )
            parsed = parse_context(
                render_diff(single_file_snapshot(text="new\n"), frozenset({"old.py"}))
            )

            report, _ = sync_project(parsed, base_dir, empty_mask_map(base_dir), snapshot)

            self.assertEqual(report.snapshot_files["keep.py"], sha256_text("keep\n"))
            self.assertEqual(report.snapshot_files["app/a.py"], sha256_text("new\n"))
            self.assertNotIn("old.py", report.snapshot_files)
            self.assertEqual((base_dir / "keep.py").read_text(encoding="utf-8"), "keep\n")

    def test_sequential_cumulative_diff_is_noop_for_applied_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            (base_dir / "app").mkdir()
            (base_dir / "app/a.py").write_text("old\n", encoding="utf-8")
            snapshot = Snapshot("base456", {"app/a.py": sha256_text("old\n")}, {})
            parsed = parse_context(render_diff(single_file_snapshot(text="new\n")))
            mask_map = empty_mask_map(base_dir)

            first, _ = sync_project(parsed, base_dir, mask_map, snapshot)
            merged = Snapshot("base456", first.snapshot_files, {})
            second, _ = sync_project(parsed, base_dir, mask_map, merged)

            self.assertEqual(first.updated, ["app/a.py"])
            self.assertEqual(second.created, [])
            self.assertEqual(second.updated, [])
            self.assertEqual(second.deleted, [])
            self.assertEqual(second.conflicts, [])
            self.assertEqual(second.unchanged, 1)

    def test_diff_force_without_snapshot_does_not_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            (base_dir / "app").mkdir()
            (base_dir / "app/a.py").write_text("old\n", encoding="utf-8")
            (base_dir / "old.py").write_text("old\n", encoding="utf-8")
            parsed = parse_context(
                render_diff(single_file_snapshot(text="new\n"), frozenset({"old.py"}))
            )

            report, _ = sync_project(parsed, base_dir, empty_mask_map(base_dir), None)

            self.assertEqual(report.updated, ["app/a.py"])
            self.assertEqual(report.deleted, [])
            self.assertEqual((base_dir / "app/a.py").read_text(encoding="utf-8"), "new\n")
            self.assertTrue((base_dir / "old.py").exists())

    def test_diff_unsafe_deleted_path_prevents_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            (base_dir / "app").mkdir()
            target = base_dir / "app/a.py"
            target.write_text("old\n", encoding="utf-8")
            snapshot = Snapshot(
                "base456",
                {"app/a.py": sha256_text("old\n"), "../outside.py": sha256_text("x\n")},
                {},
            )
            parsed = parse_context(
                render_diff(
                    single_file_snapshot(text="new\n"), frozenset({"../outside.py"})
                )
            )

            with self.assertRaises(UnsafePathError):
                sync_project(parsed, base_dir, empty_mask_map(base_dir), snapshot)

            self.assertEqual(target.read_text(encoding="utf-8"), "old\n")


if __name__ == "__main__":
    unittest.main()
