"""契约守卫：`server/app/store.py` 的函数签名必须与 docs/03 §3 **逐字一致**。

这是 web-ui 的唯一取数入口；签名漂移会直接打断页面。本测试从契约文档里**解析**
函数签名（而不是把签名抄一遍），因此文档改了而代码没跟上时会失败。
"""
from __future__ import annotations

import ast
import inspect
import pathlib

import pytest

from app import store

CONTRACT = pathlib.Path(__file__).resolve().parents[2] / "docs" / "03-api-contract.md"


def _contract_block() -> str:
    text = CONTRACT.read_text(encoding="utf-8")
    marker = "def list_projects() -> list[dict]"
    start = text.index(marker)
    block_start = text.rindex("```python", 0, start) + len("```python")
    block_end = text.index("```", start)
    return text[block_start:block_end]


def _strip_comments(line: str) -> str:
    """去掉行内 `#` 注释（契约里的默认值不含 `#`，无需考虑字符串内注释）。"""
    index = line.find("#")
    return line if index < 0 else line[:index]


def _extract_defs(block: str) -> dict[str, str]:
    """把每个 `def` 的源码切片出来（按括号配平找结尾），便于单独 ast.parse。"""
    defs: dict[str, str] = {}
    lines = [_strip_comments(line) for line in block.splitlines()]
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.lstrip().startswith("def "):
            name = line.split("def ", 1)[1].split("(", 1)[0].strip()
            chunk = [line]
            depth = line.count("(") - line.count(")")
            while depth > 0 and index + 1 < len(lines):
                index += 1
                chunk.append(lines[index])
                depth += lines[index].count("(") - lines[index].count(")")
            defs[name] = "\n".join(chunk)
        index += 1
    return defs


def _parse_signature(source: str) -> list[tuple[str, str, bool, object]]:
    """→ [(name, kind, has_default, default)]，kind ∈ positional|keyword_only|vararg|varkw。"""
    snippet = source.rstrip()
    if not snippet.endswith(":"):     # 契约块是伪代码，单行 def 不带冒号
        snippet += ":"
    module = ast.parse(snippet + "\n    pass\n")
    func = module.body[0]
    assert isinstance(func, ast.FunctionDef)
    args = func.args
    out: list[tuple[str, str, bool, object]] = []
    positional = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    for arg, default in zip(positional, defaults):
        value = None
        has_default = default is not None
        if has_default:
            try:
                value = ast.literal_eval(default)
            except ValueError:  # pragma: no cover - 契约里默认值都是字面量
                value = ast.unparse(default)
        out.append((arg.arg, "positional", has_default, value))
    if args.vararg:
        out.append((args.vararg.arg, "vararg", False, None))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        value = None
        has_default = default is not None
        if has_default:
            try:
                value = ast.literal_eval(default)
            except ValueError:  # pragma: no cover
                value = ast.unparse(default)
        out.append((arg.arg, "keyword_only", has_default, value))
    if args.kwarg:
        out.append((args.kwarg.arg, "varkw", False, None))
    return out


def _actual_signature(func) -> list[tuple[str, str, bool, object]]:
    out = []
    for name, param in inspect.signature(func).parameters.items():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            kind = "vararg"
        elif param.kind is inspect.Parameter.VAR_KEYWORD:
            kind = "varkw"
        elif param.kind is inspect.Parameter.KEYWORD_ONLY:
            kind = "keyword_only"
        else:
            kind = "positional"
        has_default = param.default is not inspect.Parameter.empty
        out.append((name, kind, has_default, param.default if has_default else None))
    return out


@pytest.fixture(scope="module")
def contract_defs() -> dict[str, str]:
    defs = _extract_defs(_contract_block())
    assert len(defs) >= 20, f"contract parse produced too few defs: {sorted(defs)}"
    return defs


def test_store_exposes_exactly_the_frozen_functions(contract_defs):
    import inspect as _inspect

    module_functions = {
        name for name, obj in vars(store).items()
        if _inspect.isfunction(obj) and not name.startswith("_")
    }
    missing = sorted(set(contract_defs) - module_functions)
    assert not missing, f"store.py 缺少契约函数: {missing}"
    # 允许追加（契约 §3 只允许追加），但每个契约函数必须存在且签名一致


@pytest.mark.parametrize("name", sorted(_extract_defs(_contract_block())))
def test_signature_matches_contract_verbatim(contract_defs, name):
    expected = _parse_signature(contract_defs[name])
    actual = _actual_signature(getattr(store, name))
    assert actual == expected, (
        f"{name} 签名与 docs/03 §3 不一致\n"
        f"  契约: {expected}\n  实现: {actual}"
    )


def test_required_params_have_no_defaults(contract_defs):
    """位置参数（如 run_id / dataset_id）不得悄悄变成可选。"""
    for name, source in contract_defs.items():
        for arg_name, kind, has_default, _value in _parse_signature(source):
            if kind == "positional" and arg_name in ("run_id", "dataset_id", "job_id"):
                assert not has_default, f"{name}({arg_name}) 不应该有默认值"
                actual = _actual_signature(getattr(store, name))
                found = [item for item in actual if item[0] == arg_name]
                assert found and not found[0][2]
