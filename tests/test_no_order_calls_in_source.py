"""Scans the project's own source code and fails if order-placement code appears.

Rules (checked with Python's `ast` parser, so comments are ignored):
* No file may call or define a forbidden SDK method, e.g. `x.placeOrder(...)`,
  `def cancelOrder`, or `from SmartApi import placeOrder`.
* Outside readonly_gateway.py, no file may even mention a forbidden method or
  order route as text (this catches `getattr(client, "placeOrder")`).
  readonly_gateway.py may mention them only because it holds the blocklist.

The forbidden list is written out here on purpose (not imported from the
gateway), so editing the gateway cannot silently weaken this test.
"""

import ast
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCANNED_DIRS = ("autotrade", "dashboard", "scripts", "config")
BLOCKLIST_FILE = PROJECT_ROOT / "autotrade" / "broker" / "readonly_gateway.py"

FORBIDDEN_NAMES = frozenset(
    {
        "placeOrder", "placeOrderFullResponse", "modifyOrder", "cancelOrder",
        "convertPosition", "gttCreateRule", "gttModifyRule", "gttCancelRule",
        "verifyDis", "generateTPIN", "getTranStatus",
        "individual_order_details", "make_authenticated_get_request",
    }
)
FORBIDDEN_TEXT = FORBIDDEN_NAMES | {
    "api.order.place", "api.order.modify", "api.order.cancel", "api.convert.position",
    "api.gtt.create", "api.gtt.modify", "api.gtt.cancel", "/order/v1/", "/gtt/v1/", "/edis/v1/",
}


def find_violations(source: str, allow_text_mentions: bool) -> list[str]:
    """Return a list of human-readable problems found in `source`."""
    problems: list[str] = []
    for node in ast.walk(ast.parse(source)):
        name = None
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.alias):
            name = node.asname or node.name.split(".")[-1]
        if name in FORBIDDEN_NAMES:
            problems.append(f"line {getattr(node, 'lineno', '?')}: uses {name!r}")

        if not allow_text_mentions and isinstance(node, ast.Constant) and isinstance(node.value, str):
            hits = sorted(t for t in FORBIDDEN_TEXT if t.lower() in node.value.lower())
            if hits:
                problems.append(f"line {node.lineno}: text mentions {hits}")
    return problems


def project_python_files() -> list[Path]:
    files: list[Path] = []
    for folder in SCANNED_DIRS:
        files.extend((PROJECT_ROOT / folder).rglob("*.py"))
    return sorted(files)


def test_scanner_finds_project_files() -> None:
    files = project_python_files()
    assert BLOCKLIST_FILE in files
    assert len(files) >= 5


@pytest.mark.parametrize(
    "path", project_python_files(), ids=lambda p: str(p.relative_to(PROJECT_ROOT))
)
def test_no_order_placement_in_source(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    problems = find_violations(source, allow_text_mentions=(path == BLOCKLIST_FILE))
    assert not problems, f"{path.relative_to(PROJECT_ROOT)} contains order code:\n" + "\n".join(problems)


# ---- prove the scanner itself works by feeding it bad snippets ----

@pytest.mark.parametrize(
    "bad_code",
    [
        "client.placeOrder({'qty': 1})",
        "obj.modifyOrder(p)",
        "self.api.cancelOrder('1', 'NORMAL')",
        "def placeOrder(x): pass",
        "from SmartApi.smartConnect import gttCreateRule",
        "getattr(client, 'placeOrder')(params)",
        "fn = getattr(c, 'place' 'Order')",
        "client._postRequest('api.order.place', {})",
        "url = '/rest/secure/angelbroking/order/v1/placeOrder'",
    ],
)
def test_scanner_detects_bad_code(bad_code: str) -> None:
    assert find_violations(bad_code, allow_text_mentions=False)


def test_scanner_allows_clean_code() -> None:
    clean = "executor.simulate_order(req)\nprice = gateway.ltp_data('NSE', 'SBIN-EQ', '3045')\n"
    assert find_violations(clean, allow_text_mentions=False) == []


def test_blocklist_file_may_list_names_but_not_call_them() -> None:
    assert find_violations("BLOCKED = {'placeOrder'}", allow_text_mentions=True) == []
    assert find_violations("client.placeOrder({})", allow_text_mentions=True)


# ---- OPTIONS TRACK order lock, checked in the source code itself ----

OPTIONS_DIR = PROJECT_ROOT / "autotrade" / "options"
OPTIONS_EXECUTOR = OPTIONS_DIR / "executor.py"
ALLOWED_OPTION_ORDER_METHODS = {"buy_to_open", "sell_to_close"}
# Option actions that would open a SHORT option (writing) or close one.
FORBIDDEN_OPTION_WORDS = ("sell_to_open", "buy_to_close", "write_option", "short_option",
                          "sell_option", "naked")


def options_python_files() -> list[Path]:
    return sorted(OPTIONS_DIR.rglob("*.py"))


def test_options_package_is_scanned() -> None:
    files = options_python_files()
    assert OPTIONS_EXECUTOR in files and set(files) <= set(project_python_files())


@pytest.mark.parametrize("path", options_python_files(), ids=lambda p: p.name)
def test_options_code_never_writes_options(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems = []
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names.append(node.value)
        for name in names:
            hits = [w for w in FORBIDDEN_OPTION_WORDS if w in name.lower()]
            if hits:
                problems.append(f"line {getattr(node, 'lineno', '?')}: {hits}")
        # The options track must not reach the broker SDK directly.
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            module = node.module if isinstance(node, ast.ImportFrom) else node.names[0].name
            if module and module.lower().startswith("smartapi"):
                problems.append(f"line {node.lineno}: imports the broker SDK ({module})")
    assert not problems, f"{path.name}:\n" + "\n".join(problems)


def test_options_executor_has_only_the_two_order_methods() -> None:
    tree = ast.parse(OPTIONS_EXECUTOR.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OptionsPaperExecutor")
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    order_like = {name for name in methods if not name.startswith("_")
                  and any(w in name for w in ("buy", "sell", "order", "write", "short", "place"))}
    assert order_like == ALLOWED_OPTION_ORDER_METHODS
    for name in ALLOWED_OPTION_ORDER_METHODS:
        params = {a.arg for a in methods[name].args.args + methods[name].args.kwonlyargs}
        assert not params & {"quantity", "qty", "lots", "lot_count"}, f"{name} must not take a quantity"


def test_lots_per_trade_is_fixed_at_one() -> None:
    tree = ast.parse(OPTIONS_EXECUTOR.read_text(encoding="utf-8"))
    assigns = [n for n in tree.body if isinstance(n, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == "LOTS_PER_TRADE" for t in n.targets)]
    assert len(assigns) == 1 and isinstance(assigns[0].value, ast.Constant) and assigns[0].value.value == 1


def test_option_scanner_detects_bad_code(tmp_path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("def sell_to_open(contract): pass\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        test_options_code_never_writes_options(bad)
