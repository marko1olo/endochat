"""
Страховка: ни один тест не имеет права писать в боевые файлы.

Это не абстрактное правило. Два теста его нарушили и записали в живой
assistant_state.json фантомных пользователей 777 и 4242 — в бою по ним пошли
бы попытки личных сообщений в никуда. Обнаружилось только при сверке размера
файла, потому что обработчик ЛС пишет активность врача для проактивных пингов
через load_state/save_state, и тесту достаточно один раз его вызвать.

Проверка структурная: если тест дёргает обработчики, которые сохраняют
состояние, он обязан увести STATE_PATH во временный каталог. Отдельно
проверяется, что файл состояния сейчас содержит только реальных врачей.

Запуск: python test_isolation.py
"""
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import ast
import io
import json
import os
import re
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))


# Функции, любой вызов которых приводит к записи состояния.
STATE_WRITERS = (
    "handle_private_message",
    "check_and_send_pm_pings",
    "check_and_send_group_activity_pings",
    "commit_pm_ping",
    "drop_pm_ping",
    "set_ping_opt_out",
    "record_passive_attempt",
    "record_passive_success",
    "save_state",
)

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
TESTS = sorted(f for f in os.listdir(_TESTS_DIR) if f.startswith("test_") and f.endswith(".py"))


def strip_comments(source):
    """Код без строк-комментариев: упоминание функции в пояснении не в счёт."""
    return "\n".join(l for l in source.split("\n") if not l.lstrip().startswith("#"))


def _read_text(path: str) -> str:
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def _parse_str_list_assigns(path: str, names: set[str]) -> set[str]:
    result: set[str] = set()
    if not os.path.exists(path):
        return result
    tree = ast.parse(_read_text(path), filename=path)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
            continue
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id in names:
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        result.add(elt.value.replace("\\", "/"))
    return result


def _conftest_autouse_patched_attrs(path: str) -> set[tuple[str, str]]:
    """Return {(module_name, attr_name)} patched by autouse fixtures in tests/conftest.py."""
    patched: set[tuple[str, str]] = set()
    if not os.path.exists(path):
        return patched
    tree = ast.parse(_read_text(path), filename=path)
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_autouse = any(
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and isinstance(dec.func.value, ast.Name)
            and dec.func.value.id == "pytest"
            and dec.func.attr == "fixture"
            and any(kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True for kw in dec.keywords)
            for dec in node.decorator_list
        )
        if not is_autouse:
            continue
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "monkeypatch"
                and sub.func.attr == "setattr"
                and len(sub.args) >= 3
                and isinstance(sub.args[0], ast.Name)
                and isinstance(sub.args[1], ast.Constant)
                and isinstance(sub.args[1].value, str)
            ):
                patched.add((sub.args[0].id, sub.args[1].value))
    return patched


def _has_main_guard(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            t = node.test
            if (
                isinstance(t.left, ast.Name)
                and t.left.id == "__name__"
                and len(t.ops) == 1
                and isinstance(t.ops[0], ast.Eq)
                and len(t.comparators) == 1
                and isinstance(t.comparators[0], ast.Constant)
                and t.comparators[0].value == "__main__"
            ):
                return True
    return False


def _has_module_exit(node: ast.AST) -> bool:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return False
    if isinstance(node, ast.Raise):
        exc = node.exc
        if (isinstance(exc, ast.Name) and exc.id == "SystemExit") or (
            isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit"
        ):
            return True
    if isinstance(node, ast.Call):
        f = node.func
        if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "sys" and f.attr == "exit") or (
            isinstance(f, ast.Name) and f.id == "exit"
        ):
            return True
    return any(_has_module_exit(ch) for ch in ast.iter_child_nodes(node))


