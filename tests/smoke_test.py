"""
Смоук-тест 1.0.0: настройки, белый список, стабильность плейсхолдеров,
обратимость, остановка на кодировке, утечки маскирования, маскирование ФИО.

Глобальный конфиг пользователя изолирован через REPOPORT_CONFIG_DIR.

Запуск: python tests/smoke_test.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME, PROJECT_NAME
from repoport.cli import _configure_utf8_output, main
from repoport.context.parser import ContextFormatError, parse_context
from repoport.context.parts import load_context_source
from repoport.masking import MaskMap, compile_term_rules, compile_url_ignore, mask_text, unmask_text
from repoport.project.config import (
    DEFAULT_OUTPUT_FILE_NAME,
    GLOBAL_CONFIG_DIR_ENV,
    get_global_config_path,
    get_mask_map_path,
    get_project_config_path,
    read_default_text,
)
from repoport.transfer.state import sha256_text

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    """Фиксирует результат проверки."""
    if condition:
        print(f"  ok   {message}")
    else:
        print(f"  FAIL {message}")
        FAILURES.append(message)


def make_project(root: Path) -> None:
    """Создаёт тестовый проект с секретами разных типов."""
    (root / "app").mkdir(parents=True)

    (root / "app" / "settings.py").write_text(
        'DB_URL = "postgresql://svc:hunter2@db.internal.corp:5432/main"\n'
        'ADMIN_EMAIL = "ivanov@corp.local"\n'
        'password = "s3cr3t-value"\n'
        'GITLAB_TOKEN = "glpat-ABCDEFGHIJKLMNOPQRST"\n'
        'OTHER_URL = "https://wiki.internal.corp/page"\n'
        'ROUTER_RULE = "Host(`cs-1.api.internal.corp`, `cs-2.api.internal.corp`)"\n'
        "# ProjectX и projectx в разном регистре\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        "Проект ProjectX работает с https://wiki.internal.corp/page\n",
        encoding="utf-8",
    )

    (root / "app" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    (root / "app" / "photo.jpeg").write_bytes(b"\xff\xd8\xff\xe0")
    (root / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (root / ".env.prod").write_text("DB_PASSWORD=prod-secret\n", encoding="utf-8")
    (root / "app" / "generated").mkdir()
    (root / "app" / "generated" / "big.py").write_text("X = 1\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "about.md").write_text("Сделано в AcmeCorp\n", encoding="utf-8")


def configure_project(root: Path) -> None:
    """Правит созданный init конфиг проекта и промпт."""
    config_path = get_project_config_path(root)
    text = config_path.read_text(encoding="utf-8")
    text = text.replace("terms = []", 'terms = ["~ProjectX"]')
    text = text.replace("hosts = []", 'hosts = ["*.internal.corp"]')
    text = text.replace('"poetry.lock",', '"poetry.lock", "app/generated",')
    config_path.write_text(text, encoding="utf-8")
    (root / CONFIG_DIR_NAME / "prompt.md").write_text("ТЕСТОВЫЙ ПРОМПТ\n", encoding="utf-8")


def configure_global() -> None:
    """Добавляет термин в глобальный конфиг."""
    path = get_global_config_path()
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace('terms = []', 'terms = ["~AcmeCorp", "OldTerm"]'), encoding="utf-8")


def find_outputs(base: Path) -> list[Path]:
    """Возвращает сгенерированный контекст проекта (список из 0 или 1 файла)."""
    path = base / CONFIG_DIR_NAME / DEFAULT_OUTPUT_FILE_NAME
    return [path] if path.exists() else []


def without_meta(text: str) -> str:
    """Отрезает первую (служебную) строку с датой и временем генерации."""
    return text.split("\n", 1)[1]


def latest_output(base: Path) -> Path:
    """Возвращает последний сгенерированный контекст."""
    outputs = find_outputs(base)
    if not outputs:
        raise AssertionError("контекст не найден")
    return outputs[-1]


def run(base: Path) -> int:
    """Запускает команду md для тестового проекта."""
    return main(["md", "--base", str(base)])


#: Строки, в которых значение после «→» обязано исчезнуть из текста.
MUST_MASK: tuple[tuple[str, str], ...] = (
    ("DB_PASSWORD=SuperSecret123", "SuperSecret123"),
    ('SECRET_KEY = "django-insecure-abc123"', "django-insecure-abc123"),
    ('KAFKA_SASL_PASSWORD: "kpass"', "kpass"),
    ('{"password": "p@ss w0rd"}', "p@ss w0rd"),
    ("export AWS_SECRET_ACCESS_KEY=abc/def+ghi", "abc/def+ghi"),
    ("jwt = eyJhbGciOiJI.eyJzdWIiOjE.abc123-SIGtail", "SIGtail"),
    ('headers = {"Authorization": "Bearer abc.def.ghi123"}', "ghi123"),
    ('{"PRIVATE-TOKEN": "oldstyle12345"}', "oldstyle12345"),
    ("requirepass foobared", "foobared"),
    ('conn = "Server=x;Password=abc123;User=u"', "abc123"),
    ('write_text("DB_PASSWORD=prod-secret\\n")', "prod-secret"),
    ("DB_PASSWORD=crlf-secret\r\nOTHER=1\r\n", "crlf-secret"),
    ("redis:\r\n  password: yaml-crlf\r\n", "yaml-crlf"),
    ("    environment:\n      - KAFKA_PASSWORD=compose-secret\n", "compose-secret"),
    ("DB_PASSWORD=abc.def", "abc.def"),
)

#: Строки, которые маскирование не должно трогать.
MUST_KEEP: tuple[str, ...] = (
    "def login(user: str, password: Optional[str] = None) -> str:",
    'TOKEN = os.environ["TOKEN"]',
    "password_hash = make_hash(password)",
    "token_count = 5",
    'data = {"token": token, "password": self.password}',
    "PASSWORD=${DB_PASSWORD}",
    'headers = {"Authorization": f"Bearer {token}"}',
    'url = f"https://{host}/api"',
    "x = s.getAttributeValueXYZ()",
    # Строки из реального проекта (CRLF): значение не должно браться
    # с соседней строки, а аргумент функции — считаться строкой .env.
    '    if role.auth_kind == "sasl":\r\n        if not role.sasl_username:\r\n',
    "        if not role.sasl_password:\r\n            raise ValueError(\r\n",
    '        sasl_password=role_secrets.get("sasl_password"),\r\n',
    '        sasl_password=_get_first_non_empty_str(raw_target, "sasl.password", "sasl_password"),\r\n',
    'match kind:\n    case "password": return None\n',
    "requirepass = settings.requirepass\n",
    "token = config.SECRET_KEY",
    "SECRET_KEY = secret_key",
    'headers = {"PRIVATE-TOKEN": self._token}',
    'url = f"http://127.0.0.1:{args.port}"',
    'token = "path={self._root_path"',
)


def check_leaks_and_false_positives() -> None:
    """Проверяет, что секреты маскируются, а обычный код остаётся нетронутым."""
    mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")

    for line, secret in MUST_MASK:
        masked, _ = mask_text(line, mask_map)
        check(secret not in masked, f"замаскировано: {line}")
        check(unmask_text(masked, mask_map) == line, f"восстановлено: {line}")

    for line in MUST_KEEP:
        masked, _ = mask_text(line, mask_map)
        check(masked == line, f"не тронуто: {line}")

    url_text = 'см. `https://host/a`, или https://host/a. "https://host/a\\n"'
    masked, _ = mask_text(url_text, mask_map)
    check(
        masked.count(mask_map.placeholder_for("URL", "https://host/a")) == 3,
        "один URL — один плейсхолдер, без хвостов `,.\\n",
    )

    masked, _ = mask_text("DB_PASSWORD=crlf-secret\r\n", mask_map)
    check(
        masked == f"DB_PASSWORD={mask_map.placeholder_for('SECRET', 'crlf-secret')}\r\n",
        "значение в CRLF-файле маскируется без \\r",
    )

    masked, _ = mask_text('write_text("DB_PASSWORD=prod-secret\\n")', mask_map)
    check(
        mask_map.placeholder_for("SECRET", "prod-secret") in masked,
        "значение без кавычек не захватывает литерал \\n",
    )

    text = 'см. https://stack.example/r100 и http://localhost:8080/api/heartbeat, а также https://secret.internal/x'
    masked, _ = mask_text(
        text,
        mask_map,
        url_ignore=compile_url_ignore(["*.example", "localhost"]),
    )
    check(
        "https://stack.example/r100" in masked
        and "http://localhost:8080/api/heartbeat" in masked,
        "URL из белого списка остаются как есть",
    )
    check(
        "secret.internal" not in masked and "__MASK_URL_" in masked,
        "URL вне белого списка заменён плейсхолдером",
    )
    check(unmask_text(masked, mask_map) == text, "белый список URL сохраняет обратимость")

    masked, _ = mask_text(
        'password = "Пароль"', mask_map, secret_ignore=frozenset({"Пароль"})
    )
    check(masked == 'password = "Пароль"', "secrets_ignore оставляет значение как есть")
    masked, _ = mask_text('password = "Пароль"', mask_map)
    check(masked != 'password = "Пароль"', "без secrets_ignore значение маскируется")


#: Файлы, неудобные для переноса через markdown: (путь, байты).
TRICKY_FILES: tuple[tuple[str, bytes], ...] = (
    ("app/tabs.py", b"def f():\n\treturn 1\n\n\n"),
    ("app/crlf.py", b"a = 1\r\nb = 2\r\n"),
    ("app/noeol.py", b"x = 1"),
    ("app/empty.py", b""),
    ("app/unicode.py", "\ufeff# Привет 🙂\n  \n".encode("utf-8")),
    ("config.yaml", b"key: value   \n"),
    (
        "docs/fences.md",
        "```python\nprint(1)\n```\n````\nquad\n````\n### proj/fake.py\n"
        "## File contents:\n``````\n".encode("utf-8"),
    ),
)


def check_restore_roundtrip(tmp: Path) -> None:
    """Генерирует контекст, восстанавливает проект и сравнивает файлы побайтово."""
    source = tmp / "proj"
    for rel_path, data in TRICKY_FILES:
        (source / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (source / rel_path).write_bytes(data)
    (source / "app" / "secret.py").write_text('password = "zzz-secret"\n', encoding="utf-8")
    secret_source = (source / "app" / "secret.py").read_bytes()
    (source / "app" / "urls.py").write_text('URL = "https://keep.internal/x"\n', encoding="utf-8")

    run(source)  # первый запуск создаёт настройки
    check(run(source) == 0, "контекст для восстановления создан")
    context = latest_output(source)

    dest = tmp / "restored"
    check(main(["-r", str(context), "--dest", str(dest)]) == 0, "restore завершился успешно")
    agents_path = dest / "AGENTS.md"
    check(
        agents_path.is_file() and agents_path.read_text(encoding="utf-8") == read_default_text("agents_prompt.md"),
        "при restore создан AGENTS.md с отдельным промптом для агентов",
    )
    gitignore_path = dest / ".gitignore"
    check(
        gitignore_path.is_file()
        and gitignore_path.read_text(encoding="utf-8") == read_default_text("gitignore.txt"),
        "при restore создан .gitignore с типовыми записями",
    )
    for rel_path, data in TRICKY_FILES:
        restored = dest / rel_path
        check(restored.exists() and restored.read_bytes() == data, f"побайтово совпадает: {rel_path}")

    secret_text = (dest / "app" / "secret.py").read_text(encoding="utf-8")
    check(
        "zzz-secret" not in secret_text and "__MASK_SECRET_" in secret_text,
        "секрет восстановлен плейсхолдером",
    )
    map_path = dest / CONFIG_DIR_NAME / "mask_map.json"
    check(
        sorted(path.name for path in (dest / CONFIG_DIR_NAME).iterdir())
        == ["mask_map.json", "pending.json", "restore.json"],
        "в служебной папке только шаблон карты и сведения о восстановлении",
    )
    template = json.loads(map_path.read_text(encoding="utf-8"))["entries"]
    secret_placeholder = re.search(r"__MASK_SECRET_\d+__", secret_text).group(0)
    url_placeholder = re.search(
        r"__MASK_URL_\d+__", (dest / "app" / "urls.py").read_text(encoding="utf-8")
    ).group(0)
    check(
        template.get(secret_placeholder) == "" and template.get(url_placeholder) == "",
        "в шаблоне плейсхолдеры с пустыми значениями",
    )

    run(dest)  # init на восстановленном проекте
    check(run(dest) == 0, "генерация на восстановленном проекте успешна")
    after_md = json.loads(map_path.read_text(encoding="utf-8"))["entries"]
    check(secret_placeholder in after_md, "очистка не удалила незаполненную запись")

    check(main(["-r", str(context), "--dest", str(dest)]) == 1, "непустая папка без --force — отказ")
    check(
        main(["-r", str(context), "--dest", str(dest), "--force"]) == 0,
        "с --force перезапись разрешена",
    )

    filled = json.loads(map_path.read_text(encoding="utf-8"))
    filled["entries"][secret_placeholder] = "zzz-secret"
    map_path.write_text(json.dumps(filled, ensure_ascii=False, indent=2), encoding="utf-8")
    check(main(["-a", str(dest)]) == 0, "-a завершился успешно")
    check(
        (dest / "app" / "secret.py").read_bytes() == secret_source,
        "заполненный плейсхолдер заменён, файл совпадает с исходным",
    )
    check(
        url_placeholder in (dest / "app" / "urls.py").read_text(encoding="utf-8"),
        "незаполненный плейсхолдер остался на месте",
    )
    for rel_path, data in TRICKY_FILES:
        check((dest / rel_path).read_bytes() == data, f"-a не изменил: {rel_path}")
    before_second = (dest / "app" / "secret.py").read_bytes()
    check(main(["-a", str(dest)]) == 0, "повторный -a безопасен")
    check((dest / "app" / "secret.py").read_bytes() == before_second, "повторный -a ничего не меняет")
    check(
        agents_path.read_text(encoding="utf-8") == read_default_text("agents_prompt.md"),
        "-a не изменил примеры плейсхолдеров в AGENTS.md",
    )

    agents_path.write_text("# Custom agents\n", encoding="utf-8")
    gitignore_path.write_text("# Custom gitignore\n", encoding="utf-8")
    check(
        main(["-r", str(context), "--dest", str(dest), "--force"]) == 0,
        "повторный restore с --force завершился успешно",
    )
    check(
        agents_path.read_text(encoding="utf-8") == "# Custom agents\n",
        "существующий AGENTS.md не перезаписан",
    )
    check(
        gitignore_path.read_text(encoding="utf-8") == "# Custom gitignore\n",
        "существующий .gitignore не перезаписан",
    )

    map_path.write_text('{"format_version": 1, "entries": {"__MASK_URL_01__": "C:\\x"}}', encoding="utf-8")
    check(main(["-a", str(dest)]) == 1, "битый JSON в карте — понятная ошибка")

    evil = tmp / "evil.md"
    evil.write_text(
        "## Project tree proj:\n\n```text\n└── x.py\n```\n\n## File contents:\n\n"
        "### proj/../escaped.py\n\n```python\nboom\n```\n",
        encoding="utf-8",
    )
    check(
        main(["-r", str(evil), "--dest", str(tmp / "evil_dest")]) == 1,
        "путь с .. отвергнут",
    )
    check(not (tmp / "escaped.py").exists(), "файл за пределами папки не записан")

    legacy = parse_context(
        "ПРОМПТ\n\n## Древо проекта p:\n\n```text\n└── a.py\n```\n\n"
        "## Содержимое файлов:\n\n### p/a.py\n\n```python\nx = 1\n```\n"
    )
    check(legacy.files[0].text == "x = 1\n", "контекст формата 1.0.0 читается")


def edit(path: Path, old: str, new: str) -> None:
    """Заменяет фрагмент текста в файле (для имитации правок)."""
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} нет в {path}"
    path.write_text(text.replace(old, new), encoding="utf-8")


def check_sync_cycle(tmp: Path) -> None:
    """Полный цикл: выгрузка на А → правки на Б → применение на А."""
    machine_a = tmp / "A" / "proj"
    files = {
        "app/settings.py": 'DB_URL = "postgresql://svc:hunter2@db.corp.local:5432/main"\n'
        'password = "real-secret"\nTIMEOUT = 5\n',
        "app/legacy.py": "def old():\n    return 1\n",
        "app/keep.py": "KEEP = True\n",
        "app/conflict.py": "VALUE = 1\n",
        "app/a_only.py": "A_ONLY = 1\n",
        "app/del_conflict.py": "DEL = 1\n",
        "docs/README.md": "Пример: __MASK_URL_01__ — так выглядит плейсхолдер.\n",
        "data/table.foo": "custom format\n",
    }
    for rel_path, text in files.items():
        (machine_a / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (machine_a / rel_path).write_text(text, encoding="utf-8")

    run(machine_a)  # init
    edit(get_project_config_path(machine_a), '".py", ".pyi"', '".py", ".pyi", ".foo"')
    check(run(machine_a) == 0, "А: выгрузка создана")
    ctx1 = latest_output(machine_a)
    ctx1_text = ctx1.read_text(encoding="utf-8")
    context_id = re.search(rf"<!-- {PROJECT_NAME}: .*?id=(\w+) -->", ctx1_text).group(1)
    check((machine_a / CONFIG_DIR_NAME / "snapshots" / f"{context_id}.json").exists(), "А: снимок сохранён")
    check("__MASK_LITERAL_" in ctx1_text, "А: пример плейсхолдера в документации экранирован")

    machine_b = tmp / "B" / "proj"
    check(main(["-r", str(ctx1), "--dest", str(machine_b)]) == 0, "Б: проект восстановлен")
    restore_state = json.loads(
        (machine_b / CONFIG_DIR_NAME / "restore.json").read_text(encoding="utf-8")
    )
    expected_hashes = {
        file.rel_path: sha256_text(file.text) for file in parse_context(ctx1_text).files
    }
    check(restore_state.get("hashes") == expected_hashes, "Б: baseline-хеши сохранены сразу после -r")
    edit(machine_b / "app/settings.py", "TIMEOUT = 5", 'TIMEOUT = 30\nAPI_URL = "https://api.from-b.example/v2"')
    (machine_b / "app/legacy.py").unlink()
    (machine_b / "app/del_conflict.py").unlink()
    (machine_b / "app/new.py").write_text("def new():\n    return 2\n", encoding="utf-8")
    edit(machine_b / "app/conflict.py", "VALUE = 1", "VALUE = 2  # Б")
    edit(machine_b / "app/keep.py", "KEEP = True", "KEEP = False")
    edit(machine_b / "app/keep.py", "KEEP = False", "KEEP = True")
    run(machine_b)  # init на Б: конфиг Б по умолчанию не знает про .foo
    edit(get_project_config_path(machine_b), "enabled = false", "enabled = true")
    check(run(machine_b) == 0, "Б: новый контекст создан")
    ctx2 = latest_output(machine_b)
    ctx2_text = ctx2.read_text(encoding="utf-8")
    check(f"base={context_id}" in ctx2_text, "Б: контекст ссылается на выгрузку А")
    check("mode=diff" in ctx2_text.split("\n", 1)[0], "Б: восстановленный проект создаёт diff")
    check("### proj/data/table.foo" not in ctx2_text, "Б: неизменённый файл вне белого списка не попал в diff")
    check("data/table.foo" not in ctx2_text, "Б: неизменённый файл отсутствует и в дереве diff")
    check("### proj/app/keep.py" not in ctx2_text and "keep.py" not in ctx2_text, "Б: возврат файла к baseline исключает его из diff")
    check("app/legacy.py" in ctx2_text and "app/del_conflict.py" in ctx2_text, "Б: удаления перечислены явно")
    check("api.from-b.example" not in ctx2_text, "Б: новое значение тоже замаскировано")

    edit(machine_a / "app/conflict.py", "VALUE = 1", "VALUE = 3  # А")
    edit(machine_a / "app/a_only.py", "A_ONLY = 1", "A_ONLY = 2")
    edit(machine_a / "app/del_conflict.py", "DEL = 1", "DEL = 2")
    edit(machine_a / "app/a_only.py", "A_ONLY = 2", 'A_ONLY = 2\nA_URL = "https://a-later.example"')
    check(run(machine_a) == 0, "А: ещё одна выгрузка после первой (номера на А растут)")

    check(main(["-s", str(ctx2), "--dest", str(machine_a)]) == 0, "А: -s завершился успешно")
    settings = (machine_a / "app/settings.py").read_text(encoding="utf-8")
    check("TIMEOUT = 30" in settings, "изменение с Б применено")
    check("hunter2" in settings and "real-secret" in settings, "настоящие значения на месте")
    check("a-later.example" not in settings, "номер с Б не спутан с номером, выданным на А позже")
    new_placeholder = re.search(r'API_URL = "(__MASK_URL_\d+__)"', settings)
    check(new_placeholder is not None, "новое значение с Б — новый плейсхолдер А")
    check(not (machine_a / "app/legacy.py").exists(), "удалённый на Б файл удалён")
    check((machine_a / "app/new.py").exists(), "созданный на Б файл создан")
    check((machine_a / "app/keep.py").read_text(encoding="utf-8") == "KEEP = True\n", "неизменённый файл цел")
    check((machine_a / "data/table.foo").exists(), "файл вне белого списка Б не удалён")
    check("VALUE = 3  # А" in (machine_a / "app/conflict.py").read_text(encoding="utf-8"), "конфликт: версия А цела")
    conflict_copies = list((machine_a / CONFIG_DIR_NAME / "conflicts").rglob("conflict.py"))
    check(
        len(conflict_copies) == 1 and "VALUE = 2  # Б" in conflict_copies[0].read_text(encoding="utf-8"),
        "конфликт: версия Б сохранена отдельно",
    )
    check((machine_a / "app/del_conflict.py").exists(), "удалён на Б, изменён на А — не удалён")
    check("A_ONLY = 2" in (machine_a / "app/a_only.py").read_text(encoding="utf-8"), "правка только на А сохранена")
    check(
        (machine_a / "docs/README.md").read_text(encoding="utf-8") == files["docs/README.md"],
        "пример плейсхолдера в документации не тронут",
    )

    map_path = get_mask_map_path(machine_a)
    data = json.loads(map_path.read_text(encoding="utf-8"))
    data["entries"][new_placeholder.group(1)] = "https://api.from-b.example/v2"
    map_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    check(main(["-a", str(machine_a)]) == 0, "А: -a после заполнения")
    check(
        'API_URL = "https://api.from-b.example/v2"' in (machine_a / "app/settings.py").read_text(encoding="utf-8"),
        "новое значение подставлено",
    )
    check(
        (machine_a / "docs/README.md").read_text(encoding="utf-8") == files["docs/README.md"],
        "-a не заменил пример в документации",
    )

    check(main(["-s", str(ctx2), "--dest", str(machine_a)]) == 1, "повторное применение без --force — отказ")
    check(main(["-s", str(ctx1), "--dest", str(machine_a)]) == 1, "контекст без base без --force — отказ")

    edit(
        machine_b / "app/settings.py",
        "TIMEOUT = 30",
        'TIMEOUT = 60\nSECOND_URL = "https://second.from-b.example"',
    )
    check(run(machine_b) == 0, "Б: второй diff создан в той же рабочей копии")
    ctx3 = latest_output(machine_b)
    ctx3_text = ctx3.read_text(encoding="utf-8")
    check(f"base={context_id}" in ctx3_text, "Б: второй diff сохраняет исходный base")
    check("### proj/app/new.py" in ctx3_text, "Б: второй diff сохраняет новый файл из первого набора операций")
    check("### proj/app/conflict.py" in ctx3_text, "Б: второй diff сохраняет изменение конфликтного файла")
    check("app/legacy.py" in ctx3_text and "app/del_conflict.py" in ctx3_text, "Б: второй diff сохраняет явные удаления")
    check(main(["-s", str(ctx3), "--dest", str(machine_a)]) == 0, "А: второй diff применён")
    settings = (machine_a / "app/settings.py").read_text(encoding="utf-8")
    check("TIMEOUT = 60" in settings, "второй diff применён к актуальному снимку")
    check(
        'API_URL = "https://api.from-b.example/v2"' in settings,
        "подстановка нового значения не создаёт конфликт во втором diff",
    )
    second_placeholder = re.search(r'SECOND_URL = "(__MASK_URL_\d+__)"', settings)
    check(second_placeholder is not None, "второе новое значение получило отдельный плейсхолдер")
    data = json.loads(map_path.read_text(encoding="utf-8"))
    data["entries"][second_placeholder.group(1)] = "https://second.from-b.example"
    map_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    check(main(["-a", str(machine_a)]) == 0, "А: -a после второго diff")
    settings = (machine_a / "app/settings.py").read_text(encoding="utf-8")
    check('SECOND_URL = "https://second.from-b.example"' in settings, "второе новое значение подставлено")
    check(
        'API_URL = "https://api.from-b.example/v2"' in settings,
        "первое новое значение не перезаписано вторым",
    )
    check(
        "VALUE = 3  # А" in (machine_a / "app/conflict.py").read_text(encoding="utf-8"),
        "ручное разрешение конфликта сохраняется при неизменном файле на Б",
    )


def check_empty_diff_cycle(tmp: Path) -> None:
    """Пустой diff на Б и его применение как no-op на А."""
    machine_a = tmp / "EA" / "proj"
    machine_b = tmp / "EB" / "proj"
    machine_a.mkdir(parents=True)
    (machine_a / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (machine_a / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

    run(machine_a)
    check(run(machine_a) == 0, "Пустой diff: исходная выгрузка создана")
    ctx1 = latest_output(machine_a)
    check(main(["-r", str(ctx1), "--dest", str(machine_b)]) == 0, "Пустой diff: проект восстановлен")
    run(machine_b)
    check(run(machine_b) == 0, "Пустой diff: генерация на Б успешна")

    empty_context = latest_output(machine_b)
    parsed = parse_context(empty_context.read_text(encoding="utf-8"))
    check(parsed.is_diff, "Пустой diff: режим diff записан в meta")
    check(not parsed.files and not parsed.deleted_files, "Пустой diff: нет файловых операций и удалений")
    check(not parsed.tree_files, "Пустой diff: дерево пустое")

    (machine_a / "local.py").write_text("LOCAL = True\n", encoding="utf-8")
    before = (machine_a / "app.py").read_bytes()
    check(main(["-s", str(empty_context), "--dest", str(machine_a)]) == 0, "Пустой diff: no-op sync успешен")
    check((machine_a / "app.py").read_bytes() == before, "Пустой diff: содержимое файла не изменено")
    check((machine_a / "local.py").exists(), "Пустой diff: неупомянутый файл сохранён")
    check(main(["-s", str(empty_context), "--dest", str(machine_a)]) == 1, "Пустой diff: повторный ID отклонён")


def check_unmasked_sync_cycle(tmp: Path) -> None:
    """Последовательные diff восстановленного проекта без нового маскирования."""
    machine_a = tmp / "UA" / "proj"
    machine_b = tmp / "UB" / "proj"
    (machine_a / "app").mkdir(parents=True)
    (machine_a / "app" / "settings.py").write_text(
        'password = "real-secret"\nTIMEOUT = 5\n',
        encoding="utf-8",
    )

    run(machine_a)
    check(run(machine_a) == 0, "Без маскирования Б: исходная выгрузка создана")
    ctx1 = latest_output(machine_a)
    context_id = re.search(rf"<!-- {PROJECT_NAME}: .*?id=(\w+) -->", ctx1.read_text(encoding="utf-8")).group(1)

    check(main(["-r", str(ctx1), "--dest", str(machine_b)]) == 0, "Без маскирования Б: проект восстановлен")
    baseline_settings = (machine_b / "app" / "settings.py").read_text(encoding="utf-8")
    run(machine_b)
    config_text = get_project_config_path(machine_b).read_text(encoding="utf-8")
    check("enabled = false" in config_text, "восстановленный конфиг отключает маскирование")

    edit(
        machine_b / "app" / "settings.py",
        "TIMEOUT = 5",
        'TIMEOUT = 10\nAPI_URL = "https://plain.from-b.example"\nNEW_SECRET = "plain-secret"',
    )
    (machine_b / "app" / "temporary.py").write_text("TEMPORARY = True\n", encoding="utf-8")
    check(run(machine_b) == 0, "Без маскирования Б: первый diff создан")
    ctx2 = latest_output(machine_b)
    ctx2_text = ctx2.read_text(encoding="utf-8")
    check("https://plain.from-b.example" in ctx2_text, "новый URL не маскируется на Б")
    check('NEW_SECRET = "plain-secret"' in ctx2_text, "новый секрет не маскируется на Б")
    check("real-secret" not in ctx2_text, "исходный секрет остаётся плейсхолдером")

    check(main(["-s", str(ctx2), "--dest", str(machine_a)]) == 0, "Без маскирования Б: первый diff применён")
    settings = (machine_a / "app" / "settings.py").read_text(encoding="utf-8")
    check('password = "real-secret"' in settings, "исходный секрет восстановлен на А")
    check('API_URL = "https://plain.from-b.example"' in settings, "новый URL применён без -a")
    check('NEW_SECRET = "plain-secret"' in settings, "новый секрет применён без -a")
    check((machine_a / "app" / "temporary.py").exists(), "созданный на Б файл передан на А")
    check(not (machine_a / CONFIG_DIR_NAME / "pending.json").exists(), "новые значения не требуют -a")

    edit(machine_b / "app" / "settings.py", "TIMEOUT = 10", "TIMEOUT = 20")
    check(run(machine_b) == 0, "Без маскирования Б: второй diff создан")
    ctx3 = latest_output(machine_b)
    check(f"base={context_id}" in ctx3.read_text(encoding="utf-8"), "второй diff сохраняет base")
    check(main(["-s", str(ctx3), "--dest", str(machine_a)]) == 0, "Без маскирования Б: второй diff применён")
    settings = (machine_a / "app" / "settings.py").read_text(encoding="utf-8")
    check("TIMEOUT = 20" in settings, "второй незамаскированный diff обновил файл")
    check('API_URL = "https://plain.from-b.example"' in settings, "значение сохранилось во втором diff")

    (machine_b / "app" / "settings.py").write_text(baseline_settings, encoding="utf-8")
    (machine_b / "app" / "temporary.py").unlink()
    check(run(machine_b) == 0, "Без маскирования Б: diff с обратными операциями создан")
    edit(machine_b / "app" / "settings.py", "TIMEOUT = 5", "TIMEOUT = 5\nAFTER_SKIP = True")
    check(run(machine_b) == 0, "Без маскирования Б: следующий diff после обратных операций создан")
    ctx5 = latest_output(machine_b)
    ctx5_text = ctx5.read_text(encoding="utf-8")
    check("### proj/app/settings.py" in ctx5_text, "возврат baseline-содержимого сохраняется в diff")
    check("app/temporary.py" in ctx5_text, "удаление ранее созданного файла сохраняется в diff")
    check(main(["-s", str(ctx5), "--dest", str(machine_a)]) == 0, "А: промежуточный diff пропущен")
    settings = (machine_a / "app" / "settings.py").read_text(encoding="utf-8")
    check("TIMEOUT = 5\nAFTER_SKIP = True" in settings, "последний diff применил возврат и новую правку")
    check('password = "real-secret"' in settings, "исходный секрет сохранён после пропуска diff")
    check("API_URL" not in settings, "прежнее изменение отменено после пропуска diff")
    check(not (machine_a / "app" / "temporary.py").exists(), "ранее созданный файл удалён после пропуска diff")


def configure_partitioning(base: Path, max_chars: int) -> None:
    """Включает комплектный вывод во временном проекте."""
    path = get_project_config_path(base)
    text = path.read_text(encoding="utf-8")
    text = text.replace("split = false", "split = true")
    text = text.replace("max_chars = 100000", f"max_chars = {max_chars}")
    path.write_text(text, encoding="utf-8")


def latest_manifest(base: Path) -> Path:
    """Возвращает manifest текущего комплекта проекта."""
    return base / CONFIG_DIR_NAME / "context" / "manifest.json"


def extract_file_section(text: str, rel_path: str) -> tuple[str, str]:
    """Удаляет секцию из части и возвращает остаток и саму секцию."""
    start = text.index(f"### proj/{rel_path}\n")
    next_header = text.find("\n### ", start + 1)
    end = len(text) if next_header < 0 else next_header + 1
    return text[:start] + text[end:], text[start:end]


def check_partitioned_sync_cycle(tmp: Path) -> None:
    """Полный и накопительный комплектный цикл А → Б → А."""
    machine_a = tmp / "PartsA" / "proj"
    files = {
        "AGENTS.md": b"# Agents\n",
        "app/changed.py": b'VALUE = "old"\nPASSWORD = "real-secret"\n',
        "app/delete.py": b"DELETE = 1\n",
        "app/reverted.py": b"REVERT = 1\n",
        "app/conflict.py": b"CONFLICT = 1\n",
        "app/keep.py": b"KEEP = 1\n",
        "app/noeol.py": b"NOEOL = 1",
        "app/crlf.py": b"A = 1\r\nB = 2\r\n",
        "docs/unicode.md": "Привет 🙂  \n".encode("utf-8"),
    }
    for rel_path, data in files.items():
        (machine_a / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (machine_a / rel_path).write_bytes(data)

    run(machine_a)
    configure_partitioning(machine_a, 500)
    (machine_a / CONFIG_DIR_NAME / "prompt.md").write_text("PARTITION PROMPT\n", encoding="utf-8")
    check(run(machine_a) == 0, "Комплект: полный А создан")
    full_manifest = latest_manifest(machine_a)
    full_payload = json.loads(full_manifest.read_text(encoding="utf-8"))
    full = load_context_source(full_manifest)
    full_id = full_payload["id"]
    check(len(full_payload["parts"]) >= 2, "Комплект: полный А разбит на несколько частей")
    check(full_payload["format_version"] == 2 and full_payload["tree"] == "tree.txt", "Комплект: manifest версии 2 ссылается на tree.txt")
    check((full_manifest.parent / "tree.txt").is_file(), "Комплект: общее дерево записано один раз")
    for index, entry in enumerate(full_payload["parts"]):
        text = (full_manifest.parent / entry["name"]).read_text(encoding="utf-8")
        parsed = parse_context(text, root_name=full_payload["root_name"], embedded_tree=False)
        check(entry["files"] == [file.rel_path for file in parsed.files], f"Комплект: manifest files части {index + 1}")
        check(not parsed.tree_files and "## Project tree" not in text, f"Комплект: дерево отсутствует в full-части {index + 1}")
        check(parsed.context_id == full_id and "parts=" not in text, f"Комплект: общий ID без parts=M в части {index + 1}")
        if index == 0:
            check("PARTITION PROMPT" in text, "Комплект: prompt находится в первой full-части")
        else:
            check("PARTITION PROMPT" not in text, f"Комплект: prompt отсутствует в full-части {index + 1}")

    machine_b = tmp / "PartsB" / "proj"
    check(main(["-r", str(full_manifest), "--dest", str(machine_b)]) == 0, "Комплект: restore Б из manifest")
    for file in full.files:
        check((machine_b / file.rel_path).read_bytes() == file.text.encode("utf-8"), f"Комплект: побайтовый restore {file.rel_path}")
    baseline_changed = (machine_b / "app/changed.py").read_bytes()
    baseline_deleted = (machine_b / "app/delete.py").read_bytes()
    baseline_reverted = (machine_b / "app/reverted.py").read_bytes()

    run(machine_b)
    configure_partitioning(machine_b, 300)
    edit(get_project_config_path(machine_b), "enabled = false", "enabled = true")
    (machine_b / CONFIG_DIR_NAME / "prompt.md").write_text("DIFF PROMPT\n", encoding="utf-8")
    edit(machine_b / "app/changed.py", 'VALUE = "old"', 'VALUE = "new"\nAPI_URL = "https://new-from-b.example"')
    (machine_b / "app/new.py").write_text("NEW = 1\n", encoding="utf-8")
    (machine_b / "app/delete.py").unlink()
    (machine_b / "app/reverted.py").write_text("TEMPORARY\n", encoding="utf-8")
    (machine_b / "app/reverted.py").write_bytes(baseline_reverted)
    edit(machine_b / "app/conflict.py", "CONFLICT = 1", "CONFLICT = 2")
    check(main(["md", "--base", str(machine_b), "--prompt", "default"]) == 0, "Комплект: changed/new/deleted/reverted diff создан")

    diff_manifest = latest_manifest(machine_b)
    diff_payload = json.loads(diff_manifest.read_text(encoding="utf-8"))
    diff_files = [path for part in diff_payload["parts"] for path in part["files"]]
    check(diff_payload["mode"] == "diff" and diff_payload["base"] == full_id, "Комплект: diff сохраняет mode и base")
    check(diff_payload["deleted"] == ["app/delete.py"], "Комплект: manifest содержит полный deleted")
    check("app/reverted.py" not in diff_files, "Комплект: невыгруженный revert исключён")
    check(len(diff_payload["parts"]) > 1, "Комплект: diff разбит на несколько частей")
    for index, entry in enumerate(diff_payload["parts"]):
        text = (diff_manifest.parent / entry["name"]).read_text(encoding="utf-8")
        parsed = parse_context(text, root_name=diff_payload["root_name"], embedded_tree=False)
        check(not parsed.tree_files and "## Project tree" not in text, f"Комплект: дерево отсутствует в diff-части {index + 1}")
        if index == 0:
            check(parsed.deleted_files == frozenset({"app/delete.py"}), "Комплект: удаления только в первой diff-части")
            check("DIFF PROMPT" in text, "Комплект: prompt находится в первой diff-части")
        else:
            check(not parsed.deleted_files and "## Deleted files:" not in text, f"Комплект: раздел удалений отсутствует в diff-части {index + 1}")
            check("DIFF PROMPT" not in text, f"Комплект: prompt отсутствует в diff-части {index + 1}")

    new_part = next(
        diff_manifest.parent / entry["name"]
        for entry in diff_payload["parts"]
        if "app/new.py" in entry["files"]
    )
    manifest_before_edit = diff_manifest.read_bytes()
    edit(new_part, "NEW = 1", "NEW = 2")
    (machine_b / "app/new.py").write_text("NEW = 2\n", encoding="utf-8")
    edited = load_context_source(diff_manifest)
    check(next(file for file in edited.files if file.rel_path == "app/new.py").text == "NEW = 2\n", "Комплект: правка содержимого не требует пересчёта manifest")
    check(diff_manifest.read_bytes() == manifest_before_edit, "Комплект: manifest после содержательной правки не изменился")

    invalid_dir = tmp / "invalid-parts"
    shutil.copytree(diff_manifest.parent, invalid_dir)
    invalid_payload = json.loads((invalid_dir / "manifest.json").read_text(encoding="utf-8"))
    source_entry = next(entry for entry in invalid_payload["parts"] if "app/changed.py" in entry["files"])
    target_entry = next(entry for entry in invalid_payload["parts"] if entry["name"] != source_entry["name"])
    source_path = invalid_dir / source_entry["name"]
    target_path = invalid_dir / target_entry["name"]
    remaining, moved_section = extract_file_section(source_path.read_text(encoding="utf-8"), "app/changed.py")
    source_path.write_text(remaining, encoding="utf-8")
    target_path.write_bytes(target_path.read_bytes() + b"\n" + moved_section.encode("utf-8"))
    try:
        load_context_source(invalid_dir / "manifest.json")
    except ContextFormatError:
        check(True, "Комплект: перемещение секции без обновления files отклонено")
    else:
        check(False, "Комплект: перемещение секции без обновления files отклонено")

    edit(machine_a / "app/conflict.py", "CONFLICT = 1", "CONFLICT = 3")
    check(main(["-s", str(diff_manifest), "--dest", str(machine_a)]) == 0, "Комплект: первый diff применён на А")
    changed_a = (machine_a / "app/changed.py").read_text(encoding="utf-8")
    check('VALUE = "new"' in changed_a and "real-secret" in changed_a, "Комплект: изменение и исходный секрет применены")
    check((machine_a / "app/new.py").read_text(encoding="utf-8") == "NEW = 2\n", "Комплект: отредактированная секция применена")
    check(not (machine_a / "app/delete.py").exists(), "Комплект: удаление применено")
    check((machine_a / "app/reverted.py").read_bytes() == files["app/reverted.py"], "Комплект: reverted-файл не изменён")
    check("CONFLICT = 3" in (machine_a / "app/conflict.py").read_text(encoding="utf-8"), "Комплект: локальная конфликтная правка сохранена")
    conflict_copies = list((machine_a / CONFIG_DIR_NAME / "conflicts" / diff_payload["id"]).rglob("conflict.py"))
    check(len(conflict_copies) == 1, "Комплект: версия конфликта сохранена")
    check(main(["-s", str(diff_manifest), "--dest", str(machine_a)]) == 1, "Комплект: повторный общий ID отклонён")

    new_placeholder = re.search(r'API_URL = "(__MASK_URL_\d+__)"', changed_a)
    check(new_placeholder is not None, "Комплект: новое значение получило плейсхолдер А")
    pending = json.loads((machine_a / CONFIG_DIR_NAME / "pending.json").read_text(encoding="utf-8"))
    synced = json.loads((machine_a / CONFIG_DIR_NAME / "synced.json").read_text(encoding="utf-8"))
    check(new_placeholder.group(1) in pending["placeholders"], "Комплект: новый плейсхолдер сохранён в pending")
    check(bool(synced.get("remap")), "Комплект: remap сохранён")
    map_path = get_mask_map_path(machine_a)
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    map_data["entries"][new_placeholder.group(1)] = "https://new-from-b.example"
    map_path.write_text(json.dumps(map_data, ensure_ascii=False, indent=2), encoding="utf-8")
    check(main(["-a", str(machine_a)]) == 0, "Комплект: -a после diff выполнен")
    check("https://new-from-b.example" in (machine_a / "app/changed.py").read_text(encoding="utf-8"), "Комплект: новое значение подставлено")
    merged = json.loads((machine_a / CONFIG_DIR_NAME / "snapshots" / f"{full_id}.json").read_text(encoding="utf-8"))
    check("app/keep.py" in merged["files"] and "app/delete.py" not in merged["files"], "Комплект: merged snapshot сохраняет неупомянутые и удаляет deleted")

    edit(machine_b / "app/changed.py", 'VALUE = "new"', 'VALUE = "new2"')
    check(run(machine_b) == 0, "Комплект: второй накопительный diff создан без restore")
    second_manifest = latest_manifest(machine_b)
    second_payload = json.loads(second_manifest.read_text(encoding="utf-8"))
    second_files = [path for part in second_payload["parts"] for path in part["files"]]
    check(second_payload["base"] == full_id, "Комплект: второй diff сохраняет base")
    check("app/new.py" in second_files and "app/conflict.py" in second_files, "Комплект: второй diff накапливает touched-операции")
    check(second_payload["deleted"] == ["app/delete.py"], "Комплект: второй diff сохраняет удаления")
    check(main(["-s", str(second_manifest), "--dest", str(machine_a)]) == 0, "Комплект: второй diff применён")
    check('VALUE = "new2"' in (machine_a / "app/changed.py").read_text(encoding="utf-8"), "Комплект: второй diff обновил файл")

    (machine_b / "app/changed.py").write_bytes(baseline_changed)
    (machine_b / "app/new.py").unlink()
    (machine_b / "app/delete.py").write_bytes(baseline_deleted)
    check(run(machine_b) == 0, "Комплект: промежуточный diff с обратными операциями создан")
    edit(machine_b / "docs/unicode.md", "Привет", "Привет\nAFTER_SKIP")
    check(run(machine_b) == 0, "Комплект: последний diff после пропуска создан")
    final_manifest = latest_manifest(machine_b)
    final_payload = json.loads(final_manifest.read_text(encoding="utf-8"))
    final_files = [path for part in final_payload["parts"] for path in part["files"]]
    check("app/changed.py" in final_files and "app/delete.py" in final_files, "Комплект: возврат baseline и восстановление удалённого остаются секциями")
    check("app/new.py" in final_payload["deleted"], "Комплект: удаление ранее созданного файла сохранено")
    check(main(["-s", str(final_manifest), "--dest", str(machine_a)]) == 0, "Комплект: последний diff применён после пропуска промежуточного")
    check((machine_a / "app/changed.py").read_bytes() == files["app/changed.py"], "Комплект: возврат baseline-содержимого применён")
    check(not (machine_a / "app/new.py").exists(), "Комплект: ранее созданный файл удалён после пропуска")
    check((machine_a / "app/delete.py").read_bytes() == files["app/delete.py"], "Комплект: ранее удалённый baseline-файл восстановлен")
    check("AFTER_SKIP" in (machine_a / "docs/unicode.md").read_text(encoding="utf-8"), "Комплект: последующая правка применена")
    check("CONFLICT = 3" in (machine_a / "app/conflict.py").read_text(encoding="utf-8"), "Комплект: разрешение конфликта сохранено")


def check_partitioned_empty_diffs(tmp: Path) -> None:
    """Пустой и deletion-only diff в одной комплектной части."""
    machine_a = tmp / "EmptyPartsA" / "proj"
    machine_b = tmp / "EmptyPartsB" / "proj"
    (machine_a / "app").mkdir(parents=True)
    (machine_a / "app/a.py").write_text("A = 1\n", encoding="utf-8")
    (machine_a / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    run(machine_a)
    configure_partitioning(machine_a, 250)
    check(run(machine_a) == 0, "Комплект empty: full создан")
    check(main(["-r", str(latest_manifest(machine_a)), "--dest", str(machine_b)]) == 0, "Комплект empty: restore выполнен")
    run(machine_b)
    configure_partitioning(machine_b, 250)

    check(run(machine_b) == 0, "Комплект empty: пустой diff создан")
    empty_manifest = latest_manifest(machine_b)
    empty_payload = json.loads(empty_manifest.read_text(encoding="utf-8"))
    empty = load_context_source(empty_manifest)
    check(len(empty_payload["parts"]) == 1 and empty_payload["parts"][0]["files"] == [], "Комплект empty: одна часть без секций")
    check(not empty.files and not empty.deleted_files, "Комплект empty: нет операций")
    before = (machine_a / "app/a.py").read_bytes()
    check(main(["-s", str(empty_manifest), "--dest", str(machine_a)]) == 0, "Комплект empty: no-op sync успешен")
    check((machine_a / "app/a.py").read_bytes() == before, "Комплект empty: файл не изменён")

    (machine_b / "app/a.py").unlink()
    check(run(machine_b) == 0, "Комплект deletion-only: diff создан")
    deletion_manifest = latest_manifest(machine_b)
    deletion_payload = json.loads(deletion_manifest.read_text(encoding="utf-8"))
    check(len(deletion_payload["parts"]) == 1 and deletion_payload["parts"][0]["files"] == [], "Комплект deletion-only: одна часть без секций")
    check(deletion_payload["deleted"] == ["app/a.py"], "Комплект deletion-only: manifest deleted полный")
    check(main(["-s", str(deletion_manifest), "--dest", str(machine_a)]) == 0, "Комплект deletion-only: sync успешен")
    check(not (machine_a / "app/a.py").exists(), "Комплект deletion-only: удаление применено")


#: Файлы с ФИО в разных контекстах: код, docstring, комментарии, JSON, markdown.
PERSON_FILES: dict[str, str] = {
    "app/team.py": (
        '"""Модуль поддерживает Сидоров Алексей Петрович."""\n'
        "# TODO(Кузнецов А.В.): переписать\n"
        'AUTHOR = "Иванов Иван Иванович"\n'
        "REVIEWERS = ['Петрова А.С.', 'Анна-Мария Сергеевна']\n"
        'GREETING = f"Уважаемый Пётр Ильич, {1}"\n'
    ),
    "docs/team.md": "| Римская-Корсакова Ольга Петровна | ПМ |\n\nПисьмо Ивановой Анне Сергеевне.\n",
    "data/staff.json": '{"fio": "Мамедов Рашид Гусейн оглы", "role": "Главная Страница"}\n',
    "app/models.py": (
        "class Employee:\n"
        '    surname: str = "Морозова"\n'
        "    name: str = 'Алина'\n"
        'LABELS = {"surname": "Фамилия", "name": "Имя"}\n'
    ),
    "config/people.yaml": "lead:\n  last_name: Цой\n  first_name: Виктор\n",
}

#: ФИО, которые не должны попасть в контекст.
PERSON_SECRETS: tuple[str, ...] = (
    "Сидоров Алексей Петрович", "Кузнецов А.В.", "Иванов Иван Иванович", "Петрова А.С.",
    "Анна-Мария Сергеевна", "Пётр Ильич", "Римская-Корсакова Ольга Петровна",
    "Ивановой Анне Сергеевне", "Мамедов Рашид Гусейн оглы",
    "Морозова", "Алина", "Цой", "Виктор",
)


def check_persons_cycle(tmp: Path) -> None:
    """ФИО: маскирование, стабильность, -r, -a, -s и выключение через config.toml."""
    machine_a = tmp / "PA" / "proj"
    for rel_path, text in PERSON_FILES.items():
        (machine_a / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (machine_a / rel_path).write_text(text, encoding="utf-8")

    run(machine_a)  # init
    edit(get_project_config_path(machine_a), '".py", ".pyi"', '".py", ".pyi", ".json"') \
        if '".json"' not in get_project_config_path(machine_a).read_text(encoding="utf-8") else None
    check(run(machine_a) == 0, "ФИО: выгрузка создана")
    ctx1 = latest_output(machine_a)
    ctx1_text = ctx1.read_text(encoding="utf-8")
    for name in PERSON_SECRETS:
        check(name not in ctx1_text, f"ФИО не утекло: {name}")
    check("Главная Страница" in ctx1_text, "обычные слова с заглавной не тронуты")
    check('{"surname": "Фамилия", "name": "Имя"}' in ctx1_text, "подписи полей не тронуты")
    check("__MASK_PERSON_" in ctx1_text, "плейсхолдеры PERSON присутствуют")

    entries = json.loads(get_mask_map_path(machine_a).read_text(encoding="utf-8"))["entries"]
    persons = {v for k, v in entries.items() if k.startswith("__MASK_PERSON_")}
    check(set(PERSON_SECRETS) <= persons, "все ФИО записаны в mask_map.json в исходном написании")

    check(run(machine_a) == 0, "ФИО: повторная выгрузка")
    check(
        without_meta(latest_output(machine_a).read_text(encoding="utf-8")) == without_meta(ctx1_text),
        "ФИО: повторная генерация даёт тот же контекст",
    )
    ctx1_text = latest_output(machine_a).read_text(encoding="utf-8")

    # Восстановление на машине Б и заполнение значений.
    machine_b = tmp / "PB" / "proj"
    check(main(["-r", str(ctx1), "--dest", str(machine_b)]) == 0, "ФИО: проект восстановлен на Б")
    team_b = (machine_b / "app/team.py").read_text(encoding="utf-8")
    check("Иванов" not in team_b and "__MASK_PERSON_" in team_b, "на Б вместо ФИО плейсхолдеры")
    import ast as _ast
    try:
        _ast.parse(team_b)
        check(True, "замаскированный Python-файл синтаксически корректен")
    except SyntaxError:
        check(False, "замаскированный Python-файл синтаксически корректен")
    template = json.loads((machine_b / f"{CONFIG_DIR_NAME}/mask_map.json").read_text(encoding="utf-8"))
    person_keys = [k for k in template["entries"] if k.startswith("__MASK_PERSON_")]
    check(person_keys and all(template["entries"][k] == "" for k in person_keys), "шаблон PERSON с пустыми значениями")

    filled = dict(template)
    filled["entries"] = {k: entries.get(k, "") for k in template["entries"]}
    (machine_b / f"{CONFIG_DIR_NAME}/mask_map.json").write_text(json.dumps(filled, ensure_ascii=False, indent=2), encoding="utf-8")
    check(main(["-a", str(machine_b)]) == 0, "ФИО: -a на Б")
    for rel_path, text in PERSON_FILES.items():
        check((machine_b / rel_path).read_text(encoding="utf-8") == text, f"-a восстановил побайтово: {rel_path}")

    # Новая правка на Б с новым ФИО, перенос на А через -s.
    machine_c = tmp / "PC" / "proj"
    check(main(["-r", str(ctx1), "--dest", str(machine_c)]) == 0, "ФИО: проект восстановлен на В")
    edit(machine_c / "app/team.py", 'AUTHOR = ', 'OWNER = "Голубева Ксения Аркадьевна"\nAUTHOR = ')
    run(machine_c)  # init
    edit(get_project_config_path(machine_c), "enabled = false", "enabled = true")
    check(run(machine_c) == 0, "ФИО: контекст на В создан")
    ctx2 = latest_output(machine_c)
    check("Голубева" not in ctx2.read_text(encoding="utf-8"), "новое ФИО на В замаскировано")
    check(main(["-s", str(ctx2), "--dest", str(machine_a)]) == 0, "ФИО: -s на А")
    team_a = (machine_a / "app/team.py").read_text(encoding="utf-8")
    check('AUTHOR = "Иванов Иван Иванович"' in team_a, "настоящие ФИО на А на месте")
    new_person = re.search(r'OWNER = "(__MASK_PERSON_\d+__)"', team_a)
    check(new_person is not None, "новое ФИО с В — новый плейсхолдер PERSON на А")
    map_a = get_mask_map_path(machine_a)
    data = json.loads(map_a.read_text(encoding="utf-8"))
    data["entries"][new_person.group(1)] = "Голубева Ксения Аркадьевна"
    map_a.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    check(main(["-a", str(machine_a)]) == 0, "ФИО: -a на А")
    check(
        'OWNER = "Голубева Ксения Аркадьевна"' in (machine_a / "app/team.py").read_text(encoding="utf-8"),
        "новое ФИО подставлено на А",
    )

    # Выключение через config.toml.
    edit(get_project_config_path(machine_a), "persons = true", "persons = false")
    check(run(machine_a) == 0, "ФИО: выгрузка с persons = false")
    check(
        "Иванов Иван Иванович" in latest_output(machine_a).read_text(encoding="utf-8"),
        "persons = false: ФИО не маскируются",
    )


def main_test() -> int:
    """Выполняет все проверки."""
    _configure_utf8_output()
    tmp = Path(tempfile.mkdtemp())
    os.environ[GLOBAL_CONFIG_DIR_ENV] = str(tmp / "global")
    base = tmp / "r100m01"
    make_project(base)

    print("\n[0] Первый запуск создаёт настройки и останавливается")
    check(run(base) == 0, "первый запуск завершился успешно")
    check(get_project_config_path(base).exists(), "config.toml проекта создан")
    check((base / CONFIG_DIR_NAME / "prompt.md").exists(), "prompt.md создан")
    check(get_global_config_path().exists(), "глобальный config.toml создан")
    check(not find_outputs(base), "контекст на первом запуске не создаётся")
    check(main(["init", "--base", str(base)]) == 0, "повторный init ничего не ломает")
    configure_project(base)
    configure_global()

    print("\n[1] Второй запуск")
    check(run(base) == 0, "команда md завершилась успешно")
    check(bool(find_outputs(base)), "файл контекста создан")
    output = latest_output(base)
    check(output.name == "context.md", f"контекст записан в {CONFIG_DIR_NAME}/context.md")
    text_first = output.read_text(encoding="utf-8")
    check(
        re.match(
            rf"<!-- {PROJECT_NAME}: date=\d{{2}}\.\d{{2}}\.\d{{4}} "
            rf"time=\d{{2}}:\d{{2}} version=\S+ id=\w+ -->\n",
            text_first,
        )
        is not None,
        "первая строка — дата, время, версия и идентификатор выгрузки",
    )

    print("\n[1a] Белый список и исключения")
    check("logo.png" not in text_first, "png не попал в контекст и не остановил генерацию")
    check("photo.jpeg" not in text_first, "jpeg не попал в контекст")
    check("### r100m01/Dockerfile" in text_first, "Dockerfile попал по [include].names")
    check("prod-secret" not in text_first and ".env.prod" not in text_first, ".env.prod исключён")
    check("big.py" not in text_first, "исключение по относительному пути app/generated")
    check("AcmeCorp" not in text_first, "термин из глобального конфига замаскирован")

    print("\n[2] Содержимое замаскировано")
    for secret in (
        "hunter2",
        "ivanov@corp.local",
        "s3cr3t-value",
        "glpat-ABCDEFGHIJKLMNOPQRST",
        "wiki.internal.corp",
        "cs-1.api.internal.corp",
        "cs-2.api.internal.corp",
    ):
        check(secret not in text_first, f"секрет не утёк: {secret}")

    check("__MASK_URL_" in text_first, "плейсхолдеры URL присутствуют")
    check("__MASK_HOST_" in text_first, "плейсхолдеры HOST присутствуют")
    check("__MASK_EMAIL_" in text_first, "плейсхолдеры EMAIL присутствуют")
    check("__MASK_SECRET_" in text_first, "плейсхолдеры SECRET присутствуют")
    check("__MASK_TERM_" in text_first, "плейсхолдеры TERM присутствуют")
    check("__MASK_TOKEN_" in text_first, "плейсхолдеры TOKEN присутствуют")

    print("\n[3] Заголовок и пути")
    check("## Project tree r100m01:" in text_first, "заголовок содержит только имя каталога")
    check(str(base) not in text_first, "абсолютный путь не попал в контекст")
    check("### r100m01/app/settings.py" in text_first, "путь файла относительный и POSIX")
    check(without_meta(text_first).lstrip("\n").startswith("ТЕСТОВЫЙ ПРОМПТ"), "промпт идёт сразу после служебной строки")

    print("\n[4] Повторный запуск даёт идентичный результат")
    check(run(base) == 0, "повторный запуск успешен")
    text_second = latest_output(base).read_text(encoding="utf-8")
    check(
        without_meta(text_first) == without_meta(text_second),
        "контекст совпадает с первым запуском (кроме даты и времени)",
    )

    print("\n[4a] Явный --output внутри проекта не попадает в следующий контекст")
    custom = base / "context.md"
    for _ in range(2):
        main(["md", "--base", str(base), "--output", "context.md"])
    check(custom.exists(), "контекст записан по явному пути")
    check("### r100m01/context.md" not in custom.read_text(encoding="utf-8"), "выходной файл исключён")
    custom.unlink()

    print("\n[4b] Выбор встроенного промпта")
    check(
        main(["--base", str(base), "--prompt", "rpa"]) == 0,
        "генерация с --prompt rpa успешна",
    )
    rpa_text = latest_output(base).read_text(encoding="utf-8")
    rpa_header = without_meta(rpa_text).lstrip("\n")
    check(rpa_header.startswith("# Роль\n"), "RPA-промпт идёт после служебной строки")
    check("# README — Паспорт бота" in rpa_header, "RPA-шаблон содержит структуру паспорта")
    check("ТЕСТОВЫЙ ПРОМПТ" not in rpa_header, "стандартный промпт не смешивается с RPA")
    check(
        main(["--base", str(base), "--prompt", "unknown"]) == 1,
        "неизвестный промпт останавливает генерацию",
    )
    check(run(base) == 0, "повторная генерация без --prompt успешна")
    check(
        without_meta(latest_output(base).read_text(encoding="utf-8")).lstrip("\n").startswith("ТЕСТОВЫЙ ПРОМПТ"),
        "без --prompt снова используется стандартный промпт",
    )

    print("\n[5] Обратимость")
    mask_map = MaskMap.load(get_mask_map_path(base))
    original = (base / "app" / "settings.py").read_text(encoding="utf-8")
    term_rules = compile_term_rules(["~ProjectX"])
    masked, _ = mask_text(original, mask_map, term_rules)
    check(masked != original, "текст изменился после маскирования")
    check(unmask_text(masked, mask_map) == original, "unmask_text восстановил исходный текст")

    print("\n[6] Идемпотентность")
    twice, _ = mask_text(masked, mask_map, term_rules)
    check(twice == masked, "повторное маскирование ничего не меняет")

    print("\n[7] Регистр терминов сохраняется")
    sample = "ProjectX projectx PROJECTX"
    masked_sample, _ = mask_text(sample, mask_map, term_rules)
    check(unmask_text(masked_sample, mask_map) == sample, "регистр восстановлен точно")

    print("\n[8] Остановка на файле в неверной кодировке")
    (base / "app" / "legacy.py").write_bytes(b"# \xff\xfe binary garbage\n")
    check(run(base) == 1, "генерация остановлена с кодом 1")

    print("\n[8a] Снятие глобального правила через «!» в проекте")
    (base / "app" / "legacy.py").unlink()
    config_path = get_project_config_path(base)
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'terms = ["~ProjectX"]', 'terms = ["~ProjectX", "!~AcmeCorp"]'
        ),
        encoding="utf-8",
    )
    check(run(base) == 0, "запуск со снятым правилом успешен")
    check(
        "AcmeCorp" in latest_output(base).read_text(encoding="utf-8"),
        "глобальный термин снят в проекте",
    )

    print("\n[8c] Неиспользуемые записи удаляются из карты")
    temp_file = base / "app" / "temp.py"
    temp_file.write_text('password = "temporary-secret"\n', encoding="utf-8")
    check(run(base) == 0, "запуск с временным секретом успешен")
    before = MaskMap.load(get_mask_map_path(base))
    check("temporary-secret" in before.entries.values(), "временный секрет попал в карту")
    temp_file.unlink()
    check(run(base) == 0, "запуск после удаления файла успешен")
    after = MaskMap.load(get_mask_map_path(base))
    check("temporary-secret" not in after.entries.values(), "неиспользуемая запись удалена")
    check(after.counters == before.counters, "счётчики не уменьшились")
    kept = {k: v for k, v in before.entries.items() if v != "temporary-secret"}
    check(after.entries == kept, "плейсхолдеры остальных значений не изменились")

    print("\n[8b] Ошибка в config.toml")
    config_path.write_text("[unknown]\nx = 1\n", encoding="utf-8")
    check(run(base) == 1, "неизвестный раздел останавливает генерацию")

    print(f"\n[9] Карта маскирования лежит внутри {CONFIG_DIR_NAME}")
    check(get_mask_map_path(base).exists(), "mask_map.json создан")
    check(get_mask_map_path(base).parent.name == CONFIG_DIR_NAME, f"карта внутри {CONFIG_DIR_NAME}")

    print("\n[10] Утечки и ложные срабатывания маскирования")
    check_leaks_and_false_positives()

    print("\n[11] Восстановление проекта из контекста")
    check_restore_roundtrip(tmp)

    print("\n[12] Перенос изменений А → Б → А")
    check_sync_cycle(tmp)

    print("\n[12a] Последовательные diff без маскирования на Б")
    check_unmasked_sync_cycle(tmp)

    print("\n[12b] Пустой diff и no-op sync")
    check_empty_diff_cycle(tmp)

    print("\n[12c] Комплектные full/diff А → Б → А")
    check_partitioned_sync_cycle(tmp)

    print("\n[12d] Комплектные empty/deletion-only diff")
    check_partitioned_empty_diffs(tmp)

    print("\n[13] ФИО: маскирование, восстановление и перенос")
    check_persons_cycle(tmp)

    shutil.rmtree(tmp)

    print()
    if FAILURES:
        print(f"ПРОВАЛЕНО проверок: {len(FAILURES)}")
        for item in FAILURES:
            print(f"  - {item}")
        return 1

    print("Все проверки пройдены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_test())
