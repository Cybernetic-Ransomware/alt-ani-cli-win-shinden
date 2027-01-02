"""The allowlists of ``error_params`` cover everything the code really raises; checked on the AST."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from alt_ani_bridge import error_params
from alt_ani_bridge.contract import FIELD_NAMES

ROOT = Path(__file__).parents[2]
BRIDGE = ROOT / "apps" / "android" / "app" / "src" / "main" / "python"
CORE = ROOT / "packages" / "core" / "src" / "alt_ani_core"
_READERS = {"text", "integer", "number", "flag", "enum", "choice", "obj", "array", "strs", "numbers", "objs", "field"}
# raised only by the desktop downloader and player
_CLI_ONLY = ("download.", "player.", "episode.sources_exhausted")


def _calls(root: Path) -> Iterator[tuple[str, ast.Call]]:
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                yield getattr(node.func, "attr", getattr(node.func, "id", "")), node


def _texts(nodes: list[ast.expr]) -> list[str]:
    return [n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def request_fields() -> set[str]:
    names: set[str] = set()
    for name, node in _calls(BRIDGE):
        if name in _READERS or name == "InputError":
            names.update(_texts(node.args[:1]))
        if name == "method":
            names.update(_texts(node.args))
        if name in ("obj", "objs"):
            names.update(text for arg in node.args[1:] if isinstance(arg, ast.Tuple) for text in _texts(arg.elts))
    for path in BRIDGE.rglob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple) and node.targets[0].id.endswith("_FIELDS"):
                names.update(_texts(node.value.elts))
    return names - {""}


def _coded(root: Path, method: str) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for name, node in _calls(root):
        codes = _texts(node.args[:1])
        if name == method and codes:
            found.setdefault(codes[0], set()).update(k.arg for k in node.keywords if k.arg)
    return {code: keys for code, keys in found.items() if not code.startswith(_CLI_ONLY)}


def test_every_request_field_is_known():
    assert request_fields() - FIELD_NAMES == set()
    assert FIELD_NAMES - request_fields() == {"op_id"} - request_fields()


def test_every_input_problem_is_known():
    used = {text for name, node in _calls(BRIDGE) if name == "InputError" for text in _texts(node.args[1:2])}
    assert used and used == error_params.PROBLEMS


@pytest.mark.parametrize(("root", "method"), [(CORE, "coded"), (BRIDGE, "BridgeError")])
def test_every_raised_code_and_param_is_known(root, method):
    found = _coded(root, method)
    assert len(found) > 10
    missing = {code: keys - set(error_params.SPECS[code].params) for code, keys in found.items() if code in error_params.SPECS}
    assert sorted(found.keys() - error_params.SPECS.keys()) == []
    # lists of page ids never crossed the bridge
    assert {code: keys for code, keys in missing.items() if keys} == {
        code: {"missing", "extra", "duplicate"} for code in ("episode.embeds_mismatch",) if method == "coded"
    }


def test_every_job_error_code_is_known():
    found = set()
    for name, node in _calls(CORE):
        if name in ("JobError", "fail", "wait", "transient", "_decide"):
            found.update(text for text in _texts(node.args) if "." in text)
    assert len(found) > 10
    assert sorted(found - error_params.JOB_PARAMS.keys() - error_params.SPECS.keys()) == []


def test_every_resume_refusal_is_known():
    reasons = {
        text
        for name, node in _calls(CORE)
        if name in ("ResumeRefused", "ResumePlan")
        for text in _texts(node.args[:1] if name == "ResumeRefused" else node.args[1:])
    } | {
        text
        for name, node in _calls(CORE)
        if name == "_decide"
        for k in node.keywords
        if k.arg == "reason"
        for text in _texts([k.value])
    }
    assert len(reasons) > 5
    check = error_params.JOB_PARAMS["resume.impossible"]["reason"]
    assert sorted(reason for reason in reasons if not check(reason)) == []