def _is_pytest_only_file(name: str, code: str, collect_ignore: set[str], direct_suites: set[str]) -> bool:
    rel = f"tests/{name}"
    if rel in collect_ignore or rel in direct_suites:
        return False
    try:
        tree = ast.parse(code, filename=name)
    except SyntaxError:
        return False
    if _has_main_guard(tree) or any(_has_module_exit(n) for n in tree.body):
        return False
    return any(
        (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_"))
        or (isinstance(n, ast.ClassDef) and n.name.startswith("Test"))
        for n in tree.body
    )


def _func_mocks_main_assistant_pm(fn_node: ast.AST) -> bool:
    for sub in ast.walk(fn_node):
        if not isinstance(sub, ast.Call):
            continue
        if (
            isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "setattr"
            and len(sub.args) >= 3
            and isinstance(sub.args[0], ast.Attribute)
            and isinstance(sub.args[0].value, ast.Name)
            and sub.args[0].value.id == "main"
            and sub.args[0].attr == "assistant"
            and isinstance(sub.args[1], ast.Constant)
            and sub.args[1].value == "handle_private_message"
        ):
            return True
        if (
            isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "object"
            and len(sub.args) >= 2
            and isinstance(sub.args[0], ast.Attribute)
            and isinstance(sub.args[0].value, ast.Name)
            and sub.args[0].value.id == "main"
            and sub.args[0].attr == "assistant"
            and isinstance(sub.args[1], ast.Constant)
            and sub.args[1].value == "handle_private_message"
        ):
            return True
        if (
            isinstance(sub.func, ast.Name)
            and sub.func.id == "patch"
            and sub.args
            and isinstance(sub.args[0], ast.Constant)
            and sub.args[0].value in ("main.assistant.handle_private_message", "assistant.handle_private_message")
        ):
            return True
    return False


def _find_state_writer_calls(code: str) -> list[str]:
    """Find STATE_WRITERS attribute calls, excluding main.handle_private_message when mocked."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [fn for fn in STATE_WRITERS if re.search(rf"\.{re.escape(fn)}\s*\(", code)]
    found: list[str] = []
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        fn = node.func.attr
        if fn not in STATE_WRITERS:
            continue
        if fn == "handle_private_message" and isinstance(node.func.value, ast.Name) and node.func.value.id == "main":
            cur: ast.AST | None = node
            enclosing = None
            while cur is not None:
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    enclosing = cur
                    break
                cur = parents.get(cur)
            if enclosing is not None and _func_mocks_main_assistant_pm(enclosing):
                continue
        if fn not in found:
            found.append(fn)
    return found


_COLLECT_IGNORE = _parse_str_list_assigns(os.path.join(_REPO_ROOT, "conftest.py"), {"collect_ignore"})
_DIRECT_SCRIPT_SUITES = _parse_str_list_assigns(
    os.path.join(_REPO_ROOT, "run_all_suites.py"),
    {"SENTINEL", "INQUISITORS", "EXTENDED"},
)
_CONFTEST_PATCHED = _conftest_autouse_patched_attrs(os.path.join(_TESTS_DIR, "conftest.py"))
_CONFTEST_STATE_OK = all(
    ("assistant", attr) in _CONFTEST_PATCHED
    for attr in ("STATE_PATH", "STATE_TMP_PATH", "STATE_BAK_PATH")
)
_CONFTEST_STATUS_OK = ("runtime_guard", "SUMMARY_STATUS_PATH") in _CONFTEST_PATCHED

print("\n[0] tests/conftest.py действительно изолирует боевые пути в autouse-фикстуре")
for _mod, _attr in (
    ("assistant", "STATE_PATH"),
    ("assistant", "STATE_TMP_PATH"),
    ("assistant", "STATE_BAK_PATH"),
    ("runtime_guard", "SUMMARY_STATUS_PATH"),
):
    check(f"tests/conftest.py патчит {_mod}.{_attr}", (_mod, _attr) in _CONFTEST_PATCHED,
          f"не найден monkeypatch.setattr({_mod}, {_attr!r}, ...) в autouse-фикстуре")

print("\n[1] Тесты, пишущие состояние, уводят STATE_PATH во временный каталог")
check("тесты вообще найдены", len(TESTS) >= 20, f"got {len(TESTS)}")

offenders = []
for name in TESTS:
    if name == os.path.basename(__file__):
        continue
    source = _read_text(os.path.join(_TESTS_DIR, name))
    code = strip_comments(source)
    if "import assistant" not in code:
        continue
    calls = _find_state_writer_calls(code)
    if not calls:
        continue
    isolated_explicit = "STATE_PATH" in code
    isolated_conftest = _CONFTEST_STATE_OK and _is_pytest_only_file(name, code, _COLLECT_IGNORE, _DIRECT_SCRIPT_SUITES)
    isolated = isolated_explicit or isolated_conftest
    if not isolated:
        offenders.append((name, calls))
    label = f"{name} изолирует состояние" + (" (conftest)" if isolated_conftest and not isolated_explicit else "")
    check(label, isolated,
          f"вызывает {calls}, но пишет в боевой файл")

check("нарушителей нет", not offenders, f"got {[n for n, _ in offenders]}")

print("\n[2] Тесты, работающие с базой, уводят DB_PATH")
db_offenders = []
for name in TESTS:
    if name == os.path.basename(__file__):
        continue
    code = strip_comments(_read_text(os.path.join(_TESTS_DIR, name)))
    if "import database" not in code:
        continue
    # Достаточно чтения справочных функций — записи не делают только те,
    # кто не вызывает init_db/save_*.
    writes = re.search(r"database\.(init_db|save_\w+|set_\w+|delete_\w+|mark_\w+|update_\w+)\s*\(", code)
    has_isolated_db = (
        "config.DB_PATH" in code
        or 'setattr(config, "DB_PATH"' in code
        or "setattr(config, 'DB_PATH'" in code
    )
    if writes and not has_isolated_db:
        db_offenders.append(name)
    if writes:
        check(f"{name} изолирует базу", has_isolated_db,
              "пишет в боевую stomat_bot.db / endo_bot.db")
check("нарушителей по базе нет", not db_offenders, f"got {db_offenders}")

print("\n[3] Боевое состояние не содержит следов тестов")
state_path = os.path.join(_REPO_ROOT, "assistant_state.json")
if os.path.exists(state_path):
    with io.open(state_path, encoding="utf-8") as _sf:
        state = json.load(_sf)
    pings = state.get("pm_pings", {})
    KNOWN_TEST_PHANTOMS = {
        "777", "4242", "12345",
        "111222", "333444", "445566", "445577", "555666", "777888", "998877",
        "555020", "555021", "555022", "555666777",
        "999666", "999777", "999888", "999888777",
    }
    phantom = [k for k in pings if k in KNOWN_TEST_PHANTOMS or (k.isdigit() and k.startswith("999") and len(k) >= 6)]
    check("фантомных пользователей нет", not phantom,
          f"в боевом состоянии остались тестовые записи: {phantom}")
    check("реальные записи на месте", len(pings) >= 1, f"got {len(pings)}")
    print(f"      записей в pm_pings: {len(pings)}")
else:
    check("боевого состояния рядом нет — проверка неприменима", True)

print("\n[4] Ни один тест не хардкодит путь к боевым файлам для записи")
for name in TESTS:
    if name == os.path.basename(__file__):
        continue
    code = strip_comments(_read_text(os.path.join(_TESTS_DIR, name)))
    bad_write = re.search(r'open\(\s*["\'](assistant_state\.json|(?:stomat|endo)_\w+\.db)["\']\s*,\s*["\'][wa]', code)
    check(f"{name} не открывает боевой файл на запись", bad_write is None,
          f"найдено: {bad_write.group(0) if bad_write else ''}")
    # sqlite-соединение к боевой базе БЕЗ mode=ro — это ручка НА ЗАПИСЬ, и
    # проверка выше её не видела: она искала только open(..., "w"). Замер разведки
    # нашёл ТРИ таких места (test_fix_pm2:121, test_message_splitting:197,
    # test_search_case:60), плюс этот сторож сразу нашёл четвёртое и пятое в
    # test_rag_quality. Все они делали лишь SELECT, поэтому md5 боевой вики не
    # менялся — вреда не было, но и защиты не было: первый же UPDATE по такой
    # ручке уходит в 12 784 боевых факта. Отдельно замерено, что на базе в режиме
    # WAL даже чтение через rw-соединение создаёт рядом файлы -wal и -shm.
    #
    # Разбор через ast, а НЕ регуляркой: первая версия проверки была регуляркой и
    # дала три ложные тревоги на test_import_safety и test_dead_tools, где строки
    # вида 'sqlite3.connect("stomat_archive.db")' лежат внутри python-исходника,
    # поданного детектору как ОБРАЗЕЦ. ast видит настоящий вызов, а не текст.
    rw_targets = []
    try:
        for node in ast.walk(ast.parse(code)):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if fname != "connect":
                continue
            first = node.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            target = first.value
            if re.search(r"(?:stomat|endo)_\w+\.db", target) and not target.startswith("file:"):
                rw_targets.append(target)
    except SyntaxError:
        rw_targets.append("файл не разобран — проверка не выполнена")
    check(f"{name} не открывает боевую базу на запись через connect",
          not rw_targets,
          f'найдено: {rw_targets} — нужен connect("file:...?mode=ro", uri=True)')

print("\n[5] Тесты, доходящие до генерации, уводят файл статуса")
# generate_gemini_text_async снимает флаг «идёт генерация» в finally, то есть
# пишет в bot_summary_status.json даже когда сам вызов LLM заглушен. На этом
# попались test_gemini_pacing и test_snapshot_document: боевой файл менялся.
STATUS_WRITERS = (
    r"generate_gemini_text_async\s*\(",
    r"\.generate_text\s*\(",
    r"\.write_summary_status\s*\(",
    r"\.clear_summary_status\s*\(",
    r"\.release_generation_status\s*\(",
)
status_offenders = []
for name in TESTS:
    if name == os.path.basename(__file__):
        continue
    code = strip_comments(_read_text(os.path.join(_TESTS_DIR, name)))
    hits = [p for p in STATUS_WRITERS if re.search(p, code)]
    if not hits:
        continue
    isolated_explicit = "SUMMARY_STATUS_PATH" in code
    isolated_conftest = _CONFTEST_STATUS_OK and _is_pytest_only_file(name, code, _COLLECT_IGNORE, _DIRECT_SCRIPT_SUITES)
    isolated = isolated_explicit or isolated_conftest
    if not isolated:
        status_offenders.append(name)
    label = f"{name} изолирует файл статуса" + (" (conftest)" if isolated_conftest and not isolated_explicit else "")
    check(label, isolated,
          "доходит до записи флага, но пишет в боевой bot_summary_status.json")
check("нарушителей по файлу статуса нет", not status_offenders, f"got {status_offenders}")

print("\n[6] Сброс флага идёт через общую охрану, а не мимо неё")
# Правило «обычная генерация не гасит флаг идущей сводки» должно жить в одном
# месте. Прямой write_summary_status({"active": False}) в рабочем коде обходит
# его — и зависший дайджест перестаёт быть виден сторожу.
for module in ("blocking_tools.py", "gemini_client.py", "assistant.py", "summarizer.py"):
    mod_path = os.path.join(_REPO_ROOT, module)
    if not os.path.exists(mod_path):
        continue
    body = strip_comments(_read_text(mod_path))
    raw = re.search(r'write_summary_status\(\s*\{\s*["\']active["\']\s*:\s*False', body)
    check(f"{module} не гасит флаг напрямую", raw is None,
          "безусловный сброс в обход release_generation_status")

print(f"\n{'='*62}\nPASSED: {len(PASS)}   FAILED: {len(FAIL)}")
if FAIL:
    print("Провалено: " + ", ".join(FAIL))
sys.exit(1 if FAIL else 0)
