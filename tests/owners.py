"""Collaborator owners and collection-time ownership validation for every pytest suite."""

import ast
import fnmatch
import os
import sys
from enum import Enum
from pathlib import Path

import pytest


class TestOwner(Enum):
    __test__ = False

    AARUSHISHAH_DB = "AarushiShah-db"
    ANDY_XU_DB = "andy-xu-db"
    ANKIT_DB = "ankit-db"
    ARNAVSINGHVI11 = "arnavsinghvi11"
    ARUNPRADEEP_DB = "arunpradeep-db"
    ASTEELE_DB = "asteele-db"
    BBQIU = "bbqiu"
    BHUPENDER_DB_ADMIN = "bhupender-db-admin"
    BILLIAM_WANG = "billiam-wang"
    CABSTEIN = "Cabstein"
    DAMIENCHIUADMIN_DB = "damienchiuadmin-db"
    DARMINGZHAO = "darmingzhao"
    DAVID_SIQI_LIU = "david-siqi-liu"
    DB_AUDIT = "db-audit"
    DMAKWANA = "dmakwana"
    DOCONTROL_GITHUB = "docontrol-github"
    EDWINHE03 = "Edwinhe03"
    GARGIEDLABADKAR_ADMIN = "gargiedlabadkar-admin"
    GHEC_SCIM_DB = "ghec-scim-db"
    GUIDOBOUMAN = "guidobouman"
    IVAN_ZHOU = "Ivan-Zhou"
    JJ27 = "JJ27"
    JTSIV1 = "JTSIV1"
    KEVINSTUMPF = "kevinstumpf"
    LILLY_LUO = "lilly-luo"
    MASONC08 = "masonc08"
    MAX_ROZEN_OSS_DB = "max-rozen-oss-db"
    MEDHA_THAYUMANAVAN = "medha-thayumanavan"
    MICHAELPOCKETT_DB = "michaelpockett-db"
    MICHAELP_DB = "michaelp-db"
    MOUSUMI_B = "mousumi-b"
    POOJABHAT0 = "poojabhat0"
    RCLAREY = "rclarey"
    ROHITA5L = "rohita5l"
    SERVICE_CORPENG_DB = "service-corpeng-db"
    SHARBELTAOUK = "sharbeltaouk"
    SUNISHSHETH2009 = "sunishsheth2009"
    TAHER_DATABRICKS = "taher-databricks"
    TT_LE = "tt-le"
    USER_1JOYBOY = "1joyboy"
    XI_DB = "xi-db"
    XSH310 = "xsh310"


def validate_test_owner(test_owner: TestOwner) -> None:
    if not isinstance(test_owner, TestOwner):
        raise ValueError("test_owner must be a TestOwner enum member")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "owner(test_owner): exactly one responsible TestOwner enum member"
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    errors = []
    for item in items:
        marks = list(item.iter_markers("owner"))
        if len(marks) != 1:
            errors.append(f"{item.nodeid}: expected exactly one owner marker, got {len(marks)}")
            continue
        mark = marks[0]
        if mark.args or set(mark.kwargs) != {"test_owner"}:
            errors.append(f"{item.nodeid}: use @pytest.mark.owner(test_owner=TestOwner.MEMBER)")
            continue
        try:
            validate_test_owner(mark.kwargs["test_owner"])
        except ValueError as error:
            errors.append(f"{item.nodeid}: {error}")
    if errors:
        raise pytest.UsageError("Invalid test ownership:\n" + "\n".join(errors))


def check_test_ownership(root: Path) -> list[str]:
    """Check all maintained pytest source without importing or collecting live suites."""
    errors = []
    for directory, folders, filenames in os.walk(root):
        folders[:] = sorted(
            name
            for name in folders
            if name not in {".git", ".venv", "node_modules", "__pycache__"}
            and not (Path(directory) == root / "bench/terminal_bench" and name == "tasks")
        )
        for filename in sorted(filenames):
            if not any(
                fnmatch.fnmatch(filename, pattern) for pattern in ("test_*.py", "*_test.py")
            ):
                continue
            path = Path(directory) / filename
            label = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=label)
            except SyntaxError as error:
                errors.append(f"{label}:{error.lineno}: {error.msg}")
                continue
            _check_definitions(tree, label, errors)
    return errors


def _is_owner_marker(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func) == "pytest.mark.owner"


def _check_definitions(node: ast.AST, path: str, errors: list[str]) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        # Nested functions are synthetic examples/helpers rather than collected tests.
        if node.name.startswith("test"):
            label = f"{path}:{node.lineno}: {node.name}"
            marks = [mark for mark in node.decorator_list if _is_owner_marker(mark)]
            if len(marks) != 1:
                errors.append(
                    f"{label}: expected exactly one explicit owner marker, got {len(marks)}"
                )
            else:
                mark = marks[0]
                assert isinstance(mark, ast.Call)
                value = mark.keywords[0].value if len(mark.keywords) == 1 else None
                if (
                    mark.args
                    or len(mark.keywords) != 1
                    or mark.keywords[0].arg != "test_owner"
                    or not isinstance(value, ast.Attribute)
                    or not isinstance(value.value, ast.Name)
                    or value.value.id != "TestOwner"
                    or value.attr not in TestOwner.__members__
                ):
                    errors.append(f"{label}: use @pytest.mark.owner(test_owner=TestOwner.MEMBER)")
        return
    if isinstance(node, ast.ClassDef) and any(
        _is_owner_marker(mark) for mark in node.decorator_list
    ):
        errors.append(f"{path}:{node.lineno}: declare ownership on each test, not its class")
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in targets):
            if node.value is not None and any(
                _is_owner_marker(mark) for mark in ast.walk(node.value)
            ):
                errors.append(
                    f"{path}:{node.lineno}: declare ownership on each test, not pytestmark"
                )
    for child in ast.iter_child_nodes(node):
        _check_definitions(child, path, errors)


if __name__ == "__main__":
    issues = check_test_ownership(Path(__file__).resolve().parents[1])
    if issues:
        print("Invalid test ownership:\n" + "\n".join(issues), file=sys.stderr)
    else:
        print("Test ownership: every test definition has exactly one valid owner.")
    raise SystemExit(bool(issues))
